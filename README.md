# bay-tv

GSPro's screen as a live picture, for the TV tab on a TV or casting display. One small
Python process, standard library only, no database and no GSPro knowledge: it captures
a monitor and serves it.

Split out of bay-capture's `dashboard/api.py` on 2026-11-18, so the heaviest thing
on the sim PC is its own process (started, stopped and measured on its own) and a
dashboard restart no longer drops the picture.

**Setting up:** with an AI agent, following [SETUP.md](../bay-capture/SETUP.md) in bay-capture.

## Run

```
python tv_server.py              # http://<this PC>:7482/
python tv_server.py --port 7492  # a spare port, for testing
python tv_config.py              # what settings are in effect
python -m unittest discover -s tests -t .
```

| Path | What |
|---|---|
| `/video` | GPU feed: `ddagrab` (frames stay on the GPU) -> `h264_nvenc` -> fragmented MP4, for MediaSource. About 1% of one CPU thread at 60 fps, full 2880x2160. |
| `/stream` | CPU fallback: `gdigrab` -> MJPEG. 0.5-1.7 CPU threads. For a browser that cannot play `/video`. |
| `/frame` | The newest MJPEG frame as one JPEG (503 until there is one). |
| `/info` | What a page needs to play `/video`: the codec string, fps, GSPro's size. |
| `/health` | Viewers, whether ffmpeg is running, which screen was found. |
| `/test` | A bare page showing `/stream`. |

ffmpeg runs **only while someone is watching** (an open `/video` or `/stream`, or a
`/frame` request within `[tv] grace` seconds). The sim PC's CPU is the bottleneck during
play, so nothing here captures or encodes unconditionally.

`ddagrab` grabs the whole monitor as displayed, so anything over GSPro on that screen
appears on the TV. Keep the GSPro screen clear.

## Configure

`config.example.toml` holds the documented defaults; put this machine's values in
`config.toml` (git-ignored). Needs an ffmpeg with `ddagrab` and a hardware H.264 encoder
(Uneekor VIEW ships one at `C:\Uneekor\VIEW\ffmpeg.exe`).

The GSPro screen is found by the size of GSPro's window as it is right now (4:3 for play, 16:9 for
recording; `[screen] gspro_size` when GSPro is not running), as the DXGI output with that size.
DXGI's output numbers are **not stable**: they shift when a screen or projector wakes, sleeps or is
plugged in, so the output is re-checked every time ffmpeg is about to start, never trusted from an
earlier look. With no output at that size nothing is streamed (never some other screen), and
`/health` says why (`output_note`). Known limit: two screens of the same size (GSPro at 16:9 beside
two 4K TVs) cannot be told apart by size; the first is used.

## Network

Listens on your home network, with no password: anything on that network can watch GSPro's screen. Do not
forward the port or use guest or public Wi-Fi. Web pages outside the suite are refused
(`webguard.py`); see "Your home network only" in
[bay-capture](../bay-capture/README.md).

## Used by

[bay-scoreboard](../bay-scoreboard)'s `/tv` tab shows the picture and reads the codec from
`/info`. The port is `[tv] port` in its config and `[ports] tv` in bay-capture's
(keep both equal to `[server] port` here). [bay-ops](../bay-ops) starts and watches this
service (`[services.external.tv]` in its config).

## Licence

Copyright (C) 2026 hunbelievable.

Code: [GNU AGPL-3.0-or-later](LICENSE). Writing and measurements (this README and `docs/`): [CC BY-SA 4.0](LICENSE-DOCS).
Use it, change it, share it. Anything built from it must be released under the same terms, with its source,
including a modified copy that is run as a hosted service.

GSPro, Uneekor and SGT are trademarks of their respective owners. This project is
independent and not affiliated with or endorsed by any of them.
