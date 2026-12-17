"""Link stalls and lost events: a button can never stay stuck. Needs python3-evdev (runs on the Pi).

Fake devices drive the bridge's real read and link code with a fake clock.
Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_input  # noqa: E402

E = lantern_input.E


class Ev:
    def __init__(self, t, typ, code, value=0):
        self.type, self.code, self.value, self.t = typ, code, value, t

    def timestamp(self):
        return self.t


class FakeDev:
    def __init__(self, name, mac="aa:bb:cc:dd:ee:ff"):
        self.name, self.uniq, self.phys, self.path = name, mac, "", "/dev/input/fake"
        self.info = SimpleNamespace(bustype=0x05, vendor=0x054C, product=0)
        self.queue, self.keys, self.abs = [], set(), {E.ABS_HAT0X: 0, E.ABS_HAT0Y: 0, E.ABS_X: 128, E.ABS_Y: 128}

    def read(self):
        if not self.queue:
            raise BlockingIOError
        out, self.queue = self.queue, []
        return iter(out)

    def active_keys(self):
        return list(self.keys)

    def absinfo(self, code):
        return SimpleNamespace(value=self.abs.get(code, 0), min=0, max=255)

    def capabilities(self):
        return {E.EV_KEY: [E.BTN_SOUTH]}

    def close(self):
        pass


def read_raw(dev):
    """The fake devices' waiting events in the form the real reader gives them."""
    return [(int(e.t), round((e.t - int(e.t)) * 1e6), e.type, e.code, e.value) for e in dev.read()]


class Hub:
    def __init__(self):
        self.events = []

    def publish(self, name, data):
        if name == "input":
            self.events.append((data["b"], data["down"]))


@unittest.skipIf(E is None, "python3-evdev not installed")
class StallTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(lantern_input, "read_raw", read_raw)
        patch.start()
        self.addCleanup(patch.stop)
        self.hub = Hub()
        b = self.b = lantern_input.InputBridge(self.hub)
        b.available = True
        b.log = lambda m: None
        self.pad_dev = FakeDev("DualSense Wireless Controller")
        self.sensor_dev = FakeDev("DualSense Wireless Controller Motion Sensors")
        with mock.patch.object(lantern_input, "_battery_dir", return_value=None):
            pad = lantern_input.Device(self.pad_dev, (1, 1), "pad")
        pad.axes = {E.ABS_X: (128, 127), E.ABS_Y: (128, 127)}
        b.devices["/dev/input/pad"] = pad
        b.links["/dev/input/sensor"] = lantern_input.Link(self.sensor_dev, (2, 2), "aa:bb:cc:dd:ee:ff", b.log)
        self.pad, self.t = pad, 1000.0

    def stream(self, secs, every=0.004):
        """The sensors report every 4 ms for secs; the bridge reads them as it goes."""
        end = self.t + secs
        while self.t < end:
            self.t += every
            self.sensor_dev.queue += [Ev(self.t, E.EV_ABS, E.ABS_X, 1), Ev(self.t, E.EV_SYN, E.SYN_REPORT)]
            if round(self.t * 1000) % 20 == 0:
                self.tick()
        self.tick()

    def silence(self, secs):
        end = self.t + secs
        while self.t < end:
            self.t += 0.02
            self.tick()

    def tick(self):
        with mock.patch.object(lantern_input.time, "time", return_value=self.t):
            if self.b._link_tick():
                self.b._recompute()

    def press(self, code, value=1):
        self.pad_dev.keys.add(code) if value else self.pad_dev.keys.discard(code)
        self.pad_dev.queue += [Ev(self.t, E.EV_KEY, code, value), Ev(self.t, E.EV_SYN, E.SYN_REPORT)]
        self.b._read_device("/dev/input/pad")

    def test_held_direction_stays_held_while_the_link_is_alive(self):
        self.stream(0.5)
        self.press(E.BTN_DPAD_RIGHT)
        self.stream(3.0)  # held for 3 s, reports flowing: never released
        self.assertEqual(self.hub.events, [("right", True)])
        self.press(E.BTN_DPAD_RIGHT, 0)
        self.assertEqual(self.hub.events, [("right", True), ("right", False)])

    def test_stall_releases_and_resumes(self):
        self.stream(1.0)
        self.press(E.BTN_DPAD_RIGHT)
        self.silence(1.5)  # the link stalls with the button held
        self.assertEqual(self.hub.events, [("right", True), ("right", False)])
        self.assertTrue(self.pad.stalled)
        # The release was lost in the stall: when reports come back, the kernel says it's up.
        self.pad_dev.keys.discard(E.BTN_DPAD_RIGHT)
        self.stream(0.1)
        self.assertFalse(self.pad.stalled)
        self.assertEqual(self.hub.events, [("right", True), ("right", False)])

    def test_still_held_after_the_stall_is_pressed_again(self):
        self.stream(1.0)
        self.press(E.BTN_SOUTH)
        self.silence(0.8)
        self.stream(0.1)
        self.assertEqual(self.hub.events, [("a", True), ("a", False), ("a", True)])

    def test_short_gap_isnt_a_stall(self):
        self.stream(1.0)
        self.press(E.BTN_DPAD_DOWN)
        self.silence(0.06)  # under the 100 ms floor
        self.stream(0.5)
        self.assertEqual(self.hub.events, [("down", True)])

    def test_bursty_link_gets_a_longer_limit(self):
        # Reports in bursts 68 ms apart (Bluetooth sniff mode): 200 ms of silence is normal there.
        for _ in range(40):
            self.stream(0.012)
            self.silence(0.068)
        self.press(E.BTN_DPAD_LEFT)
        self.silence(0.2)
        self.stream(0.02)
        self.assertEqual(self.hub.events, [("left", True)])
        self.assertGreater(self.b.links["/dev/input/sensor"].threshold(), 0.2)

    def test_dropouts_are_counted(self):
        self.stream(1.0)
        self.silence(0.5)
        self.stream(1.0)
        self.silence(1.2)
        self.stream(0.5)
        with mock.patch.object(lantern_input.time, "time", return_value=self.t):
            st = self.b.link_stats("AA:BB:CC:DD:EE:FF")
        self.assertEqual(st["dropouts_1m"], 2)
        self.assertGreaterEqual(st["longest_1m_ms"], 1200)

    def test_syn_dropped_resyncs_a_lost_release(self):
        self.stream(0.2)
        self.press(E.BTN_DPAD_UP)
        # The release is lost in a buffer overrun; the kernel state has it up.
        self.pad_dev.keys.discard(E.BTN_DPAD_UP)
        self.pad_dev.queue += [Ev(self.t, E.EV_SYN, E.SYN_DROPPED), Ev(self.t, E.EV_KEY, E.BTN_SOUTH, 1),
                               Ev(self.t, E.EV_SYN, E.SYN_REPORT)]
        self.b._read_device("/dev/input/pad")
        self.assertEqual(self.hub.events, [("up", True), ("up", False)])

    def test_press_and_release_in_one_read_is_a_tap(self):
        # xpadneo sends the Xbox button's press and release back to back.
        self.pad_dev.queue += [Ev(self.t, E.EV_KEY, E.BTN_MODE, 1), Ev(self.t, E.EV_SYN, E.SYN_REPORT),
                               Ev(self.t, E.EV_KEY, E.BTN_MODE, 0), Ev(self.t, E.EV_SYN, E.SYN_REPORT)]
        self.b._read_device("/dev/input/pad")
        self.assertEqual(self.hub.events, [("home", True), ("home", False)])

    def test_press_and_release_in_one_frame_is_a_tap(self):
        self.pad_dev.queue += [Ev(self.t, E.EV_KEY, E.BTN_MODE, 1), Ev(self.t, E.EV_KEY, E.BTN_MODE, 0),
                               Ev(self.t, E.EV_SYN, E.SYN_REPORT)]
        self.b._read_device("/dev/input/pad")
        self.assertEqual(self.hub.events, [("home", True), ("home", False)])

    def test_syn_dropped_resyncs_a_hat(self):
        self.pad_dev.abs[E.ABS_HAT0X] = 1
        self.pad_dev.queue += [Ev(self.t, E.EV_SYN, E.SYN_DROPPED), Ev(self.t, E.EV_SYN, E.SYN_REPORT)]
        self.b._read_device("/dev/input/pad")
        self.assertEqual(self.hub.events, [("right", True)])


if __name__ == "__main__":
    unittest.main()
