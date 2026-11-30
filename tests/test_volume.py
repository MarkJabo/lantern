"""Volume over HDMI-CEC or PipeWire.

Run: python3 -m unittest discover tests
"""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_volume as lv  # noqa: E402

REPORT = """Transmit from Playback Device 2 to Audio System (8 to 5):
GIVE_AUDIO_STATUS (0x71)
    Received from Audio System (5):
    REPORT_AUDIO_STATUS (0x7a):
\taud-mute-status: off (0x00)
\taud-vol-status: 21 (0x15)
"""


class Hub:
    def __init__(self):
        self.events = []

    def publish(self, name, data):
        self.events.append((name, data))


class FakeCEC:
    """An audio system that steps by one per key press and reports its level."""

    def __init__(self, level=20, answers=True):
        self.level, self.muted, self.answers, self.presses = level, False, answers, []

    def _ensure(self):
        return True

    def _d(self):
        return ["-d", "1"]

    def _run(self, *args, timeout=6):
        args = list(args)
        if "--user-control-pressed" in args:
            cmd = args[args.index("--user-control-pressed") + 1]
            self.presses.append(cmd)
            if cmd.endswith("volume-up"):
                self.level += 1
            elif cmd.endswith("volume-down"):
                self.level -= 1
            elif cmd.endswith("=mute"):
                self.muted = not self.muted
        if not self.answers:
            return 0, "Transmit ... NACK"
        return 0, (f"\taud-mute-status: {'on' if self.muted else 'off'} (0x00)\n"
                   f"\taud-vol-status: {self.level} (0x{self.level:02x})\n")


def make(cec, pi=(50, False)):
    v = lv.Volume(cec, Hub(), lambda: {"cec": True}, log=lambda m: None)
    v.pi_state = list(pi)
    v.pi_get = lambda: tuple(v.pi_state)
    v.pi_set = lambda lvl: v.pi_state.__setitem__(0, lvl)
    v.pi_mute = lambda how: v.pi_state.__setitem__(1, (not v.pi_state[1]) if how == "toggle" else bool(how))
    return v


def PROBE_EVERY_LEFT(v):
    return lv.PROBE_EVERY - (time.time() - v.last_probe)


def settle(v, timeout=3):
    end = time.time() + timeout
    while time.time() < end:
        with v.cv:
            if not v.pending and v.target is None and v.mute_req is None:
                break
        time.sleep(0.02)
    time.sleep(0.05)


class ParseTest(unittest.TestCase):
    def test_audio_status(self):
        self.assertEqual(lv.parse_audio_status(REPORT), (21, False))
        self.assertIsNone(lv.parse_audio_status("NACK"))

    def test_wpctl(self):
        self.assertEqual(lv.parse_wpctl("Volume: 0.40 [MUTED]\n"), (40, True))
        self.assertEqual(lv.parse_wpctl("Volume: 1.00\n"), (100, False))
        self.assertIsNone(lv.parse_wpctl(""))


class CECTest(unittest.TestCase):
    def test_probe_picks_cec_and_pins_pi_to_100(self):
        v = make(FakeCEC(20), pi=(50, True))
        v._probe()
        self.assertEqual((v.backend, v.level), ("cec", 20))
        self.assertEqual(v.pi_state, [100, False])

    def test_steps_and_target(self):
        cec = FakeCEC(20)
        v = make(cec)
        v.start()
        settle(v)
        v.step(1)
        v.step(1)
        settle(v)
        self.assertEqual((cec.level, v.level), (22, 22))
        v.set_level(18)
        settle(v)
        self.assertEqual((cec.level, v.level), (18, 18))
        v.mute()
        settle(v)
        self.assertTrue(v.muted)

    def test_held_key_doesnt_pile_up(self):
        v = make(FakeCEC(20))
        for _ in range(20):
            v.step(1, "key", repeat=True)
        self.assertLessEqual(v.pending, 3)

    def test_a_known_soundbar_that_doesnt_answer_keeps_cec(self):
        import tempfile
        mem = Path(tempfile.mkdtemp()) / "volume.json"
        cec = FakeCEC(20)
        v = make(cec, pi=(100, False))
        v.memory = str(mem)
        v._probe()
        self.assertTrue(mem.exists())
        # After a restart the soundbar is asleep and doesn't answer.
        cec.answers = False
        v2 = make(cec, pi=(100, False))
        v2.memory = str(mem)
        v2._probe()
        self.assertEqual(v2.backend, "cec")
        self.assertEqual(v2.pi_state, [100, False])  # the Pi's output is left alone
        self.assertLess(PROBE_EVERY_LEFT(v2), 30)    # and it asks again soon

    def test_a_new_pi_output_starts_at_100_then_keeps_the_users_level(self):
        import tempfile
        cec = FakeCEC(20, answers=False)
        v = make(cec, pi=(50, True))
        v.memory = str(Path(tempfile.mkdtemp()) / "volume.json")
        v.pi_output = lambda: "hdmi-stereo"
        v._probe()
        self.assertEqual(v.pi_state, [100, False])
        self.assertEqual((v.backend, v.level), ("pipewire", 100))
        v.pi_state = [35, False]  # the user turned it down
        v._probe()
        self.assertEqual(v.pi_state, [35, False])

    def test_falls_back_to_pipewire(self):
        v = make(FakeCEC(answers=False), pi=(40, False))
        v._probe()
        self.assertEqual((v.backend, v.level), ("pipewire", 40))
        v.start()
        v.step(1)
        settle(v)
        self.assertEqual(v.level, 45)


if __name__ == "__main__":
    unittest.main()
