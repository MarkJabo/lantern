"""Which input the TV shows, from what's announced on the HDMI-CEC bus.

Replays a real capture: the TV switched to the Pi (2.0.0.0) and back to a box
on HDMI 3, with an audio system on HDMI 4 that always claims to be on screen.

Run: python3 -m unittest discover tests
"""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_cec  # noqa: E402
import lantern_power  # noqa: E402

TV_IS_SOURCE = bytes([0x0F, 0x82, 0x00, 0x00])       # TV: Active Source 0.0.0.0 (its own input or apps)
TV_PICKS_PI = bytes([0x0F, 0x86, 0x20, 0x00])        # TV: Set Stream Path 2.0.0.0
TV_PICKS_HDMI3 = bytes([0x0F, 0x86, 0x30, 0x00])     # TV: Set Stream Path 3.0.0.0
BOX3_CLAIMS = bytes([0x4F, 0x82, 0x30, 0x00])        # playback device 1: Active Source 3.0.0.0
AUDIO_CLAIMS = bytes([0x5F, 0x82, 0x40, 0x00])       # audio system: Active Source 4.0.0.0
ROUTING_TO_PI = bytes([0x0F, 0x80, 0x30, 0x00, 0x20, 0x00])  # TV: Routing Change 3.0.0.0 -> 2.0.0.0
STANDBY_ALL = bytes([0x0F, 0x36])


def cec():
    c = lantern_cec.CEC(log=lambda m: None)
    c.phys = "2.0.0.0"
    c.tv_power = "on"
    return c


class InputTracking(unittest.TestCase):
    def test_unknown_until_something_is_heard(self):
        self.assertIsNone(cec().input_is_us())

    def test_real_capture(self):
        c = cec()
        c.heard(TV_IS_SOURCE, now=100)
        self.assertFalse(c.input_is_us())
        c.heard(TV_PICKS_PI, now=200)
        self.assertTrue(c.input_is_us())
        c.heard(BOX3_CLAIMS, now=200.5)  # an echo right after the TV chose the Pi
        self.assertTrue(c.input_is_us())
        c.heard(AUDIO_CLAIMS, now=203)  # the audio system always claims
        self.assertTrue(c.input_is_us())
        c.heard(TV_PICKS_HDMI3, now=205)
        c.heard(BOX3_CLAIMS, now=205.2)
        self.assertFalse(c.input_is_us())
        self.assertEqual(c.active_phys, "3.0.0.0")

    def test_a_device_taking_the_screen_later_counts(self):
        c = cec()
        c.heard(TV_PICKS_PI, now=200)
        c.heard(BOX3_CLAIMS, now=260)  # someone woke the box on HDMI 3
        self.assertFalse(c.input_is_us())

    def test_tv_answering_lantern_s_question_does_not_count(self):
        # The TV names itself when asked, even while it shows Lantern.
        c = cec()
        c.asked_at = 50
        c.heard(TV_IS_SOURCE, now=50.4)
        self.assertIsNone(c.input_is_us())
        c.heard(BOX3_CLAIMS, now=50.5)  # a device that is on screen does count
        self.assertFalse(c.input_is_us())

    def test_tv_announcing_itself_unprompted_counts(self):
        c = cec()
        c.asked_at = 50
        c.heard(TV_IS_SOURCE, now=80)
        self.assertFalse(c.input_is_us())

    def test_answers_the_tv_choosing_its_input(self):
        c = cec()
        sent = []
        c._announce = lambda why: sent.append(why)
        c.heard(TV_PICKS_HDMI3, now=10)
        self.assertEqual(sent, [])  # another input: nothing
        c.heard(TV_PICKS_PI, now=20)
        self.assertEqual(len(sent), 1)

    def test_answers_who_is_on_screen_only_when_it_is_lantern(self):
        c = cec()
        sent = []
        c._announce = lambda why: sent.append(why)
        ask = bytes([0x0F, 0x85])  # the TV: Request Active Source
        c.heard(TV_PICKS_HDMI3, now=10)
        c.heard(ask, now=11)
        self.assertEqual(sent, [])
        c.heard(TV_PICKS_PI, now=20)  # (answered once here)
        c.heard(ask, now=30)
        self.assertEqual(len(sent), 2)

    def test_routing_change(self):
        c = cec()
        c.heard(ROUTING_TO_PI, now=10)
        self.assertTrue(c.input_is_us())

    def test_standby_broadcast(self):
        c = cec()
        c.heard(TV_PICKS_PI, now=10)
        c.heard(STANDBY_ALL, now=20)
        self.assertFalse(c.input_is_us())
        self.assertEqual(c.tv_power, "standby")


class Hub:
    def publish(self, *a):
        pass


class PowerUsesTracking(unittest.TestCase):
    def rig(self, mode="stream"):
        import tempfile
        d = tempfile.mkdtemp()
        Path(d, "mode").write_text(mode)
        c = cec()
        c.tv_on = lambda audio=True, reason="", trigger="": self.ons.append(trigger) or True
        self.ons = []
        p = lantern_power.Power(Hub(), c, d, lambda: {"cec": True, "screensaver": "5", "sleep_after": "20"},
                                log=lambda m: None)
        p.hdmi_connected = lambda: True  # this TV keeps HDMI up on other inputs
        p._tick()
        return p, c

    def test_press_in_a_game_with_the_tv_elsewhere_switches_back(self):
        p, c = self.rig()
        c.heard(TV_PICKS_HDMI3, now=time.monotonic())
        self.assertTrue(p.stream_press("home"))
        time.sleep(0.05)
        self.assertEqual(self.ons, ["press"])

    def test_press_in_a_game_with_the_tv_on_the_pi_sends_nothing(self):
        p, c = self.rig()
        c.heard(TV_PICKS_PI, now=time.monotonic())
        self.assertFalse(p.stream_press("home"))
        time.sleep(0.05)
        self.assertEqual(self.ons, [])

    def test_home_in_the_launcher_with_nothing_heard_switches(self):
        p, c = self.rig("launcher")
        p.gate("home", True)
        time.sleep(0.05)
        self.assertEqual(self.ons, ["home"])

    def test_home_in_the_launcher_with_the_tv_on_the_pi_sends_nothing(self):
        p, c = self.rig("launcher")
        c.heard(TV_PICKS_PI, now=time.monotonic())
        p.gate("home", True)
        time.sleep(0.05)
        self.assertEqual(self.ons, [])

    def test_game_started_with_nothing_heard_assumes_the_pi(self):
        p, c = self.rig("launcher")
        Path(p.mode_file).write_text("stream")
        p._tick()
        self.assertTrue(c.input_is_us())
        self.assertFalse(p.stream_press("a"))

    def test_home_in_the_launcher_with_the_tv_elsewhere(self):
        p, c = self.rig("launcher")
        c.heard(TV_PICKS_HDMI3, now=time.monotonic())
        p.gate("home", True)
        time.sleep(0.05)
        self.assertEqual(self.ons, ["home"])


if __name__ == "__main__":
    unittest.main()
