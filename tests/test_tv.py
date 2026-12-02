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
    """DXGI's output numbering shifts when a screen wakes or sleeps (index 1 was GSPro's projector
    at startup and the floor projector two minutes later), so the index is re-checked at every
    ffmpeg start and a wrong screen is never streamed."""

    def setUp(self):
        self._probe, self._wanted, self._idx = tv_server.probe_output, tv_server.wanted_size, tv_server._gspro_output_idx
        tv_server.wanted_size = lambda: (2880, 2160)
        self.calls = []

    def tearDown(self):
        tv_server.probe_output, tv_server.wanted_size = self._probe, self._wanted
        tv_server._gspro_output_idx = self._idx

    def screens(self, sizes):
        def probe(i):
            self.calls.append(i)
            return sizes[i] if i < len(sizes) else "end"
        tv_server.probe_output = probe

    def test_the_cached_output_is_trusted_only_after_one_probe(self):
        self.screens([(3840, 2160), (2880, 2160), (1920, 1080)])
        tv_server._gspro_output_idx = 1
        self.assertEqual(tv_server.resolve_output(), 1)
        self.assertEqual(self.calls, [1])

    def test_a_stale_index_is_replaced_by_the_one_that_matches_now(self):
        self.screens([(3840, 2160), (1920, 1080), (2880, 2160), (3840, 2160)])   # the order shifted
        tv_server._gspro_output_idx = 1
        self.assertEqual(tv_server.resolve_output(), 2)
        self.assertEqual(tv_server._gspro_output_idx, 2)

    def test_no_screen_at_the_size_is_none_never_a_guess(self):
        self.screens([(3840, 2160), (1920, 1080)])
        tv_server._gspro_output_idx = 0
        self.assertIsNone(tv_server.resolve_output())
        self.assertIsNone(tv_server._gspro_output_idx)
        self.assertIn("no output is 2880x2160", tv_server._probe_note["last"])

    def test_the_scan_stops_at_the_end_of_the_outputs(self):
        self.screens([(1920, 1080)])
        tv_server._gspro_output_idx = None
        tv_server.resolve_output()
        self.assertEqual(self.calls, [0, 1])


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
