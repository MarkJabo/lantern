"""Idle sleep must never turn off a TV someone may be using.

Run: python3 -m unittest discover tests
"""

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_power  # noqa: E402


class FakeHub:
    def publish(self, kind, data):
        pass


class FakeCEC:
    phys = "1.0.0.0"
    tv_power = "on"

    def __init__(self, active=(None, None)):
        self.active = active
        self.offs = []
        self.ons = 0

    def tv_off(self, everything=True, reason=""):
        self.offs.append(everything)
        return True

    def tv_on(self, audio=True, reason="", trigger=""):
        self.ons += 1
        return True

    def active_source(self):
        return self.active

    def query_power(self):
        return "on"


def make(settings=None, active=(None, None)):
    d = tempfile.mkdtemp()
    Path(d, "mode").write_text("launcher")
    cec = FakeCEC(active)
    conf = {"screensaver": "5", "sleep_after": "10", "cec": True, "standby_all": True}
    conf.update(settings or {})
    p = lantern_power.Power(FakeHub(), cec, d, lambda: conf, log=lambda m: None)
    p.last_tv_poll = time.time() + 3600  # keep the TV-standby poll out of these tests
    lantern_power.Power._hdmi_connected = staticmethod(lambda: True)
    return p, cec


def idle_for(p, minutes):
    p.last_input = time.time() - minutes * 60
    p._tick()
    time.sleep(0.05)  # tv_off runs on a thread


class IdleSleep(unittest.TestCase):
    def test_tv_lantern_did_not_turn_on_is_left_alone(self):
        p, cec = make()
        idle_for(p, 11)
        self.assertEqual(p.state, "screensaver")
        self.assertEqual(cec.offs, [])

    def test_tv_lantern_turned_on_goes_to_standby(self):
        p, cec = make()
        p.wake("controller", switch_input=True)
        idle_for(p, 11)
        self.assertEqual(p.state, "asleep")
        self.assertEqual(cec.offs, [True])

    def test_hdmi_blip_ends_ownership(self):
        p, cec = make()
        p.wake("controller", switch_input=True)
        lantern_power.Power._hdmi_connected = staticmethod(lambda: False)
        p._tick()  # someone switched inputs (this TV drops HDMI when you do)
        lantern_power.Power._hdmi_connected = staticmethod(lambda: True)
        idle_for(p, 11)
        self.assertEqual(cec.offs, [])
        self.assertNotEqual(p.state, "asleep")

    def test_tv_remote_ends_ownership(self):
        p, cec = make()
        p.wake("controller", switch_input=True)
        p.on_activity("remote", "a")
        idle_for(p, 11)
        self.assertEqual(cec.offs, [])

    def test_tv_reporting_lantern_as_active_counts(self):
        p, cec = make(active=("1.0.0.0", 0))  # the TV itself says Lantern is on screen
        idle_for(p, 11)
        self.assertEqual(p.state, "asleep")

    def test_soundbar_claim_does_not_count(self):
        p, cec = make(active=("1.0.0.0", 5))  # soundbars answer for anything
        idle_for(p, 11)
        self.assertEqual(cec.offs, [])

    def test_menu_sleep_and_timer_always_turn_everything_off(self):
        for reason in ("menu", "timer"):
            with self.subTest(reason=reason):
                p, cec = make()
                p.sleep(reason)
                time.sleep(0.05)
                self.assertEqual(cec.offs, [True])


if __name__ == "__main__":
    unittest.main()
