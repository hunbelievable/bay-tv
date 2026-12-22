"""Matching GSPro's window to a DXGI output by position. Needs neither DXGI nor GSPro: the
window and the desktop layout are given.

    python -m unittest discover -s tests -t .
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["GSPRO_TV_CONFIG"] = str(Path(__file__).parent / "no_such_override.toml")   # defaults only

import dxgi_outputs  # noqa: E402

# Two 4K screens and a projector: DXGI 0 primary, 1 GSPro's 4K at x=-3840, 2 a 1080p projector.
LAYOUT = [
    {"index": 0, "left": 0, "top": 0, "width": 3840, "height": 2160, "attached": True},
    {"index": 1, "left": -3840, "top": 0, "width": 3840, "height": 2160, "attached": True},
    {"index": 2, "left": 3840, "top": 0, "width": 1920, "height": 1080, "attached": True},
]


class OutputHolding(unittest.TestCase):
    def test_the_window_on_the_left_4k_is_output_1(self):
        win = {"left": -3840, "top": 0, "width": 3840, "height": 2160}
        self.assertEqual(dxgi_outputs.output_holding(LAYOUT, win), 1)

    def test_the_window_on_the_primary_is_output_0(self):
        win = {"left": 100, "top": 100, "width": 1920, "height": 1080}
        self.assertEqual(dxgi_outputs.output_holding(LAYOUT, win), 0)

    def test_the_centre_decides_not_the_top_left_corner(self):
        # Top-left is on output 1 (x=-3840), but the centre (x=-2000) is too: still output 1.
        win = {"left": -3900, "top": 0, "width": 3840, "height": 2160}
        self.assertEqual(dxgi_outputs.output_holding(LAYOUT, win), 1)

    def test_a_window_off_every_screen_is_none(self):
        win = {"left": 50000, "top": 0, "width": 800, "height": 600}
        self.assertIsNone(dxgi_outputs.output_holding(LAYOUT, win))

    def test_a_detached_output_never_holds_a_window(self):
        layout = [dict(LAYOUT[1], attached=False)]
        win = {"left": -3840, "top": 0, "width": 3840, "height": 2160}
        self.assertIsNone(dxgi_outputs.output_holding(layout, win))

    def test_two_outputs_claiming_the_centre_is_none_never_a_guess(self):
        layout = [dict(LAYOUT[0]), dict(LAYOUT[0], index=1)]
        win = {"left": 0, "top": 0, "width": 100, "height": 100}
        self.assertIsNone(dxgi_outputs.output_holding(layout, win))


if __name__ == "__main__":
    unittest.main()
