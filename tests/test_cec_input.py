"""Which input the TV shows, from what's announced on the HDMI-CEC bus.

Replays a real capture: the TV switched to the Pi (2.0.0.0) and back to a box
on HDMI 3, with an audio system on HDMI 4 that always claims to be on screen.

Run: python3 -m unittest discover tests
"""

import sys
import time
import unittest
import unittest.mock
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

    def test_a_device_taking_the_screen_back_right_after_lantern_counts(self):
        # The PS button switched the TV to Lantern; the box on HDMI 3 claims the
        # screen straight back. The TV follows it, so Lantern must know, or the
        # next press thinks the TV already shows Lantern and sends nothing.
        c = cec()
        c.dev, c.registered = 1, True
        c.heard(BOX3_CLAIMS, now=time.monotonic() - 30)
        with unittest.mock.patch.object(c, "_run", return_value=(0, "")):
            c.tv_on(audio=False, reason="test")
        self.assertTrue(c.input_is_us())
        c.heard(BOX3_CLAIMS, now=time.monotonic() + 0.5)
        self.assertFalse(c.input_is_us())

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

    def rig(self, awake=True):
        c = cec()
        sent, later = [], []
        c._announce = lambda why: sent.append(why)
        c._announce_later = lambda why: later.append((why, c._claim_gen))
        c.may_claim = lambda: awake
        return c, sent, later

    def test_answers_the_tv_choosing_its_input_a_moment_later(self):
        c, sent, later = self.rig()
        c.heard(TV_PICKS_HDMI3, now=10)
        self.assertEqual(later, [])  # another input: nothing
        c.heard(TV_PICKS_PI, now=20)
        self.assertEqual((sent, len(later)), ([], 1))  # not at once

    def test_answers_who_is_on_screen_only_when_it_is_lantern(self):
        c, sent, later = self.rig()
        ask = bytes([0x0F, 0x85])  # the TV: Request Active Source
        c.heard(TV_PICKS_HDMI3, now=10)
        c.heard(ask, now=11)
        self.assertEqual(sent, [])
        c.heard(TV_PICKS_PI, now=20)
        c.heard(ask, now=30)
        self.assertEqual(len(sent), 1)

    def test_idle_or_asleep_never_answers(self):
        c, sent, later = self.rig(awake=False)
        c.heard(TV_PICKS_PI, now=20)
        c.heard(bytes([0x0F, 0x85]), now=30)
        c.heard(bytes([0x4F, 0x85]), now=31)  # a box asking
        self.assertEqual(sent, [])

    def test_another_device_turning_on_wins(self):
        # An Apple TV's One Touch Play: the TV wakes on its previous input
        # (Lantern's), then the box says it's the active source. Lantern's
        # pending answer is dropped.
        import threading
        c = cec()
        sent = []
        c._announce = lambda why: sent.append(why)
        c.may_claim = lambda: True
        c.heard(STANDBY_ALL, now=5)  # the TV was off
        timers = []
        with unittest.mock.patch.object(threading, "Timer", lambda d, fn: timers.append(fn) or unittest.mock.Mock()):
            c.heard(TV_PICKS_PI, now=20)  # wakes on its last input
            c.heard(BOX3_CLAIMS, now=21)  # the box that woke it
        for fire in timers:
            fire()
        self.assertEqual(sent, [])
        self.assertEqual(c.active_phys, "3.0.0.0")

    def test_an_echo_keeps_the_tvs_choice_but_cancels_the_answer(self):
        # Switching to the Pi with the TV remote; the box repeats its old claim.
        # Input tracking keeps the TV's choice, but any claim by another device
        # cancels Lantern's answer (another device always wins).
        import threading
        c = cec()
        sent = []
        c._announce = lambda why: sent.append(why)
        c.may_claim = lambda: True
        timers = []
        with unittest.mock.patch.object(threading, "Timer", lambda d, fn: timers.append(fn) or unittest.mock.Mock()):
            c.heard(TV_PICKS_PI, now=200)
            c.heard(BOX3_CLAIMS, now=200.5)
        timers[0]()
        self.assertEqual(sent, [])
        self.assertTrue(c.input_is_us())

    def test_answer_goes_out_when_nobody_else_claims(self):
        import threading
        c = cec()
        sent = []
        c._announce = lambda why: sent.append(why)
        timers = []
        with unittest.mock.patch.object(threading, "Timer", lambda d, fn: timers.append(fn) or unittest.mock.Mock()):
            c.heard(TV_PICKS_PI, now=20)
        state = {"awake": False}
        c.may_claim = lambda: state["awake"]
        timers[0]()
        self.assertEqual(sent, [])  # still idle 3 s later: nothing
        state["awake"] = True
        timers[0]()
        self.assertEqual(len(sent), 1)

    def test_address_struct_matches_the_kernel(self):
        self.assertEqual(lantern_cec.LOG_ADDRS.size, 92)  # sizeof(struct cec_log_addrs)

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


class BusLog(unittest.TestCase):
    def test_messages_in_words(self):
        d = lantern_cec.describe
        self.assertEqual(d(BOX3_CLAIMS), "4 (playback device 1) -> 15 (everyone): ACTIVE_SOURCE 3.0.0.0  [4f 82 30 00]")
        self.assertIn("ROUTING_CHANGE 3.0.0.0 to 2.0.0.0", d(ROUTING_TO_PI))
        self.assertIn("-> 0 (the TV): IMAGE_VIEW_ON", d(bytes([0x40, 0x04])))
        self.assertIn("REPORT_POWER_STATUS standby", d(bytes([0x08, 0x90, 0x01])))
        self.assertIn("FEATURE_ABORT GIVE_DEVICE_POWER_STATUS, reason 0", d(bytes([0x08, 0x00, 0x8F, 0x00])))
        self.assertIn("SET_OSD_NAME 'Apple TV'", d(bytes([0x48, 0x47]) + b"Apple TV"))
        self.assertIn(": poll", d(bytes([0x88])))
        self.assertIn("opcode 0x99 01", d(bytes([0x0F, 0x99, 0x01])))

    def test_sent_messages_and_their_answers(self):
        r = lantern_cec.CEC._tx_result
        self.assertEqual(r(0, "Transmit from Playback Device 2 to TV (8 to 0):\nIMAGE_VIEW_ON (0x04)\n"), "acknowledged")
        self.assertIn("NACK", r(0, "Transmit ...\n\tTx, Not Acknowledged (4)\n"))
        reply = ("Transmit from Playback Device 2 to TV (8 to 0):\nGIVE_DEVICE_POWER_STATUS (0x8f)\n"
                 "    Received from TV (0):\n    REPORT_POWER_STATUS (0x90):\n\tpwr-state: on (0x00)\n"
                 "\tSequence: 12843 Tx Timestamp: 1.0s\n")
        self.assertEqual(r(0, reply), "reply from TV (0): REPORT_POWER_STATUS (0x90): pwr-state: on (0x00)")
        self.assertTrue(r(124, "timed out").startswith("failed (124)"))

    def test_log_file_gets_every_send_with_a_timestamp_and_rotates(self):
        import os
        import re
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            c = cec()
            c.bus_log = os.path.join(d, "cec.log")
            c.dev = 1
            ok = unittest.mock.Mock(returncode=0, stdout="Transmit from Playback Device 2 to all (8 to 15):\n", stderr="")
            with unittest.mock.patch("subprocess.run", return_value=ok):
                c._run("-d", "1", "--to", "15", "--request-active-source")
                c._run("-d", "1")  # a status read: not a transmission, not logged
            line = open(c.bus_log).read()
            self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} SENT --to 15 --request-active-source: acknowledged\n$")
            with unittest.mock.patch.object(lantern_cec, "BUS_LOG_MAX", 10):
                c.bus("HEARD something")
            self.assertTrue(os.path.exists(c.bus_log + ".old"))
            self.assertTrue(re.search("HEARD something", open(c.bus_log).read()))

    def test_no_log_file_no_writes(self):
        cec().bus("HEARD nothing")  # bus_log is None: quietly nothing


if __name__ == "__main__":
    unittest.main()
