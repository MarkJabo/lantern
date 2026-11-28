"""
Console-style power behaviour: screensaver, sleep, wake, sleep timer.

States
  awake        the launcher is in use
  screensaver  idle for a while: ambient animation over the launcher
  asleep       TV told to go to standby (HDMI-CEC), UI dimmed, background work paused

Idle time only counts while the launcher is on screen (lantern-session writes
the current mode to ~/.local/state/lantern/mode), never during a stream.

Wake triggers: any button on a controller, keyboard or TV remote; a
controller connecting while asleep. The press that wakes Lantern is swallowed
so it never also activates something.

The TV input is only switched (CEC active source) when Lantern was asleep or
the controller's Home / PS / Xbox button is pressed, so a bumped controller
doesn't hijack the TV while someone watches something else.
"""

import json
import threading
import time
from pathlib import Path


class Power:
    def __init__(self, hub, cec, state_dir, settings, log=print):
        self.hub = hub
        self.cec = cec
        self.settings = settings          # () -> dict of current settings
        self.log = log
        self.mode_file = Path(state_dir) / "mode"
        self.persist_file = Path(state_dir) / "power.json"
        self.state = "awake"
        self.mode = "launcher"
        self.last_input = time.time()
        self.swallowed = set()
        self.timer_deadline = None        # sleep timer, epoch seconds
        self.timer_minutes = None
        self.last_tv_on = 0
        self.last_tv_poll = 0
        self.claimed = False              # Lantern made itself the TV's active input (CEC)
        self.hdmi_blip = 0                # last time the HDMI connection dropped
        # Lantern "owns" the TV after turning it on or switching it to Lantern,
        # until anything happens on the TV itself (an HDMI blip, its remote).
        # Idle sleep only turns the TV off while Lantern owns it.
        self.tv_owned = False
        self.dormant = False              # idle past the sleep time, but left the TV alone
        self._hdmi_was = True
        self.lock = threading.RLock()
        # Hooks set by the API
        self.end_stream = None            # () -> None: stop Moonlight
        self.wake_host = None             # () -> None: Wake-on-LAN the selected host if it's offline
        self.maybe_update = None          # () -> None: install a pending update (called while asleep)
        self.on_mode = None               # (mode) -> None: the screen changed (launcher / stream / ...)
        self._restore()

    # ------------------------------------------------------------ persistence
    def _restore(self):
        """Stay asleep across an API restart (e.g. an automatic update ran while asleep)."""
        try:
            data = json.loads(self.persist_file.read_text())
            if data.get("state") == "asleep" and time.time() - data.get("t", 0) < 86400:
                self.state = "asleep"
        except (OSError, ValueError):
            pass

    def _persist(self):
        try:
            self.persist_file.write_text(json.dumps({"state": self.state, "t": time.time()}))
        except OSError:
            pass

    # ------------------------------------------------------------ settings
    def _minutes(self, key):
        v = str(self.settings().get(key, "off"))
        return int(v) if v.isdigit() else 0

    def _cec_on(self):
        return bool(self.settings().get("cec", True))

    # ------------------------------------------------------------ status
    def status(self):
        left = None
        if self.timer_deadline:
            left = max(0, int(self.timer_deadline - time.time()))
        return {"state": self.state, "mode": self.mode, "idle": int(time.time() - self.last_input),
                "screensaver_min": self._minutes("screensaver"), "sleep_min": self._minutes("sleep_after"),
                "timer_left": left, "timer_minutes": self.timer_minutes}

    def _set_state(self, state, reason=""):
        if state == self.state:
            return
        self.log(f"power: {self.state} -> {state}" + (f" ({reason})" if reason else ""))
        self.state = state
        self._persist()
        self.hub.publish("power", self.status())

    # ------------------------------------------------------------ actions
    def tv_on(self, why=""):
        if self._cec_on():
            self.log(f"cec: switching the TV to Lantern ({why or 'wake'})")
            self.last_tv_on = time.time()
            self.claimed = True  # we just made ourselves the TV's active input
            self.tv_owned = True
            audio = bool(self.settings().get("standby_all", True))
            threading.Thread(target=self.cec.tv_on, kwargs={"audio": audio}, daemon=True).start()

    def wake(self, reason="", switch_input=None):
        with self.lock:
            was = self.state
            self.last_input = time.time()
            if switch_input is None:
                switch_input = was == "asleep"
            if switch_input:
                self.tv_on(reason)
            if was == "asleep" and self.wake_host:
                threading.Thread(target=self.wake_host, daemon=True).start()
            self._set_state("awake", reason)
            return was

    def sleep(self, reason="", tv=True):
        with self.lock:
            if self.mode == "stream" and reason != "timer":
                return False
            if tv and self._cec_on():
                threading.Thread(target=self._tv_off_if_ours, args=(reason,), daemon=True).start()
            self._set_state("asleep", reason)
            return True

    def _tv_off_if_ours(self, reason):
        """Standby the TV, unless someone may be watching something else:
        Lantern dozing off mustn't turn off another device's show.
        Choosing Sleep in the menu always turns the TV off."""
        if reason not in ("menu", "timer"):
            # A playback device (another streaming box) saying it's on screen.
            # Soundbars (logical address 5) answer for themselves regardless,
            # and the TV answers 0.0.0.0, so neither tells us anything.
            src, la = self.cec.active_source()
            if src and la not in (0, 5) and src != self.cec.phys:
                self.log(f"power: not turning the TV off, another device ({src}) is on screen")
                return
        everything = bool(self.settings().get("standby_all", True))
        self.log("cec: standby " + ("for every HDMI device" if everything else "for the TV"))
        self.cec.tv_off(everything=everything)

    def set_timer(self, minutes):
        with self.lock:
            minutes = int(minutes or 0)
            self.timer_minutes = minutes or None
            self.timer_deadline = time.time() + minutes * 60 if minutes else None
            self.hub.publish("power", self.status())

    def activity(self, kind="ui"):
        """Input the UI saw (keyboard) or that isn't a controller button."""
        with self.lock:
            self.last_input = time.time()
            if self.state != "awake":
                self.wake(f"{kind} input")

    # ------------------------------------------------------------ input bridge hooks
    def gate(self, button, down):
        """Called for every controller button transition. False = swallow it."""
        with self.lock:
            if down:
                self.last_input = time.time()
                if self.state != "awake":
                    self.wake(f"controller: {button}", switch_input=self.state == "asleep" or button == "home")
                    self.swallowed.add(button)
                    return False
                if button == "home" and self.mode == "launcher":
                    # The Home / PS / Xbox button brings Lantern to the screen. Not
                    # during a game: there the button belongs to the game.
                    self.tv_on("Home button")
                return True
            if button in self.swallowed:
                self.swallowed.discard(button)
                return False
            return True

    def on_activity(self, kind, button=None):
        with self.lock:
            self.last_input = time.time()
            if kind == "remote":
                self.tv_owned = False  # someone is using the TV's own remote
            # Controller presses are handled (and swallowed) in gate(); the
            # keyboard and TV remote reach the UI directly, so wake here.
            # The TV's own remote never switches the input: its keys only reach
            # Lantern when the TV is already showing it, and turning the TV on
            # with its remote mustn't pull it away from whatever someone wants.
            if kind in ("keyboard", "remote") and self.state != "awake":
                self.wake(f"{kind} input" + (f": {button}" if button else ""),
                          switch_input=kind == "keyboard" and self.state == "asleep")

    def controller_connected(self, name=""):
        with self.lock:
            if self.state == "asleep":
                self.wake(f"{name or 'controller'} connected", switch_input=True)
            else:
                self.last_input = time.time()
                if self.state == "screensaver":
                    self.wake("controller connected", switch_input=False)

    # ------------------------------------------------------------ loop
    def _read_mode(self):
        try:
            return self.mode_file.read_text().strip() or "launcher"
        except OSError:
            return "launcher"

    def run(self):
        while True:
            time.sleep(1)
            try:
                self._tick()
            except Exception as e:
                self.log(f"power: {e!r}")

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="power").start()

    @staticmethod
    def _hdmi_connected():
        import glob
        for path in glob.glob("/sys/class/drm/card*-HDMI-A-*/status"):
            try:
                with open(path) as f:
                    if f.read().strip() == "connected":
                        return True
            except OSError:
                pass
        return False

    def _tick(self):
        now = time.time()
        mode = self._read_mode()
        hdmi = self._hdmi_connected()
        if not hdmi and self._hdmi_was:
            self.hdmi_blip = now
            self.tv_owned = False  # input switched or TV turned off: not ours to turn off any more
        self._hdmi_was = hdmi
        with self.lock:
            if mode != self.mode:
                if self.mode == "stream" and mode == "launcher":
                    self.last_input = now  # back from a game: start the idle clock fresh
                self.mode = mode
                if self.on_mode:
                    self.on_mode(mode)
                self.hub.publish("power", self.status())

            # Sleep timer (runs during streams too)
            if self.timer_deadline and now >= self.timer_deadline:
                self.timer_deadline = self.timer_minutes = None
                self.log("power: sleep timer fired")
                if self.mode == "stream" and self.end_stream:
                    self.end_stream()
                self.sleep("timer")
                return

            if self.mode != "launcher":
                return

            idle = now - self.last_input
            ss, sl = self._minutes("screensaver"), self._minutes("sleep_after")
            if idle < (sl or 10 ** 9) * 60:
                self.dormant = False
            if self.state == "awake" and ss and idle >= ss * 60 and (not sl or ss < sl):
                self._set_state("screensaver", "idle")
            if self.state in ("awake", "screensaver") and sl and idle >= sl * 60 and not self.dormant:
                if self.tv_owned or self._tv_shows_lantern():
                    self.sleep("idle")
                else:
                    # Someone may be using the TV: only the screensaver, TV and soundbar untouched.
                    self.dormant = True
                    self.log("power: idle, but Lantern didn't turn the TV on; leaving it alone")
                    if self.state != "screensaver":
                        self._set_state("screensaver", "idle")

            # The TV was switched off with its own remote: go to sleep too.
            if self.state != "asleep" and self._cec_on() and now - self.last_tv_poll > 15 \
                    and now - self.last_tv_on > 30 and now - self.last_input > 30:
                self.last_tv_poll = now
                threading.Thread(target=self._poll_tv, daemon=True).start()

        if (self.state == "asleep" or self.dormant) and self.maybe_update:
            self.maybe_update()

    def _tv_shows_lantern(self):
        """The TV itself (not a soundbar) reports Lantern as the active input."""
        if not self._cec_on():
            return False
        src, la = self.cec.active_source()
        return la == 0 and src == self.cec.phys

    def _poll_tv(self):
        before = self.cec.tv_power
        power = self.cec.query_power()
        if power == "standby" and before != "standby":
            with self.lock:
                if self.state != "asleep" and self.mode == "launcher" and time.time() - self.last_tv_on > 30:
                    self.sleep("TV turned off", tv=False)
