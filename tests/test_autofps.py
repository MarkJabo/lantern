"""Automatic per-game frame rate: 60 for games that can't hold 120, retried every 10th launch.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_autofps as af  # noqa: E402

LOG = """00:00:01 - SDL Info (0): Video stream is 2560x1440x120 (format 0x200)
00:04:10 - SDL Info (0): Incoming frame rate from network: 101.33 FPS
00:04:10 - SDL Info (0): Decoding frame rate: 101.33 FPS
00:04:10 - SDL Info (0): Rendering frame rate: 100.70 FPS
00:04:11 - SDL Info (0): Quit event received
"""


def session(fps, secs=300, rate=120):
    return {"rate": rate, "fps": fps, "secs": secs}


class Parse(unittest.TestCase):
    def test_moonlight_stats(self):
        self.assertEqual(af.parse_session(LOG), {"rate": 120, "fps": 100.7, "secs": 251})

    def test_no_stats(self):
        self.assertIsNone(af.parse_session("00:00:01 - Qt Info: something\n"))


class Lifecycle(unittest.TestCase):
    def test_a_game_that_holds_120_stays(self):
        e = {}
        fps, mode = af.plan(e, "120", manual=False)
        self.assertEqual((fps, mode), (None, "120"))
        af.launched(e, mode)
        self.assertEqual(af.evaluate(e, session(119.4), mode, 1), "stay")
        self.assertNotIn("auto_fps", e)

    def test_a_game_that_cant_moves_to_60_with_a_one_time_note(self):
        e = {}
        _, mode = af.plan(e, "120", False)
        af.launched(e, mode)
        self.assertEqual(af.evaluate(e, session(98.0), mode, 1), "down")
        fps, mode = af.plan(e, "120", False)
        self.assertEqual((fps, mode), (60, "60"))
        self.assertEqual(af.note(e, mode, "GTA VI"), "GTA VI runs smoother at 60. Changed automatically.")
        af.launched(e, mode)
        self.assertIsNone(af.note(e, mode, "GTA VI"))  # once

    def test_short_sessions_decide_nothing(self):
        e = {}
        self.assertIsNone(af.evaluate(e, session(80.0, secs=60), "120", 1))
        self.assertNotIn("auto_fps", e)
        self.assertEqual(len(e["perf"]), 1)

    def test_every_10th_launch_tries_120_and_comes_back_if_it_holds(self):
        e = {"auto_fps": 60, "auto_launches": 0}
        modes = []
        for _ in range(10):
            fps, mode = af.plan(e, "120", False)
            modes.append(mode)
            af.launched(e, mode)
            if mode == "60":
                af.evaluate(e, session(60.0, rate=60), mode, 1)
        self.assertEqual(modes, ["60"] * 9 + ["retry"])
        self.assertEqual(af.note(e, "retry", "GTA VI"), "Trying GTA VI at 120 fps again for this session.")
        self.assertEqual(af.evaluate(e, session(117.5), "retry", 2), "up")
        self.assertEqual(af.plan(e, "120", False), (None, "120"))
        self.assertEqual(e["auto_note"], "up")

    def test_a_failed_retry_stays_at_60_for_another_10(self):
        e = {"auto_fps": 60, "auto_launches": 9}
        _, mode = af.plan(e, "120", False)
        self.assertEqual(mode, "retry")
        af.launched(e, mode)
        self.assertEqual(af.evaluate(e, session(104.0), mode, 1), "stay")
        self.assertEqual(af.plan(e, "120", False), (60, "60"))
        self.assertEqual(e["auto_launches"], 0)

    def test_a_short_retry_tries_again_next_launch(self):
        e = {"auto_fps": 60, "auto_launches": 9}
        _, mode = af.plan(e, "120", False)
        af.launched(e, mode)
        self.assertIsNone(af.evaluate(e, session(117.0, secs=40), mode, 1))
        self.assertEqual(af.plan(e, "120", False)[1], "retry")

    def test_manual_or_not_120_is_left_alone(self):
        e = {"auto_fps": 60}
        self.assertEqual(af.plan(e, "120", manual=True), (None, "fixed"))
        self.assertEqual(af.plan(e, "60", manual=False), (None, "off"))
        self.assertIsNone(af.evaluate({}, session(80.0), "fixed", 1))

    def test_threshold(self):
        self.assertEqual(af.evaluate({}, session(115.0), "120", 1), "stay")
        self.assertEqual(af.evaluate({}, session(114.9), "120", 1), "down")


if __name__ == "__main__":
    unittest.main()
