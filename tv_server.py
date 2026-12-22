"""bay-tv: GSPro's screen as a live picture for the TV tab (and any other viewer).

Moved out of bay-capture's api.py on 2026-11-18 so that the heaviest thing on the sim
PC is its own process, started, stopped and measured on its own, and so that a
dashboard restart no longer drops the picture.

    python tv_server.py            # serves http://<this PC>:7482/

    /video   GPU feed: ddagrab (Desktop Duplication, frames stay on the GPU) ->
             h264_nvenc -> fragmented MP4, for MediaSource. ~1% of a CPU thread.
    /stream  CPU fallback: gdigrab -> MJPEG (multipart), for a browser that cannot
             play /video. 0.5-1.7 CPU threads: avoid unless needed.
    /frame   the newest MJPEG frame as one JPEG (503 until there is one)
    /info    what a page needs to play /video: the codec string, fps, GSPro's size
    /health  viewers, whether ffmpeg is running, which screen was found
    /test    a bare page showing /stream

ffmpeg runs ONLY while someone is watching (an open /video or /stream connection, or
a /frame request in the last [tv] grace seconds). The sim PC's CPU is the bottleneck
during play: never capture or encode unconditionally.

Standard library only.
"""
import json
import queue
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import tv_config as cfg
import dxgi_outputs
import gspro_window
import webguard

HERE = Path(__file__).resolve().parent
FFMPEG = cfg.tool("paths.ffmpeg")
GRACE = float(cfg.get("tv.grace"))            # seconds to keep capturing after the last viewer leaves
GSPRO_SCREEN = tuple(cfg.get("screen.gspro_size"))

# ── CPU fallback: /stream and /frame ─────────────────────────────────────────

STREAM_FPS = cfg.get("tv.fallback_fps")
_latest_frame: bytes | None = None
_frame_seq = 0                      # bumps with every new frame, so streams skip repeats
_frame_lock = threading.Lock()
_stream_viewers = 0
_last_frame_request = 0.0
_stream_wake = threading.Event()
_mjpeg_running = False


def _stream_wanted():
    return _stream_viewers > 0 or time.monotonic() - _last_frame_request < GRACE


def _mjpeg_capture_loop():
    """Capture GSPro's window with ffmpeg gdigrab -> MJPEG on stdout and split the
    frames, only while _stream_wanted(); no ffmpeg at all otherwise."""
    global _latest_frame, _frame_seq, _mjpeg_running
    cmd = [
        FFMPEG, "-loglevel", "quiet",
        "-f", "gdigrab", "-framerate", str(STREAM_FPS),
        "-i", "title=" + cfg.get("screen.gspro_window_title"),
        "-vf", "scale=%s:flags=fast_bilinear" % cfg.get("tv.fallback_scale"),   # lanczos cost much more CPU
        "-q:v", "3", "-f", "mjpeg", "pipe:1",
    ]
    while True:
        _stream_wake.wait(timeout=1.0)
        _stream_wake.clear()
        if not _stream_wanted():
            continue
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            _mjpeg_running = True
            buf = b""
            idle_since = None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break               # ffmpeg died (e.g. no GSPro window)
                if _stream_wanted():
                    idle_since = None
                elif idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since > GRACE:
                    break               # nobody watching: stop capturing
                buf += chunk
                # Extract complete JPEG frames (SOI=\xff\xd8 ... EOI=\xff\xd9)
                while True:
                    s = buf.find(b"\xff\xd8")
                    if s == -1:
                        buf = b""
                        break
                    e = buf.find(b"\xff\xd9", s + 2)
                    if e == -1:
                        buf = buf[s:]
                        break
                    with _frame_lock:
                        _latest_frame = buf[s:e + 2]
                        _frame_seq += 1
                    buf = buf[e + 2:]
        except Exception:
            pass
        finally:
            _mjpeg_running = False
            if proc and proc.poll() is None:
                proc.kill()
            with _frame_lock:
                _latest_frame = None    # never serve a stale frame after stopping
        time.sleep(1)                   # brief pause before restarting ffmpeg if it died


# ── GPU feed: /video ─────────────────────────────────────────────────────────
# Measured 2026-09-14: ~1% of one CPU thread vs 43-94% for the gdigrab->scale->MJPEG
# path. This ffmpeg build can't resize on the GPU (no d3d11->cuda mapping), so it
# streams full 2880x2160 and the browser scales.

VIDEO_FPS = cfg.get("tv.fps")
VIDEO_BITRATE = cfg.get("tv.bitrate")
VIDEO_GOP = cfg.get("tv.gop")                      # frames per fragment: 0.25 s at 60 fps
# H.264 High @ 5.2: 2880x2160 at 60 fps exceeds level 5.1 (30 fps max at that size).
VIDEO_LEVEL = cfg.get("tv.level")
VIDEO_CODEC = cfg.get("tv.codec")
VIDEO_ENCODER_ARGS = list(cfg.get("tv.encoder_args"))

_video_init: bytes | None = None      # ftyp + moov of the running ffmpeg
_video_clients: set = set()           # one Queue per connected /video client
_video_lock = threading.Lock()
_video_wake = threading.Event()
_gspro_output_idx: int | None = None
_video_running = False


_probe_note = {"last": None}      # what the last resolve decided, for /health


def wanted_size():
    """The size of GSPro's screen: its window as it is now (it can run at 4:3 or 16:9), else
    [screen] gspro_size."""
    w = gspro_window_now()
    return (w["width"], w["height"]) if w else GSPRO_SCREEN


def probe_output(idx):
    """(width, height) of DXGI output idx, "end" when there is no such output, None when it
    could not be read. Each probe is a short ffmpeg (~2 s)."""
    try:
        r = subprocess.run([FFMPEG, "-hide_banner", "-f", "lavfi", "-i",
                            f"ddagrab=output_idx={idx}:framerate=1", "-frames:v", "1", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    if "Failed to enumerate DXGI output" in r.stderr:
        return "end"
    m = re.search(r"Stream #0:0.*?(\d{3,5})x(\d{3,5})", r.stderr)
    return (int(m.group(1)), int(m.group(2))) if m else None


def gspro_window_now():
    """GSPro's window (gspro_window.find), or None. Never raises."""
    try:
        return gspro_window.find()
    except Exception:
        return None


def resolve_output():
    """DXGI output index of the screen GSPro's window is on, or None when there is none.

    Matched by position, not size: the centre of GSPro's window must lie on the output's desktop
    rectangle (dxgi_outputs). Two screens can share a size, and then the wrong one would be shown. DXGI's
    numbering shifts when a screen wakes, sleeps or is plugged in, so this is worked out every
    time ffmpeg is about to start, never trusted from an earlier look. The index is then probed
    (~2 s) to confirm that ddagrab numbers it the same way and that it is the window's size.
    Never a guess: with no window, no screen under it, or a size mismatch, nothing is streamed.
    tv.output_index in config names one and skips all this."""
    global _gspro_output_idx
    fixed = cfg.get("tv.output_index")
    if fixed != "auto":
        _gspro_output_idx = int(fixed)
        return _gspro_output_idx
    win = gspro_window_now()
    if not win:
        _gspro_output_idx = None
        _probe_note["last"] = "GSPro has no window"
        return None
    want = (win["width"], win["height"])
    try:
        screens = dxgi_outputs.outputs()
    except OSError as e:
        _gspro_output_idx = None
        _probe_note["last"] = "could not list the screens: %s" % e
        return None
    idx = dxgi_outputs.output_holding(screens, win)
    if idx is None:
        _gspro_output_idx = None
        _probe_note["last"] = "GSPro's window is on no single screen"
        return None
    size = probe_output(idx)
    if size != want:
        _gspro_output_idx = None
        _probe_note["last"] = "output %d is %s, GSPro's window is %dx%d" % (idx, size, *want)
        return None
    _gspro_output_idx = idx
    _probe_note["last"] = "output %d is %dx%d" % (idx, *want)
    return idx


def _read_exact(stream, n):
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def read_box(stream):
    """One top-level MP4 box: (type, bytes) or None at end of stream."""
    head = _read_exact(stream, 8)
    if head is None:
        return None
    size, kind = int.from_bytes(head[:4], "big"), head[4:8].decode("latin-1")
    if size == 1:                                   # 64-bit size follows
        ext = _read_exact(stream, 8)
        if ext is None:
            return None
        size = int.from_bytes(ext, "big")
        body = _read_exact(stream, size - 16)
        return (kind, head + ext + body) if body is not None else None
    body = _read_exact(stream, size - 8) if size > 8 else b""
    return (kind, head + body) if body is not None else None


def _video_capture_loop():
    global _video_init, _video_running
    while True:
        _video_wake.wait(timeout=1.0)
        _video_wake.clear()
        with _video_lock:
            if not _video_clients:
                continue
        idx = resolve_output()
        if idx is None:
            print("[tv] no screen at the size GSPro runs at (%s): not streaming; retrying"
                  % _probe_note["last"], flush=True)
            time.sleep(5)
            continue
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "quiet",
               # ddagrab grabs the whole monitor as displayed (unlike gdigrab's window
               # capture), so anything over GSPro on that screen shows: keep it clear.
               "-f", "lavfi", "-i", f"ddagrab=output_idx={idx}:framerate={VIDEO_FPS}:draw_mouse=0",
               # Each fragment is one GOP (frag_keyframe) and a client can only play a
               # fragment once it's complete, so the GOP length is added latency: a
               # keyframe every 1/4 s instead of every 1 s (seen: ~2 s behind GSPro).
               *VIDEO_ENCODER_ARGS, "-b:v", VIDEO_BITRATE,
               "-g", str(VIDEO_GOP), "-bf", "0", "-profile:v", "high", "-level", VIDEO_LEVEL,
               "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1"]
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            _video_running = True
            init, segment, idle_since = b"", b"", None
            while True:
                box = read_box(proc.stdout)
                if box is None:
                    break                                   # ffmpeg died
                kind, data = box
                if kind in ("ftyp", "moov"):
                    init += data
                    if kind == "moov":
                        with _video_lock:
                            _video_init = init
                        for q in list(_video_clients):      # clients waiting on a fresh init
                            q.put(("init", init))
                    continue
                segment += data
                if kind != "mdat":
                    continue
                # moof+mdat complete: each starts on a keyframe (frag_keyframe), so any
                # segment is a valid place for a client to join
                with _video_lock:
                    clients = list(_video_clients)
                for q in clients:
                    try:
                        q.put_nowait(("seg", segment))
                    except queue.Full:
                        pass                                 # slow client: it resyncs on its own
                segment = b""
                if clients:
                    idle_since = None
                elif idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since > GRACE:
                    break                                   # nobody watching: stop
        except Exception:
            pass
        finally:
            _video_running = False
            if proc and proc.poll() is None:
                proc.kill()
            with _video_lock:
                _video_init = None
        time.sleep(1)


# ── HTTP ─────────────────────────────────────────────────────────────────────

class Handler(webguard.Guard, BaseHTTPRequestHandler):
    PEER_PORTS = (cfg.get("scoreboard.port"),)     # the dashboard's TV tab

    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        # Pages on the dashboard's port fetch this one: another origin.
        self.cors_headers()

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._cors()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.end_headers()

    def do_GET(self):
        global _stream_viewers, _last_frame_request
        path = urlparse(self.path).path

        if path in ("/info", "/"):
            return self._json({"service": "bay-tv", "codec": VIDEO_CODEC, "fps": VIDEO_FPS,
                               "fallback_fps": STREAM_FPS, "gspro_size": list(GSPRO_SCREEN),
                               "endpoints": {"video": "/video", "stream": "/stream", "frame": "/frame"}})

        if path == "/health":
            with _video_lock:
                video_clients = len(_video_clients)
            return self._json({"ok": True, "video_viewers": video_clients, "mjpeg_viewers": _stream_viewers,
                               "video_encoding": _video_running, "mjpeg_capturing": _mjpeg_running,
                               "gspro_output": _gspro_output_idx, "output_note": _probe_note["last"],
                               "wanted_size": list(wanted_size()), "ffmpeg": FFMPEG})

        if path == "/test":
            html = (HERE / "test.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache")
            self._cors()
            self.end_headers()
            with _frame_lock:
                _stream_viewers += 1
            _stream_wake.set()          # start ffmpeg now if it isn't running
            try:
                sent = -1
                while True:
                    with _frame_lock:
                        frame, seq = _latest_frame, _frame_seq
                    if frame and seq != sent:
                        self.wfile.write(
                            b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " +
                            str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n"
                        )
                        self.wfile.flush()
                        sent = seq
                    time.sleep(1 / STREAM_FPS)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with _frame_lock:
                    _stream_viewers -= 1
            return

        if path == "/video":
            # GPU-encoded H.264 fragmented MP4 of the GSPro screen, for MediaSource.
            q = queue.Queue(maxsize=30)
            with _video_lock:
                _video_clients.add(q)
                init = _video_init
            _video_wake.set()                               # start ffmpeg if it isn't running
            self.send_response(200)
            self.send_header("Content-Type", VIDEO_CODEC.split(";")[0])
            self.send_header("X-Codec", VIDEO_CODEC)
            self.send_header("Cache-Control", "no-cache")
            self._cors()
            self.end_headers()
            try:
                if init:
                    self.wfile.write(init)
                sent_init = init is not None
                while True:
                    try:
                        kind, data = q.get(timeout=15)
                    except queue.Empty:
                        break                                # no video for 15 s: let the page reconnect
                    if kind == "init":
                        if sent_init:
                            break                            # ffmpeg restarted: page must reset its decoder
                        self.wfile.write(data)
                        sent_init = True
                    elif sent_init:
                        self.wfile.write(data)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with _video_lock:
                    _video_clients.discard(q)
            return

        if path == "/frame":
            _last_frame_request = time.monotonic()
            _stream_wake.set()
            with _frame_lock:
                frame = _latest_frame
            if frame is None:
                self.send_response(503)
                self.send_header("Content-Type", "text/plain")
                self._cors()
                self.end_headers()
                self.wfile.write(b"no frame")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self._cors()
            self.send_header("Content-Length", str(len(frame)))
            self.end_headers()
            self.wfile.write(frame)
            return

        self.send_response(404)
        self.end_headers()


def serve(port=None):
    threading.Thread(target=_mjpeg_capture_loop, daemon=True).start()
    threading.Thread(target=_video_capture_loop, daemon=True).start()
    # Look for the GSPro screen at startup so the first viewer's check is one probe, not a scan.
    threading.Thread(target=resolve_output, daemon=True).start()
    port = port or cfg.get("server.port")
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"bay-tv: http://localhost:{port}/  (video, stream, frame, info, health)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Serve GSPro's screen (see the module docstring).")
    ap.add_argument("--port", type=int, help="override [server] port (a spare port for testing)")
    serve(ap.parse_args().port)
