"""Display modes and the stream frame-rate check.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_display as disp  # noqa: E402

KMSPRINT = """Connector 0 (33) HDMI-A-1 (disconnected)
Connector 1 (44) HDMI-A-2 (connected)
   0 3840x2160@60.00  594.000 3840/176/88/296/+  2160/8/10/72/+     60 (60.00) P|D
   1 3840x2160@59.94  593.407 3840/176/88/296/+  2160/8/10/72/+     60 (59.94) D     16:9
   2 3840x2160@30.00  297.000 3840/176/88/296/+  2160/8/10/72/+     30 (30.00) D     16:9
   3 2560x1440@120.00 497.750 2560/48/32/80/+    1440/3/5/77/+      120 (120.00) D
   4 1920x1080@119.88 296.703 1920/88/44/148/+   1080/4/5/36/+      120 (119.88) D     16:9
   5 1920x1080@60.00  148.500 1920/88/44/148/+   1080/4/5/36/+      60 (60.00) D     16:9
   6 720x480i@60.00    13.514 720/19/62/57/-     480/8/6/31/-       60 (60.00) D     2x|4:3
"""

TV_60HZ_ONLY = [(3840, 2160, 60), (3840, 2160, 30), (1920, 1080, 60)]


class ParseTest(unittest.TestCase):
    def test_parse(self):
        c = disp.parse_kmsprint(KMSPRINT)
        self.assertFalse(c["HDMI-A-1"]["connected"])
        tv = c["HDMI-A-2"]
        self.assertTrue(tv["connected"])
        self.assertEqual(tv["preferred"], (3840, 2160, 60))
        self.assertIn((2560, 1440, 120), tv["modes"])
        self.assertIn((1920, 1080, 120), tv["modes"])      # 119.88 rounds like SDL does
        self.assertNotIn((720, 480, 60), tv["modes"])      # interlaced skipped
        self.assertEqual(tv["modes"][0], (3840, 2160, 60))  # largest first


class MoonlightModeTest(unittest.TestCase):
    def setUp(self):
        tv = disp.parse_kmsprint(KMSPRINT)["HDMI-A-2"]
        self.modes, self.desktop = tv["modes"], tv["preferred"]

    def test_1440p120_switches_tv(self):
        self.assertEqual(disp.moonlight_mode(self.modes, self.desktop, 2560, 1440, 120), (2560, 1440, 120))

    def test_1440p60_uses_120hz_mode(self):
        # 120 Hz is an even multiple of 60, and it's the highest such refresh.
        self.assertEqual(disp.moonlight_mode(self.modes, self.desktop, 2560, 1440, 60), (2560, 1440, 120))

    def test_4k120_falls_back_to_desktop(self):
        self.assertEqual(disp.moonlight_mode(self.modes, self.desktop, 3840, 2160, 120), (3840, 2160, 60))


class CheckTest(unittest.TestCase):
    def setUp(self):
        tv = disp.parse_kmsprint(KMSPRINT)["HDMI-A-2"]
        self.modes, self.desktop = tv["modes"], tv["preferred"]

    def test_ok(self):
        r = disp.check(self.modes, self.desktop, "2560x1440", "120")
        self.assertTrue(r["ok"])
        self.assertEqual(r["fps"], 120)
        self.assertEqual(r["mode"], [2560, 1440, 120])

    def test_4k120_is_capped_with_a_suggestion(self):
        r = disp.check(self.modes, self.desktop, "3840x2160", "120")
        self.assertFalse(r["ok"])
        self.assertEqual((r["fps"], r["capped_from"]), (60, 120))
        self.assertEqual(r["suggest"], "2560x1440")
        self.assertIn("1440p", r["message"])

    def test_90fps_on_120hz_is_capped(self):
        # 90 doesn't divide 120: Moonlight would fall back to 4K60.
        r = disp.check(self.modes, self.desktop, "2560x1440", "90")
        self.assertEqual((r["fps"], r["capped_from"]), (60, 90))

    def test_60hz_tv(self):
        r = disp.check(TV_60HZ_ONLY, (3840, 2160, 60), "1920x1080", "120")
        self.assertEqual((r["fps"], r["capped_from"], r["suggest"]), (60, 120, None))
        self.assertNotIn("choose", r["message"])

    def test_unknown_tv_leaves_stream_alone(self):
        r = disp.check([], None, "2560x1440", "120")
        self.assertTrue(r["ok"])
        self.assertEqual(r["fps"], 120)


if __name__ == "__main__":
    unittest.main()
