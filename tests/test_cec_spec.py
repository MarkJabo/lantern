"""docs/cec-behavior.md, case by case, on a simulated HDMI-CEC bus.

Real lantern_cec.CEC and lantern_power.Power; cec-ctl replaced by a recorder,
timers and threads run on a simulated clock. Each test is named after the case
it checks (C-01 ... C-37).

Run: python3 -m unittest discover tests
"""

import json
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_cec  # noqa: E402
import lantern_power  # noqa: E402

US, BOX = "2.0.0.0", "3.0.0.0"
TV_PICKS_US = bytes([0x0F, 0x86, 0x20, 0x00])        # TV: Set Stream Path 2.0.0.0
TV_PICKS_BOX = bytes([0x0F, 0x86, 0x30, 0x00])
TV_ROUTES_TO_US = bytes([0x0F, 0x80, 0x30, 0x00, 0x20, 0x00])
TV_ROUTING_INFO_US = bytes([0x0F, 0x81, 0x20, 0x00])
TV_APPS = bytes([0x0F, 0x82, 0x00, 0x00])            # TV: Active Source 0.0.0.0 (its own apps)
BOX_CLAIMS = bytes([0x4F, 0x82, 0x30, 0x00])         # playback device 1: Active Source 3.0.0.0
SOUNDBAR_CLAIMS = bytes([0x5F, 0x82, 0x40, 0x00])
TV_ASKS = bytes([0x0F, 0x85])                        # Request Active Source
BOX_ASKS = bytes([0x4F, 0x85])
SOUNDBAR_ASKS = bytes([0x5F, 0x85])
TV_STANDBY_ALL = bytes([0x0F, 0x36])
BOX_STANDBY_ALL = bytes([0x4F, 0x36])
STANDBY_TO_US = bytes([0x08, 0x36])
BOX_INACTIVE = bytes([0x4F, 0x9D, 0x30, 0x00])
TV_ASKS_OUR_POWER = bytes([0x08, 0x8F])
TV_MENU_REQUEST = bytes([0x08, 0x8D, 0x02])
TV_REPORTS_STANDBY = bytes([0x08, 0x90, 0x01])

CLAIMS = ("--image-view-on", "--text-view-on", "--active-source", "--system-audio-mode-request", "--standby")


class Sim:
    """Lantern on a simulated bus. `sent` holds every cec-ctl transmission (args
    without the device), `t` is the simulated monotonic clock."""

    def __init__(self, state="awake", engaged=True, mode="launcher", tv_power="on", settings=None,
                 active_source_reply=""):
        self.t = 1000.0
        self.sent, self.timers, self.logs = [], [], []
        self.reply = active_source_reply
        self.dir = tempfile.mkdtemp()
        Path(self.dir, "mode").write_text(mode)
        if state == "asleep":
            Path(self.dir, "power.json").write_text(json.dumps({"state": "asleep"}))
        self.conf = {"screensaver": "5", "sleep_after": "10", "cec": True, "standby_all": True}
        self.conf.update(settings or {})
        fake_threading = types.SimpleNamespace(Timer=self._timer, Thread=self._thread, Lock=threading.Lock,
                                               RLock=threading.RLock)
        self.patches = [unittest.mock.patch.object(lantern_cec, "_clock", lambda: self.t),
                        unittest.mock.patch.object(lantern_cec, "threading", fake_threading),
                        unittest.mock.patch.object(lantern_power, "threading", fake_threading)]
        for p in self.patches:
            p.start()
        c = self.cec = lantern_cec.CEC(log=self.logs.append)
        c.dev, c.phys, c.registered, c.log_addr, c.tv_power = 1, US, True, 8, tv_power
        c._run = self._run
        c._held_address = lambda: 8
        self.power = lantern_power.Power(Hub(), c, self.dir, lambda: self.conf, log=self.logs.append)
        self.power.hdmi_connected = lambda: True
        self.power.last_tv_poll = 1e18  # no TV power polls unless a test runs one
        self.power.started -= 3600      # past the start-up grace unless a test says otherwise
        self.power.mode = mode
        if state == "screensaver":
            self.power.state = "screensaver"
        self.power.confirmed = engaged and state == "awake"

    def stop(self):
        for p in self.patches:
            p.stop()

    # -- fakes
    def _run(self, *args, timeout=6):
        args = args[2:] if args[:1] == ("-d",) else args
        self.sent.append(args)
        if "--request-active-source" in args:
            return 0, self.reply
        if "--give-device-power-status" in args:
            return 0, "pwr-state: on (0x00)"
        if "--playback" in args:
            return 0, "Logical Address : 8"
        return 0, ""

    def _timer(self, delay, fn):
        entry = [self.t + delay, fn]
        self.timers.append(entry)
        return types.SimpleNamespace(start=lambda: None, daemon=True, cancel=lambda: self.timers.remove(entry))

    @staticmethod
    def _thread(target=None, args=(), kwargs=None, **_):
        return types.SimpleNamespace(start=lambda: target(*args, **(kwargs or {})))

    # -- driving
    def hear(self, *msgs, gap=0.2):
        for m in msgs:
            self.cec.heard(m)
            self.wait(gap)

    def wait(self, seconds):
        end = self.t + seconds
        while True:
            due = sorted((e for e in self.timers if e[0] <= end), key=lambda e: e[0])
            if not due:
                break
            self.timers.remove(due[0])
            self.t = max(self.t, due[0][0])
            due[0][1]()
        self.t = end

    def claims(self):
        return [a for a in self.sent if any(c in a for c in CLAIMS)]

    def answers(self):
        return [a for a in self.sent if "--active-source" in a]


class Hub:
    def publish(self, *a):
        pass


class Case(unittest.TestCase):
    def sim(self, **kw):
        s = Sim(**kw)
        self.addCleanup(s.stop)
        return s

    def assertNoClaims(self, s):
        self.assertEqual(s.claims(), [], "\n".join(s.logs))


class Startup(Case):
    def test_c01_start_awake_tv_on_only_asks(self):
        s = self.sim(engaged=False, tv_power=None)
        s.cec._ask_who_is_on_screen()
        s.hear(TV_APPS)  # the TV answering Lantern's own question names itself
        s.wait(10)
        self.assertEqual(s.sent, [("--to", "15", "--request-active-source")])
        self.assertIsNone(s.cec.active_phys)

    def test_c02_restart_while_asleep_stays_quiet_when_the_tv_names_lantern(self):
        s = self.sim(state="asleep", tv_power=None)
        self.assertEqual(s.power.state, "asleep")
        s.hear(TV_PICKS_US, TV_ASKS)
        s.wait(10)
        s.hear(TV_ASKS)
        self.assertNoClaims(s)

    def test_c03_restart_during_a_stream_doesnt_register_again(self):
        s = self.sim(mode="stream")
        s.cec.registered = False
        self.assertTrue(s.cec.register(reason="Lantern started"))
        self.assertEqual(s.sent, [])

    def test_c04_tv_appearing_after_start_registers_only(self):
        s = self.sim(tv_power=None)
        s.cec.registered = False
        s.cec._held_address = lambda: None
        s.cec._prefer_address = lambda la: 8
        s.cec.address_event("Event: State Change: PA: f.f.f.f, LA mask: 0x0000")
        self.assertEqual(s.sent, [])
        s.cec.address_event("Event: State Change: PA: 2.0.0.0, LA mask: 0x0000")
        self.assertEqual(s.sent, [("--playback", "--osd-name", "Lantern")])
        self.assertNoClaims(s)

    def test_c05_controllers_already_connected_at_start_are_not_presses(self):
        s = self.sim(state="asleep")
        s.power.started = lantern_power.time.monotonic()
        s.power.usb_pads({("USB pad", "1")})                 # the first scan
        s.power.controller_connected("Bluetooth pad", away_s=None)  # reported as Lantern starts
        self.assertEqual(s.power.state, "asleep")
        self.assertNoClaims(s)
        s.power.started -= 3600
        s.power.usb_pads({("USB pad", "1"), ("Another pad", "2")})  # plugged in later: deliberate
        self.assertEqual(s.power.state, "awake")
        self.assertIn(("--to", "0", "--image-view-on"), s.claims())


class TvPower(Case):
    def test_c06_c08_standby_then_tv_back_sends_nothing(self):
        for standby in (TV_STANDBY_ALL, BOX_STANDBY_ALL):
            with self.subTest(standby=standby.hex()):
                s = self.sim()
                s.hear(TV_PICKS_US)
                s.wait(5)
                s.sent.clear()
                s.hear(standby)
                self.assertEqual(s.cec.tv_power, "standby")
                self.assertIsNone(s.cec.active_phys)
                s.hear(TV_PICKS_US, TV_ASKS)  # back on, on Lantern's input
                s.wait(10)
                self.assertNoClaims(s)

    def test_c07_long_tv_off_forgets_everything_and_stays_quiet_on_return(self):
        s = self.sim()
        s.hear(TV_PICKS_US)
        s.wait(5)
        self.assertTrue(s.cec.confirmed_us)
        s.sent.clear()
        s.cec.address_event("Event: State Change: PA: f.f.f.f, LA mask: 0x0000")
        self.assertEqual((s.cec.active_phys, s.cec.tv_power, s.cec.confirmed_us), (None, None, False))
        s.wait(3600 * 8)
        s.cec.address_event("Event: State Change: PA: 2.0.0.0, LA mask: 0x0100")
        s.hear(TV_PICKS_US, TV_ASKS, SOUNDBAR_ASKS)
        s.wait(10)
        self.assertNoClaims(s)

    def test_c09_standby_to_lantern_only_sends_nothing(self):
        s = self.sim()
        s.hear(STANDBY_TO_US)
        self.assertNoClaims(s)


class TvRemote(Case):
    def test_c10_tv_on_on_lanterns_input_while_asleep(self):
        s = self.sim(state="asleep", tv_power="standby")
        s.hear(TV_PICKS_US, TV_ASKS)
        self.assertEqual(s.power.state, "awake")  # shows its screen
        self.assertFalse(s.power.confirmed)       # but isn't in use
        s.wait(30)
        s.hear(TV_ASKS)
        self.assertNoClaims(s)

    def test_c10_no_wake_on_lan_for_a_tv_wake(self):
        s = self.sim(state="asleep", tv_power="standby")
        woke = []
        s.power.wake_host = lambda: woke.append(1)
        s.hear(TV_PICKS_US)
        self.assertEqual(woke, [])

    def test_c11_tv_on_on_lanterns_input_while_awake(self):
        for state in ("awake", "screensaver"):
            with self.subTest(state=state):
                s = self.sim(state=state, tv_power="standby")
                s.hear(TV_ROUTING_INFO_US, TV_PICKS_US, TV_ASKS)
                s.wait(10)
                self.assertNoClaims(s)

    def test_c11_later_question_answered_only_when_in_use_and_confirmed(self):
        s = self.sim(tv_power="standby")
        s.hear(TV_PICKS_US)   # waking up on its last input: not a choice
        s.wait(12)
        s.hear(TV_ASKS)
        self.assertEqual(s.answers(), [])
        s.hear(TV_PICKS_US)   # chosen on a TV that's on: answered a moment later
        s.wait(5)
        s.hear(TV_ASKS)
        self.assertEqual(s.answers(), [("--to", "15", "--active-source", f"phys-addr={US}")] * 2)

    def test_c12_tv_on_on_another_input(self):
        for state in ("awake", "screensaver", "asleep"):
            with self.subTest(state=state):
                s = self.sim(state=state, tv_power="standby")
                s.hear(TV_PICKS_BOX, TV_ASKS)
                s.wait(10)
                self.assertNoClaims(s)
                self.assertIs(s.cec.input_is_us(), False)


class AnotherDevice(Case):
    def test_c13_one_touch_play_on_the_boxs_input(self):
        s = self.sim(state="asleep", tv_power="standby")
        s.hear(BOX_CLAIMS, TV_PICKS_BOX)
        s.wait(10)
        self.assertNoClaims(s)
        self.assertEqual(s.cec.active_phys, BOX)

    def test_c14_the_wake_race_in_every_order_and_state(self):
        orders = {"box first": (BOX_CLAIMS, TV_PICKS_US), "TV first": (TV_PICKS_US, BOX_CLAIMS)}
        for state in ("awake", "screensaver", "asleep"):
            for power in ("standby", None, "on"):  # power "on": stale, from before a long off
                for name, msgs in orders.items():
                    with self.subTest(state=state, power=power, order=name):
                        s = self.sim(state=state, tv_power=power)
                        if power == "on":
                            s.cec.address_event("Event: State Change: PA: f.f.f.f, LA mask: 0x0000")
                            s.cec.address_event("Event: State Change: PA: 2.0.0.0, LA mask: 0x0100")
                        s.hear(*msgs, gap=1.0)
                        s.wait(10)
                        s.hear(TV_ASKS, BOX_ASKS)
                        s.wait(30)
                        s.hear(TV_ASKS)
                        self.assertNoClaims(s)

    def test_c15_box_claims_while_the_tv_shows_lantern(self):
        for state in ("awake", "screensaver", "asleep"):
            with self.subTest(state=state):
                s = self.sim(state=state)
                s.hear(TV_PICKS_US)
                s.wait(5)  # past the echo window (C-16)
                s.sent.clear()
                s.power.tv_owned = True
                s.hear(BOX_CLAIMS)
                s.wait(10)
                s.hear(TV_ASKS)
                self.assertEqual(s.answers(), [])
                self.assertFalse(s.power.tv_owned)
                self.assertEqual(s.cec.active_phys, BOX)

    def test_c16_echo_keeps_tracking_but_cancels_the_answer(self):
        s = self.sim()
        s.hear(TV_PICKS_US, gap=0.5)
        s.hear(BOX_CLAIMS)
        s.wait(10)
        self.assertEqual(s.answers(), [])
        self.assertTrue(s.cec.input_is_us())  # tracking keeps the TV's choice

    def test_c17_box_claims_during_a_stream(self):
        s = self.sim(mode="stream")
        s.hear(BOX_CLAIMS)
        s.wait(10)
        self.assertNoClaims(s)

    def test_c18_soundbar_claims_are_ignored(self):
        s = self.sim()
        s.hear(TV_PICKS_US)
        s.hear(SOUNDBAR_CLAIMS)
        s.wait(5)
        self.assertEqual(s.cec.active_phys, US)
        self.assertEqual(len(s.answers()), 1)  # the TV's choice is answered as usual


class Queries(Case):
    def test_c19_question_answered_only_under_r3(self):
        cases = {"in use, TV confirmed": ({}, 1), "screensaver": ({"state": "screensaver"}, 0),
                 "asleep": ({"state": "asleep"}, 0), "not engaged": ({"engaged": False}, 0),
                 "classic Moonlight": ({"mode": "moonlight"}, 0)}
        for name, (kw, n) in cases.items():
            with self.subTest(name):
                s = self.sim(**kw)
                s.cec._set_active(US, "the TV")
                s.cec.confirmed_us = True
                s.hear(TV_ASKS)
                self.assertEqual(len(s.answers()), n)

    def test_c19_an_inferred_input_never_answers(self):
        s = self.sim()
        s.cec.assume_us("a game started from Lantern")
        s.hear(TV_ASKS, BOX_ASKS)
        self.assertEqual(s.answers(), [])

    def test_c19_not_while_the_tv_is_in_standby_or_unknown(self):
        for power in ("standby", None):
            with self.subTest(power=power):
                s = self.sim()
                s.hear(TV_PICKS_US)
                s.wait(5)
                s.sent.clear()
                s.cec.tv_power = power
                s.hear(TV_ASKS)
                self.assertEqual(s.answers(), [])

    def test_c20_set_stream_path_answered_after_a_delay_when_in_use(self):
        s = self.sim()
        s.hear(TV_PICKS_US, gap=0)
        self.assertEqual(s.answers(), [])
        s.wait(lantern_cec.ANSWER_DELAY + 0.1)
        self.assertEqual(len(s.answers()), 1)

    def test_c20_not_answered_when_lantern_isnt_in_use(self):
        for kw in ({"state": "screensaver"}, {"state": "asleep"}, {"engaged": False}):
            with self.subTest(**kw):
                s = self.sim(**kw)
                s.hear(TV_PICKS_US)
                s.wait(10)
                self.assertEqual(s.answers(), [])

    def test_c21_set_stream_path_elsewhere(self):
        s = self.sim()
        s.hear(TV_PICKS_BOX)
        s.wait(10)
        self.assertNoClaims(s)
        self.assertIs(s.cec.input_is_us(), False)

    def test_c22_routing_messages_are_never_answered(self):
        s = self.sim()
        s.hear(TV_ROUTES_TO_US, TV_ROUTING_INFO_US)
        s.wait(10)
        self.assertEqual(s.answers(), [])
        self.assertTrue(s.cec.input_is_us())

    def test_c23_inactive_source(self):
        s = self.sim()
        s.hear(BOX_CLAIMS, BOX_INACTIVE)
        s.wait(10)
        self.assertIsNone(s.cec.active_phys)
        self.assertNoClaims(s)
        self.assertFalse(any("--inactive-source" in a for a in s.sent))

    def test_c24_power_status_and_other_queries(self):
        s = self.sim()
        s.hear(TV_ASKS_OUR_POWER)
        self.assertEqual(s.sent[-1], ("--to", "0", "--report-power-status", "pwr-state=0"))
        s.power.state = "asleep"
        s.hear(TV_ASKS_OUR_POWER)
        self.assertEqual(s.sent[-1], ("--to", "0", "--report-power-status", "pwr-state=1"))
        s.hear(TV_MENU_REQUEST)
        self.assertEqual(s.sent[-1], ("--to", "0", "--feature-abort", "abort-msg=141,reason=0"))
        s.hear(TV_REPORTS_STANDBY)  # a reply, not a question: no answer
        self.assertEqual(len(s.sent), 3)
        self.assertNoClaims(s)


class Presses(Case):
    def test_c25_press_while_asleep_claims_whatever_the_tv_shows(self):
        s = self.sim(state="asleep")
        s.hear(BOX_CLAIMS)
        self.assertFalse(s.power.gate("a", True))  # swallowed
        self.assertEqual(s.claims(), [("--to", "0", "--image-view-on"),
                                      ("--to", "15", "--active-source", f"phys-addr={US}"),
                                      ("--to", "5", "--system-audio-mode-request", f"phys-addr={US}")])
        self.assertTrue(s.power.confirmed and s.power.tv_owned)

    def test_c25_no_soundbar_request_with_standby_all_off(self):
        s = self.sim(state="asleep", settings={"standby_all": False})
        s.power.gate("a", True)
        self.assertFalse(any("--system-audio-mode-request" in a for a in s.sent))

    def test_c26_press_while_awake(self):
        s = self.sim()
        s.hear(TV_PICKS_US)
        s.wait(5)
        s.sent.clear()
        s.power.gate("a", True)
        s.power.gate("home", True)
        self.assertNoClaims(s)  # the TV shows Lantern: nothing to do
        s.hear(BOX_CLAIMS)
        s.power.gate("a", True)
        self.assertNoClaims(s)
        s.power.gate("home", True)
        self.assertEqual(len(s.answers()), 1)  # Home brings Lantern back

    def test_c27_press_during_a_stream(self):
        s = self.sim(mode="stream")
        s.hear(TV_PICKS_US)
        s.wait(5)
        s.sent.clear()
        s.power.stream_press("a")
        self.assertNoClaims(s)
        s.hear(BOX_CLAIMS)
        s.power.stream_press("a")
        s.power.stream_press("b")  # at most once per STREAM_SWITCH_GAP
        self.assertEqual(len(s.answers()), 1)

    def test_c28_press_in_the_screensaver(self):
        s = self.sim(state="screensaver")
        s.hear(TV_PICKS_US)
        s.wait(5)
        s.sent.clear()
        s.power.gate("home", True)  # the TV already shows Lantern: just wake
        self.assertEqual((s.power.state, s.claims()), ("awake", []))
        s = self.sim(state="screensaver")
        s.hear(BOX_CLAIMS)
        s.power.gate("a", True)
        self.assertNoClaims(s)
        s.power.state = "screensaver"
        s.power.gate("home", True)
        self.assertEqual(len(s.answers()), 1)

    def test_c29_controller_turned_on(self):
        s = self.sim(state="asleep")
        s.power.controller_connected("pad", away_s=5)  # a dropped link
        self.assertEqual((s.power.state, s.claims()), ("asleep", []))
        s.power.controller_connected("pad", away_s=600)  # turned on
        self.assertEqual(s.power.state, "awake")
        self.assertEqual(len(s.answers()), 1)

    def test_c30_tv_remote_key(self):
        s = self.sim(state="asleep")
        s.power.gate("a", True, source="remote")
        self.assertEqual(s.power.state, "asleep")  # the TV isn't known to show Lantern
        s.hear(TV_PICKS_US)
        s.wait(10)
        s.power.state = "asleep"
        s.power.gate("a", True, source="remote")
        self.assertEqual(s.power.state, "awake")
        self.assertNoClaims(s)
        s.power.tv_owned = True
        s.power.on_activity("remote", "a")
        self.assertFalse(s.power.tv_owned)

    def test_c32_settings_and_launch_send_only_what_was_asked(self):
        s = self.sim(mode="launcher")
        s.power.mode = "launcher"
        Path(s.dir, "mode").write_text("stream")
        s.power._tick()  # a game started from Lantern: an inference, nothing sent
        self.assertNoClaims(s)
        s.hear(TV_ASKS)
        self.assertEqual(s.answers(), [])


class GoingIdle(Case):
    def test_c33_tv_turned_off_with_its_remote(self):
        s = self.sim(tv_power="on")
        s.cec.query_power = lambda: "standby"
        s.power.last_tv_on = s.power.last_input = 0
        s.power._poll_tv()
        self.assertEqual(s.power.state, "asleep")
        self.assertNoClaims(s)

    def test_c34_screensaver_sends_nothing_and_answers_nothing(self):
        s = self.sim()
        s.hear(TV_PICKS_US)
        s.wait(5)
        s.sent.clear()
        s.power.last_input = lantern_power.time.time() - 6 * 60
        s.power._tick()
        self.assertEqual(s.power.state, "screensaver")
        s.hear(TV_ASKS, TV_PICKS_US)
        s.wait(10)
        self.assertNoClaims(s)

    def test_c35_idle_sleep_only_turns_off_a_tv_lantern_owns(self):
        s = self.sim()
        s.power.gate("a", True)
        s.power.tv_on("test", "press")
        s.sent.clear()
        s.power.last_input = lantern_power.time.time() - 11 * 60
        s.power._tick()
        self.assertEqual(s.claims(), [("--to", "15", "--standby")])
        # Another device took the screen meanwhile: screensaver only.
        s = self.sim()
        s.power.tv_on("test", "press")
        s.hear(BOX_CLAIMS)
        s.sent.clear()
        s.power.last_input = lantern_power.time.time() - 11 * 60
        s.power._tick()
        self.assertNoClaims(s)
        self.assertTrue(s.power.dormant)

    def test_r5_sleep_timer_leaves_another_devices_show_alone(self):
        s = self.sim()
        s.hear(BOX_CLAIMS)
        s.power.sleep("timer")
        self.assertEqual(s.power.state, "asleep")
        self.assertNoClaims(s)
        s = self.sim()
        s.power.sleep("menu")  # the menu is on screen: always
        self.assertEqual(s.claims(), [("--to", "15", "--standby")])

    def test_c36_classic_moonlight_and_desktop_never_answer(self):
        for mode in ("moonlight", "off"):
            with self.subTest(mode=mode):
                s = self.sim(mode=mode)
                s.hear(TV_PICKS_US)
                s.wait(10)
                s.hear(TV_ASKS)
                self.assertNoClaims(s)


class ReviewFindings(Case):
    """Sequences an independent review found; each made Lantern send something it mustn't."""

    def test_c14_stale_tv_power_after_a_silent_tv_off(self):
        for press in (False, True):
            with self.subTest(press_before_question=press):
                s = self.sim(tv_power="on")  # stale: the TV went off without saying so
                s.hear(BOX_CLAIMS, gap=1.0)
                s.hear(TV_PICKS_US)          # waking up on its last input
                s.wait(12)
                if press:
                    s.power.gate("a", True)
                s.hear(TV_ASKS)
                self.assertEqual(s.answers(), [])
                self.assertEqual(s.cec.active_phys, BOX)

    def test_ownership_ends_with_sleep_and_standby(self):
        s = self.sim()
        s.power.gate("a", True)
        s.power.tv_on("test", "press")
        self.assertTrue(s.power.tv_owned)
        s.hear(TV_STANDBY_ALL)
        self.assertFalse(s.power.tv_owned)
        s.power.tv_on("test", "press")
        s.power.sleep("TV turned off", tv=False)
        self.assertFalse(s.power.tv_owned)

    def test_safety_net_after_the_tv_woke_on_lanterns_input_leaves_it_alone(self):
        s = self.sim(state="asleep", tv_power="standby")
        s.hear(TV_PICKS_US)  # TV on with its own remote; Lantern shows its screen
        s.power.woke_at = lantern_power.time.time() - lantern_power.SAFETY_S - 1
        s.power._tick()      # nobody used Lantern: back to sleep...
        self.assertEqual(s.power.state, "asleep")
        self.assertNoClaims(s)  # ...without turning off a TV someone else may be using

    def test_safety_net_turns_off_a_tv_that_chose_lantern(self):
        s = self.sim(engaged=False)
        s.hear(TV_PICKS_US)  # chosen on a TV that was on: confirmed
        s.wait(5)
        s.sent.clear()
        s.power.woke_at = lantern_power.time.time() - lantern_power.SAFETY_S - 1
        s.power._tick()
        self.assertEqual(s.claims(), [("--to", "15", "--standby")])

    def test_c31_volume_keys_never_wake_or_claim(self):
        for state in ("asleep", "screensaver"):
            with self.subTest(state=state):
                s = self.sim(state=state)
                s.hear(BOX_CLAIMS)
                s.power.on_activity("volume", None)
                self.assertEqual(s.power.state, state)
                self.assertNoClaims(s)
        s = self.sim(engaged=False)
        s.power.on_activity("volume", None)
        self.assertFalse(s.power.confirmed)

    def test_box_sharing_lanterns_logical_address_still_wins(self):
        s = self.sim()
        s.cec.log_addr = 4
        s.hear(TV_PICKS_US)
        s.wait(5)
        s.sent.clear()
        s.power.tv_owned = True
        s.hear(BOX_CLAIMS)  # from logical address 4, like Lantern
        s.wait(15)
        s.hear(TV_ASKS)
        self.assertEqual(s.cec.active_phys, BOX)
        self.assertFalse(s.power.tv_owned)
        self.assertEqual(s.answers(), [])

    def test_a_claim_heard_while_lantern_switches_wins(self):
        s = self.sim(state="asleep")
        run = s._run

        def racing(*args, **kw):
            out = run(*args, **kw)
            if "--active-source" in args:
                s.cec.heard(BOX_CLAIMS)  # the box's claim lands while cec-ctl is still returning
            return out
        s.cec._run = racing
        s.power.gate("a", True)
        self.assertEqual(s.cec.active_phys, BOX)
        self.assertFalse(s.cec.confirmed_us)
        s.wait(15)
        s.hear(TV_ASKS)
        self.assertEqual(len(s.answers()), 1)  # only the press's own claim

    def test_usb_pad_dropping_out_briefly_is_not_plugged_in(self):
        s = self.sim(state="asleep")
        pad = ("Wireless pad", "1")
        s.power.usb_pads({pad}, now=100)
        s.power.usb_pads(set(), now=200)
        s.power.usb_pads({pad}, now=202)  # a dongle's pad back after 2 s
        self.assertEqual(s.power.state, "asleep")
        s.power.usb_pads(set(), now=300)
        s.power.usb_pads({pad}, now=400)  # plugged back in a while later
        self.assertEqual(s.power.state, "awake")

    def test_controller_reconnecting_by_itself_after_its_idle_turn_off(self):
        s = self.sim(state="asleep")
        s.power.controller_connected("pad", away_s=1, idle_off=True)
        self.assertEqual((s.power.state, s.claims()), ("asleep", []))
        s.power.controller_connected("pad", away_s=60, idle_off=True)
        self.assertEqual(s.power.state, "awake")

    def test_sleep_timer_after_an_echo_leaves_the_box_alone(self):
        s = self.sim()
        s.hear(TV_PICKS_US, gap=0.5)
        s.hear(BOX_CLAIMS)  # inside the echo window: tracking still says Lantern
        self.assertTrue(s.cec.input_is_us())
        s.power.sleep("timer")
        self.assertNoClaims(s)


class StaleTvPower(Case):
    """The TV went to standby without saying so (common): Lantern's last "on" expires."""

    def test_tv_naming_lantern_long_after_a_box_claim_on_a_silently_off_tv(self):
        s = self.sim(mode="stream", tv_power="on")
        s.wait(lantern_cec.TV_POWER_FRESH + 600)   # the TV went off silently a while ago
        s.hear(BOX_CLAIMS)                         # the box's One Touch Play
        s.wait(12)                                 # the TV takes a while to boot...
        s.hear(TV_PICKS_US)                        # ...and names its last input
        s.wait(10)
        s.hear(TV_ASKS)
        self.assertEqual(s.answers(), [])

    def test_safety_net_after_a_silent_tv_off_leaves_the_tv_alone(self):
        s = self.sim(state="asleep", tv_power="on")
        s.wait(lantern_cec.TV_POWER_FRESH + 600)
        s.hear(TV_PICKS_US)  # turned on with its own remote: waking on its last input
        self.assertFalse(s.cec.confirmed_us)
        s.power.woke_at = lantern_power.time.time() - lantern_power.SAFETY_S - 1
        s.power._tick()
        self.assertNoClaims(s)

    def test_fresh_power_keeps_answers_working(self):
        s = self.sim(tv_power="on")
        s.hear(TV_PICKS_US)
        s.wait(5)
        s.cec.tv_power = "on"  # a poll
        s.wait(60)
        s.cec.tv_power = "on"  # the next poll
        s.hear(TV_ASKS)
        self.assertEqual(len(s.answers()), 2)

    def test_losing_track_of_the_tv_ends_ownership(self):
        for how in ("address", "report"):
            with self.subTest(how=how):
                s = self.sim()
                s.power.tv_on("test", "press")
                self.assertTrue(s.power.tv_owned)
                if how == "address":
                    s.cec.address_event("Event: State Change: PA: f.f.f.f, LA mask: 0x0000")
                else:
                    s.hear(TV_REPORTS_STANDBY)
                self.assertFalse(s.power.tv_owned)

    def test_tv_is_polled_during_games_and_asleep(self):
        s = self.sim(mode="stream")
        s.power.last_tv_poll = 0
        s.power._tick()
        self.assertIn(("--to", "0", "--give-device-power-status"), s.sent)
        s = self.sim(state="asleep")
        s.power.last_tv_poll = s.power.last_tv_on = s.power.last_input = 0
        s.power._tick()
        self.assertIn(("--to", "0", "--give-device-power-status"), s.sent)


class Settings(Case):
    def test_c37_cec_off_sends_nothing_at_all(self):
        s = self.sim(settings={"cec": False})
        s.hear(TV_PICKS_US)
        s.wait(10)
        s.hear(TV_ASKS, TV_ASKS_OUR_POWER, TV_MENU_REQUEST)
        s.cec._ask_who_is_on_screen()
        s.power.gate("home", True)
        s.power.state = "asleep"
        s.power.gate("a", True)
        self.assertEqual(s.sent, [])


class BusLogNotes(Case):
    def test_suppressed_answers_are_logged_with_the_state(self):
        import os
        s = self.sim(engaged=False)
        s.cec.bus_log = os.path.join(s.dir, "cec.log")
        s.cec._set_active(US, "the TV")
        s.hear(TV_ASKS)
        text = open(s.cec.bus_log).read()
        self.assertIn("NOTE the TV asked who is on screen; not answering (Lantern isn't in use", text)
        self.assertIn("[TV on, input 2.0.0.0 (the TV)", text)


if __name__ == "__main__":
    unittest.main()
