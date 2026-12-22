"""Tests that need neither ffmpeg nor GSPro: config, the MP4 box reader, and the
HTTP surface with the capture loops stubbed out.

    python -m unittest discover -s tests -t .
"""
import io
import json
import os
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["GSPRO_TV_CONFIG"] = str(Path(__file__).parent / "no_such_override.toml")   # defaults only

import tv_config  # noqa: E402
import tv_server  # noqa: E402


def box(kind: bytes, body: bytes) -> bytes:
    return (8 + len(body)).to_bytes(4, "big") + kind + body


class Config(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(tv_config.get("server.port"), 7482)
        self.assertEqual(tv_config.get("tv.output_index"), "auto")
        self.assertEqual(tv_config.tool("paths.ffmpeg"), "ffmpeg")       # a bare name stays for PATH

    def test_missing_key_is_an_error_not_a_guess(self):
        with self.assertRaises(KeyError):
            tv_config.get("tv.nope")
        self.assertEqual(tv_config.get("tv.nope", 5), 5)


class Boxes(unittest.TestCase):
    def test_reads_boxes_in_order_and_stops_at_the_end(self):
        data = box(b"ftyp", b"isom") + box(b"moov", b"x" * 20) + box(b"moof", b"") + box(b"mdat", b"y" * 100)
        s = io.BytesIO(data)
        kinds = []
        while (b := tv_server.read_box(s)) is not None:
            kinds.append((b[0], len(b[1])))
        self.assertEqual(kinds, [("ftyp", 12), ("moov", 28), ("moof", 8), ("mdat", 108)])

    def test_a_truncated_box_is_none(self):
        self.assertIsNone(tv_server.read_box(io.BytesIO(box(b"mdat", b"z" * 50)[:30])))


class OutputResolution(unittest.TestCase):
    """DXGI's output numbering shifts when a screen wakes or sleeps, and two screens can share a
    size. So the screen is found by GSPro's window position, re-checked at every ffmpeg start,
    and a wrong or unknown screen is never streamed."""

    # Three screens: the primary (index 0) at x=0, GSPro's 4K at x=-3840 (index 1),
    # and a 1080p projector (index 2). Desktop rectangles, physical pixels.
    SCREENS = [
        {"index": 0, "left": 0, "top": 0, "width": 3840, "height": 2160, "attached": True},
        {"index": 1, "left": -3840, "top": 0, "width": 3840, "height": 2160, "attached": True},
        {"index": 2, "left": 3840, "top": 0, "width": 1920, "height": 1080, "attached": True},
    ]
    WINDOW = {"left": -3840, "top": 0, "width": 3840, "height": 2160}

    def setUp(self):
        self._probe, self._window, self._outputs = tv_server.probe_output, tv_server.gspro_window_now, tv_server.dxgi_outputs.outputs
        self._idx = tv_server._gspro_output_idx
        self.calls = []
        self.sizes = {}
        tv_server.probe_output = self.probe
        tv_server.gspro_window_now = lambda: dict(self.window)
        tv_server.dxgi_outputs.outputs = lambda: [dict(s) for s in self.SCREENS]
        self.window = dict(self.WINDOW)

    def tearDown(self):
        tv_server.probe_output, tv_server.gspro_window_now = self._probe, self._window
        tv_server.dxgi_outputs.outputs = self._outputs
        tv_server._gspro_output_idx = self._idx

    def probe(self, idx):
        self.calls.append(idx)
        return self.sizes.get(idx, (3840, 2160))

    def test_picks_the_screen_the_window_is_on_not_the_first_of_the_same_size(self):
        self.sizes = {0: (3840, 2160), 1: (3840, 2160)}
        self.assertEqual(tv_server.resolve_output(), 1)
        self.assertEqual(self.calls, [1])                       # index 0 is never probed or chosen
        self.assertEqual(tv_server._probe_note["last"], "output 1 is 3840x2160")

    def test_a_window_on_no_screen_streams_nothing(self):
        self.window = {"left": 20000, "top": 0, "width": 3840, "height": 2160}
        self.assertIsNone(tv_server.resolve_output())
        self.assertIsNone(tv_server._gspro_output_idx)
        self.assertEqual(self.calls, [])
        self.assertIn("no single screen", tv_server._probe_note["last"])

    def test_no_gspro_window_streams_nothing(self):
        tv_server.gspro_window_now = lambda: None
        self.assertIsNone(tv_server.resolve_output())
        self.assertIn("no window", tv_server._probe_note["last"])

    def test_ffmpeg_numbering_that_disagrees_on_size_streams_nothing(self):
        self.sizes = {1: (1920, 1080)}
        self.assertIsNone(tv_server.resolve_output())
        self.assertIsNone(tv_server._gspro_output_idx)
        self.assertIn("output 1 is (1920, 1080)", tv_server._probe_note["last"])

    def test_unreadable_dxgi_streams_nothing(self):
        def broken():
            raise OSError("CreateDXGIFactory1 failed")
        tv_server.dxgi_outputs.outputs = broken
        self.assertIsNone(tv_server.resolve_output())
        self.assertIn("could not list the screens", tv_server._probe_note["last"])

    def test_a_shifted_order_follows_the_window_not_the_old_index(self):
        tv_server._gspro_output_idx = 0                         # last time it was 0
        moved = [dict(self.SCREENS[2], index=0), dict(self.SCREENS[1], index=1), dict(self.SCREENS[0], index=2)]
        tv_server.dxgi_outputs.outputs = lambda: moved
        self.sizes = {1: (3840, 2160)}
        self.assertEqual(tv_server.resolve_output(), 1)
        self.assertEqual(tv_server._gspro_output_idx, 1)


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), tv_server.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def get(self, path):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5)

    def test_info_carries_what_a_page_needs_to_play_the_video(self):
        r = self.get("/info")
        info = json.loads(r.read())
        self.assertIn("avc1", info["codec"])
        self.assertEqual(info["endpoints"]["video"], "/video")

    def test_health_reports_no_viewers_and_no_encoder_when_idle(self):
        h = json.loads(self.get("/health").read())
        self.assertEqual((h["video_viewers"], h["mjpeg_viewers"]), (0, 0))
        self.assertFalse(h["video_encoding"])

    def test_frame_is_503_until_there_is_one(self):
        tv_server._latest_frame = None
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get("/frame")
        self.assertEqual(e.exception.code, 503)

    def test_frame_serves_the_newest_jpeg(self):
        tv_server._latest_frame = b"\xff\xd8jpeg\xff\xd9"
        try:
            self.assertEqual(self.get("/frame").read(), b"\xff\xd8jpeg\xff\xd9")
        finally:
            tv_server._latest_frame = None

    def test_unknown_path_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get("/nope")
        self.assertEqual(e.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
