"""Another device on screen: while the TV is known to show another input and no
game is streaming, controller buttons do nothing behind the other device's
picture. Only Home / PS / Xbox (or a keyboard's Home / Windows key) does
something: it switches the TV to Lantern, and that press does nothing else.

Run: python3 -m unittest discover tests
"""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lantern_power  # noqa: E402
from test_tv_rules import Rig  # noqa: E402


class Hub:
    def __init__(self):
        self.events = []

    def publish(self, kind, data):
        self.events.append((kind, data))


def rig(known=False, state="awake", mode="launcher", cec=True):
    r = Rig(mode=mode)
    r.p.hub = Hub()
    r.conf["cec"] = cec
    r.cec.known = known
    r.p.mode = mode
    r.p.state = state
    r.p.confirmed = True
    r.p.last_input = time.time() - 600
    return r


def press(r, b):
    """A full press and release through the bridge's gate: (down passed, up passed)."""
    return r.p.gate(b, True, "pad"), r.p.gate(b, False, "pad")


class Elsewhere(unittest.TestCase):
    def test_buttons_do_nothing_behind_another_device(self):
        r = rig()
        before = r.p.last_input
        for b in ("a", "b", "up", "down", "left", "right", "start", "select", "y", "lb", "rb"):
            self.assertEqual(press(r, b), (False, False), b)
        r.p.on_activity("pad", "a")
        r.settle()
        self.assertEqual(r.cec.ons, [])
        self.assertEqual(r.p.last_input, before)    # not someone using Lantern: idle carries on
        self.assertEqual(r.p.state, "awake")

    def test_home_switches_and_does_nothing_else(self):
        r = rig()
        self.assertEqual(press(r, "home"), (False, False))   # the UI never sees it
        r.settle()
        self.assertEqual(r.cec.ons, ["home"])

    def test_buttons_work_straight_after_the_switch(self):
        r = rig()
        press(r, "home")
        # The TV's own announcement may not have arrived yet: buttons work anyway.
        self.assertEqual(press(r, "a"), (True, True))
        self.assertFalse(r.p.status()["elsewhere"])

    def test_another_device_taking_it_back_blocks_again(self):
        r = rig()
        press(r, "home")
        r.p._other_device_claimed()
        self.assertEqual(press(r, "a"), (False, False))

    def test_screensaver_stays_until_home(self):
        r = rig(state="screensaver")
        self.assertEqual(press(r, "a"), (False, False))
        self.assertEqual(r.p.state, "screensaver")
        press(r, "home")
        r.settle()
        self.assertEqual(r.p.state, "awake")
        self.assertEqual(r.cec.ons, ["home"])

    def test_status_tells_the_ui(self):
        r = rig()
        self.assertTrue(r.p.status()["elsewhere"])
        r.cec.known = True
        self.assertFalse(r.p.status()["elsewhere"])

    def test_change_is_published_at_once(self):
        r = rig(known=True)
        r.p._input_changed()
        r.cec.known = False
        r.p._input_changed()
        powers = [d["elsewhere"] for k, d in r.p.hub.events if k == "power"]
        self.assertEqual(powers[-1], True)


class Unchanged(unittest.TestCase):
    def test_asleep_any_button_wakes_and_switches(self):
        r = rig(state="asleep")
        self.assertEqual(press(r, "a"), (False, False))
        r.settle()
        self.assertEqual(r.p.state, "awake")
        self.assertEqual(r.cec.ons, ["press"])

    def test_during_a_game_any_button_brings_the_game_back(self):
        r = rig(mode="stream")
        self.assertFalse(r.p.elsewhere())
        r.p.stream_press("a")
        r.settle()
        self.assertEqual(r.cec.ons, ["press"])

    def test_unknown_input_works_normally(self):
        r = rig(known=None)
        self.assertEqual(press(r, "a"), (True, True))

    def test_cec_off_works_normally(self):
        r = rig(cec=False)
        self.assertEqual(press(r, "a"), (True, True))

    def test_lantern_on_screen_works_normally(self):
        r = rig(known=True)
        self.assertEqual(press(r, "a"), (True, True))
        self.assertEqual(press(r, "home"), (True, True))   # Home is the UI's own Home then
        r.settle()
        self.assertEqual(r.cec.ons, [])

    def test_tv_off_is_not_another_input(self):
        r = rig()
        r.cec.tv_power = "standby"
        self.assertFalse(r.p.elsewhere())

    def test_tv_remote_keys_unchanged(self):
        r = rig()
        self.assertTrue(r.p.gate("a", True, "remote"))   # the TV remote is the TV's business


class Keyboards(unittest.TestCase):
    def test_keys_do_nothing(self):
        r = rig()
        before = r.p.last_input
        r.p.on_activity("keyboard", "KEY_ENTER")
        r.settle()
        self.assertEqual((r.cec.ons, r.p.last_input), ([], before))

    def test_home_and_windows_keys_bring_lantern_back(self):
        for key in ("KEY_HOME", "KEY_LEFTMETA"):
            r = rig()
            r.p.on_activity("keyboard", key)
            r.settle()
            self.assertEqual(r.cec.ons, ["home"], key)
            self.assertFalse(r.p.elsewhere())

    def test_asleep_any_key_still_wakes(self):
        r = rig(state="asleep")
        r.p.on_activity("keyboard", "KEY_ENTER")
        r.settle()
        self.assertEqual(r.p.state, "awake")
        self.assertEqual(r.cec.ons, ["press"])

    def test_home_keys_are_real_key_names(self):
        try:
            from evdev import ecodes as E
        except ImportError:
            self.skipTest("evdev not installed")
        for key in lantern_power.KEYBOARD_HOME_KEYS:
            self.assertIn(key, E.ecodes, key)


if __name__ == "__main__":
    unittest.main()
