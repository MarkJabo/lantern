"""Hard rules for the TV: Lantern only turns it on or switches its input for a
real press or an explicit user action, and sleep survives every restart.

Run: python3 -m unittest discover tests
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_input  # noqa: E402
import lantern_power  # noqa: E402


class Hub:
    def publish(self, kind, data):
        pass


class CEC:
    phys = "1.0.0.0"

    def __init__(self, power="on"):
        self.tv_power = power
        self.ons, self.offs = [], []
        self.known = None  # what the TV announced: True (shows Lantern) / False / None

    def input_is_us(self):
        return self.known

    def tv_on(self, audio=True, reason="", trigger=""):
        self.ons.append(trigger)
        return True

    def tv_off(self, everything=True, reason=""):
        self.offs.append(reason)
        return True

    def active_source(self):
        return None, None

    def query_power(self):
        return self.tv_power


class Rig:
    """A Power instance on a temp state dir, with a controllable HDMI line."""

    def __init__(self, state_dir=None, mode="launcher", tv="on"):
        self.dir = state_dir or tempfile.mkdtemp()
        Path(self.dir, "mode").write_text(mode)
        self.cec = CEC(tv)
        self.hdmi = True
        self.conf = {"screensaver": "5", "sleep_after": "20", "cec": True, "standby_all": True}
        self.logs = []
        self.p = lantern_power.Power(Hub(), self.cec, self.dir, lambda: self.conf, log=self.logs.append)
        self.p.hdmi_connected = lambda: self.hdmi
        self.p.last_tv_poll = time.time() + 3600  # no TV-standby polling in these tests

    def settle(self):
        time.sleep(0.05)  # CEC calls run on threads

    def restart(self):
        """A new Lantern process on the same state dir (update, crash, reboot)."""
        return Rig(self.dir)


def asleep_rig():
    r = Rig()
    r.p.sleep("menu")
    r.settle()
    r.cec.ons.clear()
    r.cec.offs.clear()
    return r


class Restarts(unittest.TestCase):
    def test_restart_while_asleep_stays_asleep(self):
        r = asleep_rig()
        r2 = r.restart()
        self.assertEqual(r2.p.state, "asleep")
        r2.p._tick()
        r2.settle()
        self.assertEqual(r2.cec.ons, [])

    def test_stays_asleep_however_long_ago(self):
        r = asleep_rig()
        Path(r.dir, "power.json").write_text(json.dumps({"state": "asleep", "t": time.time() - 7 * 86400}))
        self.assertEqual(r.restart().p.state, "asleep")

    def test_update_while_asleep_never_turns_the_tv_on(self):
        r = asleep_rig()
        r.p.maybe_update = lambda why="asleep": None
        for _ in range(3):
            r.p._tick()
        r2 = r.restart()  # the update restarts the API
        r2.p._tick()
        r2.settle()
        self.assertEqual((r.cec.ons, r2.cec.ons, r2.p.state), ([], [], "asleep"))

    def test_fresh_start_never_turns_the_tv_on(self):
        r = Rig()
        r.p._tick()
        r.settle()
        self.assertEqual(r.cec.ons, [])


class Hotplug(unittest.TestCase):
    def test_hdmi_drop_and_return_while_asleep(self):
        r = asleep_rig()
        r.hdmi = False
        r.p._tick()
        r.hdmi = True
        r.p._tick()
        r.settle()
        self.assertEqual((r.cec.ons, r.p.state), ([], "asleep"))


class Triggers(unittest.TestCase):
    def test_only_press_and_user_triggers_reach_the_tv(self):
        r = Rig()
        for t in ("timer", "start", "hotplug", "update", "", None):
            self.assertFalse(r.p.tv_on("test", t))
        for t in ("press", "home", "reconnect", "user"):
            self.assertTrue(r.p.tv_on("test", t))
        r.settle()
        self.assertEqual(sorted(r.cec.ons), sorted(["press", "home", "reconnect", "user"]))

    def test_sleep_timer_never_turns_the_tv_on(self):
        r = Rig()
        r.p.set_timer(1)
        r.p.timer_deadline = time.time() - 1
        r.p._tick()
        r.settle()
        self.assertEqual((r.cec.ons, r.p.state), ([], "asleep"))


class Wakes(unittest.TestCase):
    def test_controller_press_wakes_and_switches(self):
        r = asleep_rig()
        self.assertFalse(r.p.gate("a", True))  # the waking press is swallowed
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("awake", ["press"]))

    def test_keyboard_press_wakes_and_switches(self):
        r = asleep_rig()
        r.p.on_activity("keyboard", "KEY_ENTER")
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("awake", ["press"]))

    def test_link_that_drops_and_returns_is_not_a_press(self):
        r = asleep_rig()
        r.p.controller_connected("DualSense", away_s=4)
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("asleep", []))

    def test_controller_turned_on_is_a_press(self):
        r = asleep_rig()
        r.p.controller_connected("DualSense", away_s=600)
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("awake", ["reconnect"]))

    def test_reconnect_after_idle_turn_off_is_a_press(self):
        r = asleep_rig()
        r.p.controller_connected("Xbox", away_s=12, idle_off=True)
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("awake", ["reconnect"]))

    def test_idle_off_reconnect_while_awake_switches_only_if_needed(self):
        r = Rig()
        r.p.controller_connected("Xbox", away_s=900, idle_off=True)  # TV on and showing Lantern
        r.hdmi = False                                                # TV on another input
        r.p.controller_connected("Xbox", away_s=900, idle_off=True)
        r.settle()
        self.assertEqual(r.cec.ons, ["reconnect"])

    def test_idle_off_reconnect_from_the_screensaver_switches_if_needed(self):
        r = Rig()
        r.p._set_state("screensaver", "test")
        r.cec.known = False  # the TV announced another input
        r.p.controller_connected("Xbox", away_s=90, idle_off=True)
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("awake", ["reconnect"]))

    def test_browser_reported_input_never_wakes(self):
        # The browser's own gamepad reader and its key events: never a wake trigger.
        for ui_wake in (True, False):
            r = asleep_rig()
            r.p.ui_wake = ui_wake
            for kind in ("controller", "keyboard", "ui"):
                r.p.activity(kind)
            r.settle()
            self.assertEqual((r.p.state, r.cec.ons), ("asleep", []))

    def test_tv_remote_key_never_wakes(self):
        r = asleep_rig()
        r.p.on_activity("remote", "KEY_UP")
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("asleep", []))

    def test_tv_remote_ok_through_the_gate_never_wakes(self):
        # KEY_OK / KEY_SELECT / KEY_EXIT become "a" / "b" in the bridge.
        r = asleep_rig()
        self.assertFalse(r.p.gate("a", True, source="remote"))
        self.assertFalse(r.p.gate("a", False, source="remote"))  # its release is swallowed too
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("asleep", []))

    def test_tv_remote_wakes_the_screen_when_the_tv_shows_lantern(self):
        # Someone turned the TV on with its remote and it's on Lantern's input:
        # the keys wake Lantern's screen, and nothing is sent to the TV.
        r = asleep_rig()
        r.cec.known = True
        self.assertFalse(r.p.gate("a", True, source="remote"))  # this key only wakes
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("awake", []))

    def test_tv_remote_key_with_the_tv_elsewhere_still_sleeps(self):
        r = asleep_rig()
        r.cec.known = False
        r.p.gate("a", True, source="remote")
        r.p.on_activity("remote", "KEY_UP")
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("asleep", []))

    def test_tv_switching_to_lantern_wakes_without_sending_anything(self):
        r = asleep_rig()
        r.p.tv_chose_lantern()
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons, r.cec.offs), ("awake", [], []))

    def test_tv_switching_to_lantern_through_cec(self):
        import lantern_cec
        c = lantern_cec.CEC(log=lambda m: None)
        c.phys, c.tv_power = "2.0.0.0", "on"
        c._announce = lambda why: None
        woke = []
        c.on_tv_chose_us = lambda: woke.append(1)
        c.heard(bytes([0x0F, 0x86, 0x30, 0x00]), now=10)  # another input
        self.assertEqual(woke, [])
        c.heard(bytes([0x0F, 0x86, 0x20, 0x00]), now=20)  # Lantern's
        self.assertEqual(woke, [1])

    def test_tv_remote_still_dismisses_the_screensaver(self):
        r = Rig()
        r.p._set_state("screensaver", "test")
        r.p.on_activity("remote", "KEY_UP")
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("awake", []))


class SafetyNet(unittest.TestCase):
    def test_unconfirmed_wake_goes_back_to_sleep(self):
        r = asleep_rig()
        r.p.wake("test", switch_input=False, confirmed=False)  # a wake nobody followed up
        r.p.woke_at = time.time() - lantern_power.SAFETY_S - 1
        r.p._tick()
        r.settle()
        self.assertEqual(r.p.state, "asleep")
        self.assertEqual(r.cec.offs, ["safety net"])

    def test_fresh_start_with_nobody_there_goes_to_sleep_but_leaves_the_tv(self):
        # After a restart, someone may be watching something else on the TV.
        r = Rig()
        r.p.woke_at = time.time() - lantern_power.SAFETY_S - 1
        r.p.last_input = time.time()
        r.p._tick()
        r.settle()
        self.assertEqual((r.p.state, r.cec.offs), ("asleep", []))

    def test_fresh_start_turns_the_tv_off_if_it_shows_lantern(self):
        r = Rig()
        r.cec.active_source = lambda: ("1.0.0.0", 0)  # the TV reports Lantern as its input
        r.p.woke_at = time.time() - lantern_power.SAFETY_S - 1
        r.p._tick()
        r.settle()
        self.assertEqual((r.p.state, r.cec.offs), ("asleep", ["safety net"]))

    def test_a_person_confirms_it(self):
        r = asleep_rig()
        r.p.wake("test", switch_input=False, confirmed=False)
        r.p.gate("down", True)  # someone carries on with a controller
        r.p.woke_at = time.time() - lantern_power.SAFETY_S - 1
        r.p._tick()
        self.assertEqual(r.p.state, "awake")

    def test_press_wake_is_confirmed(self):
        r = asleep_rig()
        r.p.gate("a", True)
        r.p.woke_at = time.time() - lantern_power.SAFETY_S - 1
        r.p._tick()
        self.assertEqual(r.p.state, "awake")


class HomeAndStreams(unittest.TestCase):
    def test_home_press_sends_nothing_when_tv_shows_lantern(self):
        r = Rig()
        r.cec.known = True
        r.p.gate("home", True)
        r.settle()
        self.assertEqual(r.cec.ons, [])

    def test_home_press_switches_when_tv_is_elsewhere(self):
        r = Rig()
        r.cec.known = False
        r.p.gate("home", True)
        r.settle()
        self.assertEqual(r.cec.ons, ["home"])

    def test_stream_press_with_tv_on_the_pi_sends_nothing(self):
        r = Rig(mode="stream")
        r.p._tick()
        self.assertFalse(r.p.stream_press("a"))
        r.settle()
        self.assertEqual(r.cec.ons, [])

    def test_stream_press_with_tv_elsewhere_switches_back_once(self):
        r = Rig(mode="stream")
        r.p._tick()
        r.hdmi = False
        self.assertTrue(r.p.stream_press("home"))
        self.assertFalse(r.p.stream_press("a"))  # not again right away
        r.settle()
        self.assertEqual(r.cec.ons, ["press"])


class BridgeSource(unittest.TestCase):
    """The input bridge tells the power logic whether a press came from a
    controller or from the TV remote."""

    class Dev:
        def __init__(self, kind, held=()):
            self.kind, self.held = kind, set(held)
            self.tapped, self.stalled = set(), False

        def buttons(self):
            return set(self.held)

    def bridge(self, rig):
        b = lantern_input.InputBridge(hub=Hub(), mock=True)
        b.gate = rig.p.gate
        return b

    def test_remote_ok_while_asleep_stays_asleep(self):
        r = asleep_rig()
        b = self.bridge(r)
        b.devices = {"/dev/input/event1": self.Dev("remote", ["a"])}
        b._recompute()
        b.devices["/dev/input/event1"].held.clear()
        b._recompute()
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("asleep", []))

    def test_controller_press_while_asleep_wakes(self):
        r = asleep_rig()
        b = self.bridge(r)
        b.devices = {"/dev/input/event5": self.Dev("pad", ["a"])}
        b._recompute()
        r.settle()
        self.assertEqual((r.p.state, r.cec.ons), ("awake", ["press"]))


if __name__ == "__main__":
    unittest.main()
