"""
Console-style power behaviour: screensaver, sleep, wake, sleep timer.

States
  awake        the launcher is in use
  screensaver  idle for a while: ambient animation over the launcher
  asleep       TV told to go to standby (HDMI-CEC), UI dimmed, background work paused

Idle time only counts while the launcher is on screen (lantern-session writes
the current mode to ~/.local/state/lantern/mode), never during a stream.

Hard rules for the TV (HDMI-CEC "turn on" and "switch to Lantern"):

  Lantern only turns the TV on or switches its input in response to a real
  press: a controller button (the input bridge), a keyboard key, a controller
  that is turned on (it reconnects after being off; turning a controller on
  takes a button press), or an explicit user action in the UI. Never on
  service start, an update or rollback, a reboot, a kiosk restart, an HDMI
  hotplug, a controller link that drops and comes straight back, or a timer.
  tv_on() refuses any other trigger and logs it.

  Sleep survives restarts: the state is written to power.json and restored
  on start, however long ago it was.

  Safety net: if Lantern is awake in the launcher and nobody has confirmed it
  (a press after or causing the wake) for SAFETY_S, it goes back to sleep.

The TV input is only switched when Lantern was asleep, or on the Home / PS /
Xbox button while the TV isn't already showing Lantern, so a bumped
controller doesn't hijack the TV while someone watches something else.

Another input on screen (elsewhere()): awake or in the screensaver, no game
streaming, and the TV known (HDMI-CEC) to show another device. Then every
controller button is swallowed: no navigation, launches or sounds behind the
other device's picture, and it doesn't count as someone using Lantern. Only
Home / PS / Xbox does something: it switches the TV to Lantern, and that
press does nothing else. Keyboards: Home or the Windows key does the same;
other keys and the mouse are dropped by the UI (it gets "elsewhere" in the
power status). While asleep any button still wakes Lantern and the TV; during
a game any button still brings the TV back to the game; and when the input
isn't known (CEC off, nothing announced) everything works as usual.
"""

import json
import threading
import time
from pathlib import Path

# Triggers allowed to turn the TV on / switch its input.
TV_ON_TRIGGERS = {"press", "home", "reconnect", "user"}
SAFETY_S = 180          # awake this long with nobody confirming it: back to sleep
RECONNECT_S = 30        # a controller away this long was off: its reconnect took a press
STREAM_SWITCH_GAP = 5   # seconds between input-switch attempts during a game
START_GRACE_S = 45      # a controller reporting in this soon after start was already connected (boot)
IDLE_OFF_MIN_AWAY_S = 3  # back sooner after Lantern turned it off: it reconnected by itself
BOOT_GRACE_S = 120      # a controller reconnecting this soon after the Pi boots was already on
TV_POLL_S = 30          # ask the TV whether it's on this often, in every state (a query only)
IDLE_UPDATE_S = 2 * 3600   # sleep off: updates may go in after this long with nobody touching Lantern
RESUME_S = 15 * 60      # a restart for an update this recent comes back as it was (see prepare_restart)
HOME_GRACE_S = 10       # after Home switched the TV to Lantern, buttons work at once (the TV's answer may lag)
# Keys that bring Lantern back from another input on a keyboard: its Home key,
# or the Windows / Super key (a keyboard's counterpart of the PS / Xbox button).
KEYBOARD_HOME_KEYS = {"KEY_HOME", "KEY_LEFTMETA", "KEY_RIGHTMETA", "KEY_HOMEPAGE"}


class Power:
    def __init__(self, hub, cec, state_dir, settings, log=print):
        self.hub = hub
        self.cec = cec
        try:
            cec.on_tv_chose_us = self.tv_chose_lantern  # wakes the screen, sends nothing
            # Answers for the TV (Active Source without a press) only while someone is
            # using Lantern: awake, a person pressed something since it woke, CEC on,
            # and Lantern on screen. Idle or asleep: never the active source.
            cec.may_claim = lambda: (self.state == "awake" and self.confirmed and self._cec_on()
                                     and self.mode in ("launcher", "stream"))
            cec.power_state = lambda: "standby" if self.state == "asleep" else "on"
            cec.enabled = self._cec_on
            cec.on_other_claim = self._other_device_claimed
            cec.on_tv_gone = self._tv_gone
            cec.on_input = self._input_changed
        except AttributeError:
            pass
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
        self.last_stream_switch = 0
        self.claimed = False              # Lantern made itself the TV's active input (CEC)
        self.hdmi_blip = 0                # last time the HDMI connection dropped
        # Lantern "owns" the TV after turning it on or switching it to Lantern,
        # until anything happens on the TV itself (an HDMI blip, its remote).
        # Idle sleep only turns the TV off while Lantern owns it.
        self.tv_owned = False
        self.dormant = False              # idle past the sleep time, but left the TV alone
        self._hdmi_was = True
        # Safety net: when Lantern last became awake, and whether a person has
        # confirmed it since (a press that caused the wake, or any input after).
        self.woke_at = time.time()
        self.confirmed = False
        self.woke_from_sleep = False      # the unconfirmed wake came out of sleep (not a restart)
        self.ui_wake = True               # the UI's own input may wake Lantern (only without the bridge)
        self.home_switch_at = 0           # when Home last switched the TV to Lantern
        self._elsewhere_was = False
        self.started = time.monotonic()   # monotonic: the Pi's clock jumps when it syncs at boot
        self._usb_keys = None             # USB controllers seen; None until the first scan
        self._usb_gone = {}               # USB controller -> when it disappeared (monotonic)
        self.lock = threading.RLock()
        # Hooks set by the API
        self.end_stream = None            # () -> None: stop Moonlight
        self.wake_host = None             # () -> None: Wake-on-LAN the selected host if it's offline
        self.maybe_update = None          # (why) -> None: install a pending update ("asleep" or "idle")
        self.on_mode = None               # (mode) -> None: the screen changed (launcher / stream / ...)
        self.hdmi_connected = lambda: self._hdmi_connected()  # looked up at call time (tests replace it)
        self._restore()

    # ------------------------------------------------------------ persistence
    def _restore(self):
        """Stay asleep across any restart: an update, a crash, a reboot.
        Restarted for an idle update (sleep off): back to the screensaver, as it was."""
        try:
            data = json.loads(self.persist_file.read_text())
            if data.get("state") == "asleep":
                self.state = "asleep"
                self.log("power: was asleep before this start; staying asleep")
            elif data.get("resume") and 0 <= time.time() - data.get("t", 0) < RESUME_S:
                self.state = "screensaver"
                self.confirmed = bool(data.get("confirmed"))
                self.last_input = time.time() - max(0, float(data.get("idle", 0)))
                self.log("power: restarted for an update while idle; back to the screensaver (no CEC)")
        except (OSError, ValueError, TypeError):
            pass

    def _persist(self, extra=None):
        try:
            tmp = self.persist_file.with_suffix(".tmp")
            # Once a restart for an update is coming, every write keeps saying so.
            extra = {**getattr(self, "_resume", {}), **(extra or {})}
            tmp.write_text(json.dumps({"state": self.state, "t": time.time(), **extra}))
            tmp.replace(self.persist_file)
        except OSError:
            pass

    def prepare_restart(self):
        """An update is about to restart Lantern while it's idle and awake (sleep off).
        Remember to come back in the screensaver, with the idle clock and whether a
        person had confirmed this wake, so nothing after the restart looks like a
        fresh, unconfirmed wake (no safety-net sleep, no CEC)."""
        with self.lock:
            self._resume = {"resume": True, "confirmed": self.confirmed,
                            "idle": time.time() - self.last_input}
            self._persist()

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
                "elsewhere": self.elsewhere(),
                "screensaver_min": self._minutes("screensaver"), "sleep_min": self._minutes("sleep_after"),
                "timer_left": left, "timer_minutes": self.timer_minutes}

    def _set_state(self, state, reason=""):
        if state == self.state:
            return
        self.log(f"power: {self.state} -> {state}" + (f" ({reason})" if reason else ""))
        if state == "awake" and self.state == "asleep":
            self.woke_at = time.time()
        self.state = state
        self._persist()
        self.hub.publish("power", self.status())

    # ------------------------------------------------------------ the TV
    def tv_on(self, why, trigger):
        """Turn the TV on and switch it to Lantern. Only for TV_ON_TRIGGERS."""
        if trigger not in TV_ON_TRIGGERS:
            self.log(f"cec: refused to turn the TV on ({why}; trigger '{trigger}' isn't a press or a user action)")
            return False
        if not self._cec_on():
            return False
        self.last_tv_on = time.time()
        self.claimed = True  # we just made ourselves the TV's active input
        self.tv_owned = True
        audio = bool(self.settings().get("standby_all", True))
        threading.Thread(target=self.cec.tv_on, kwargs={"audio": audio, "reason": why, "trigger": trigger},
                         daemon=True).start()
        return True

    def _input_known(self):
        """What the TV announced: True / False, or None if nothing yet."""
        if not self._cec_on() or not hasattr(self.cec, "input_is_us"):
            return None
        return self.cec.input_is_us()

    def tv_shows_lantern(self):
        """Is the TV showing Lantern? What the TV announced on the bus wins
        (it broadcasts every input change; see CEC.heard). Until something
        was heard: no HDMI connection = no; otherwise yes unless the TV is
        known to be in standby. Never asks the bus (audio systems answer
        "who's on screen?" for themselves)."""
        known = self.cec.input_is_us() if self._cec_on() and hasattr(self.cec, "input_is_us") else None
        if known is not None:
            return known
        if not self.hdmi_connected():
            return False
        return self.cec.tv_power != "standby"

    # ------------------------------------------------------------ actions
    def wake(self, reason="", switch_input=None, trigger="press", confirmed=True):
        with self.lock:
            was = self.state
            self.last_input = time.time()
            if switch_input is None:
                switch_input = was == "asleep"
            if switch_input:
                self.tv_on(reason, trigger)
            if was == "asleep" and self.wake_host and trigger != "tv":
                threading.Thread(target=self.wake_host, daemon=True).start()
            if was != "awake":
                self.confirmed = confirmed
                # Woken by something Lantern didn't ask for (not the TV choosing its
                # input: then nobody asked Lantern to turn anything off either).
                self.woke_from_sleep = was == "asleep" and not confirmed and trigger != "tv"
            elif confirmed:
                self.confirmed = True
            self._set_state("awake", reason)
            return was

    def tv_chose_lantern(self):
        """The TV announced it switched to Lantern's input: someone used the
        TV's own remote or menu. Show Lantern; send nothing (the TV is already
        on and showing it)."""
        with self.lock:
            if self.state == "awake":
                return
            # Not a person using Lantern (the TV may just be waking up on its last
            # input): Lantern shows its screen but doesn't answer for the TV until
            # someone presses something, and wakes no PC.
            self.wake("the TV switched to Lantern's input", switch_input=False, trigger="tv", confirmed=False)

    def _other_device_claimed(self):
        """Another device (or the TV's own apps) took the screen: it isn't Lantern's
        to turn off any more."""
        if self.tv_owned:
            self.log("power: another device took the screen; Lantern won't turn the TV off for idling")
        self.tv_owned = False
        self.home_switch_at = 0  # it took the screen after Lantern's switch: ignore buttons again
        self._input_changed()

    def elsewhere(self):
        """The TV is known to show another device, and Lantern is awake or in the
        screensaver with no game streaming. Unknown is never "elsewhere"."""
        if self.state == "asleep" or self.mode != "launcher" or not self._cec_on():
            return False
        if time.time() - self.home_switch_at < HOME_GRACE_S:
            return False
        if getattr(self.cec, "tv_power", None) == "standby":
            return False
        return self._input_known() is False

    def _input_changed(self):
        """The TV's input changed (or Lantern lost track of it): tell the UI at once."""
        now = self.elsewhere()
        if now != self._elsewhere_was:
            self._elsewhere_was = now
            self.log("power: the TV shows another input; controller buttons are ignored except Home / PS / Xbox"
                     if now else "power: buttons drive Lantern again")
            self.hub.publish("power", self.status())

    def _home_switch(self, why):
        """Home / PS / Xbox (or a keyboard's Home key) while the TV shows another input."""
        self.home_switch_at = time.time()
        self.last_input = time.time()
        self.confirmed = True
        if self.state != "awake":
            self.wake(why, switch_input=True, trigger="home")
        else:
            self.tv_on(why, "home")
        self._input_changed()

    def _tv_gone(self):
        """The TV went to standby, or Lantern lost track of it: whatever Lantern
        turned on earlier isn't its to turn off later."""
        self.tv_owned = False

    def sleep(self, reason="", tv=True):
        with self.lock:
            if self.mode == "stream" and reason != "timer":
                return False
            if tv and self._cec_on():
                threading.Thread(target=self._tv_off_if_ours, args=(reason,), daemon=True).start()
            self.tv_owned = False  # asleep: next time the TV is on, it's someone else's doing until a press
            self._set_state("asleep", reason)
            return True

    def _tv_off_if_ours(self, reason):
        """Standby the TV, unless someone may be watching something else:
        Lantern dozing off mustn't turn off another device's show.
        Choosing Sleep in the menu always turns the TV off."""
        elsewhere = getattr(self.cec, "maybe_elsewhere", lambda: False)()
        if reason != "menu" and (self._input_known() is False or elsewhere):
            self.log(f"power: not turning the TV off ({reason}): it shows another input or is off")
            return
        if reason not in ("menu", "timer"):
            # A playback device (another streaming box) saying it's on screen.
            # Soundbars (logical address 5) answer for themselves regardless,
            # and the TV answers 0.0.0.0, so neither tells us anything.
            src, la = self.cec.active_source()
            if src and la not in (0, 5) and src != self.cec.phys:
                self.log(f"power: not turning the TV off, another device ({src}) is on screen")
                return
        everything = bool(self.settings().get("standby_all", True))
        self.cec.tv_off(everything=everything, reason=reason)

    def set_timer(self, minutes):
        with self.lock:
            minutes = int(minutes or 0)
            self.timer_minutes = minutes or None
            self.timer_deadline = time.time() + minutes * 60 if minutes else None
            self.hub.publish("power", self.status())

    def activity(self, kind="ui"):
        """Input the UI reported (keys it received, or controllers it sees
        through the browser's gamepad reader). Never a wake trigger: only
        presses the input bridge reads from the devices themselves count, so
        a browser-side ghost press (or a TV remote key, which also reaches the
        browser as a key) can never wake Lantern or turn the TV on."""
        with self.lock:
            if self.state == "asleep":
                self.log(f"power: asleep; ignored {kind} input reported by the browser (not a wake trigger)")
                return
            self.last_input = time.time()
            self.confirmed = True
            if self.state != "awake":
                self.wake(f"{kind} input", switch_input=False)

    # ------------------------------------------------------------ input bridge hooks
    def gate(self, button, down, source="pad"):
        """Called for every button transition in the launcher. False = swallow it.
        source: "pad" (a controller) or "remote" (the TV remote over HDMI-CEC)."""
        with self.lock:
            if down and source == "remote" and self.state != "awake":
                # The TV or soundbar remote never turns the TV on or switches it:
                # that's the TV's business. While asleep its keys wake only the
                # screen, and only when the TV says it's on and showing Lantern.
                if self.state == "asleep":
                    if self._input_known() is True:
                        self.wake(f"TV remote: {button} (the TV is on and showing Lantern)",
                                  switch_input=False, trigger="remote")
                    else:
                        self.log(f"power: asleep; ignored TV remote key {button} (not a wake trigger)")
                    self.swallowed.add(button)
                    return False
            if source == "pad" and self.elsewhere():
                # Another device is on screen: nothing happens behind its picture.
                if down:
                    self.swallowed.add(button)
                    if button == "home":
                        self._home_switch("Home button (TV on another input)")
                    return False
                self.swallowed.discard(button)
                return False
            if down:
                self.last_input = time.time()
                self.confirmed = True
                if self.state != "awake":
                    # Asleep: any button brings Lantern to the TV. Screensaver: Home
                    # does, unless the TV is known to show Lantern already.
                    switch = self.state == "asleep" or (button == "home" and self._input_known() is not True)
                    self.wake(f"controller: {button}", switch_input=switch, trigger="press")
                    self.swallowed.add(button)
                    return False
                if button == "home" and self.mode == "launcher":
                    # The Home / PS / Xbox button brings Lantern to the screen
                    # unless the TV is known to show it already. When it isn't
                    # known (nothing announced since Lantern started), switch:
                    # if the TV already shows Lantern, that changes nothing.
                    known = self._input_known()
                    if known is True:
                        self.log("power: Home button; the TV already shows Lantern, nothing sent")
                    else:
                        self.tv_on("Home button" + (" (TV input not known yet)" if known is None else
                                                    " (TV on another input)"), "home")
                return True
            if button in self.swallowed:
                self.swallowed.discard(button)
                return False
            return True

    def stream_press(self, button):
        """A controller button during a game (the bridge watches without
        grabbing; Moonlight gets the press as usual). If the TV was switched to
        another input (it drops the Pi's HDMI connection then), bring it back.
        While the TV shows the game, this sends nothing."""
        with self.lock:
            self.last_input = time.time()
            self.confirmed = True
            if self.mode != "stream" or self.tv_shows_lantern():
                return False
            if time.time() - self.last_stream_switch < STREAM_SWITCH_GAP:
                return False
            self.last_stream_switch = time.time()
        return self.tv_on(f"controller: {button} during a game, TV on another input", "press")

    def on_activity(self, kind, button=None):
        with self.lock:
            if kind == "volume":
                # Volume keys are for whatever is on screen: they keep the screensaver
                # away while Lantern is on, but never wake it, take the TV or count
                # as someone using Lantern.
                if self.state == "awake":
                    self.last_input = time.time()
                return
            if kind in ("pad", "keyboard") and self.elsewhere():
                # Another device is on screen: a press there isn't someone using
                # Lantern. A keyboard's Home / Windows key brings Lantern back
                # (controllers' Home goes through gate()).
                if kind == "keyboard" and button in KEYBOARD_HOME_KEYS:
                    self._home_switch(f"keyboard {button} (TV on another input)")
                return
            self.last_input = time.time()
            if kind == "remote":
                self.tv_owned = False  # someone is using the TV's own remote
            if self.state == "awake":
                self.confirmed = True
                return
            # Controller presses are handled (and swallowed) in gate(); keyboard
            # keys reach the UI directly, so wake here. The TV or soundbar remote
            # wakes Lantern from sleep only when the TV says it's on and showing
            # Lantern, and never sends anything; in the screensaver it dismisses it.
            if kind == "keyboard":
                self.wake(f"keyboard input" + (f": {button}" if button else ""),
                          switch_input=self.state == "asleep", trigger="press")
            elif kind == "remote":
                if self.state == "asleep" and self._input_known() is True:
                    self.wake("TV remote input" + (f": {button}" if button else "") +
                              " (the TV is on and showing Lantern)", switch_input=False, trigger="remote")
                elif self.state == "asleep":
                    self.log(f"power: asleep; ignored TV remote key{' ' + str(button) if button else ''} "
                             "(not a wake trigger)")
                else:
                    self.wake("TV remote input" + (f": {button}" if button else ""), switch_input=False)
            else:
                self.confirmed = True

    def usb_pads(self, keys, now=None):
        """The USB controllers plugged in now (a set of (name, id)). Plugging one in
        is deliberate; the ones already there at the first scan aren't."""
        with self.lock:
            if self._usb_keys is None:
                if keys:
                    self.log(f"power: USB controller(s) already connected at start "
                             f"({', '.join(sorted(str(n or '?') for n, _ in keys))}); not a press")
                self._usb_keys = set(keys)
                return
            now = time.monotonic() if now is None else now
            for k in self._usb_keys - set(keys):
                self._usb_gone[k] = now
            new = set(keys) - self._usb_keys
            self._usb_keys = set(keys)
        for key in sorted(new, key=str):
            gone = self._usb_gone.pop(key, None)
            # Back within RECONNECT_S: a USB hiccup or a wireless dongle's pad
            # dropping out, not someone plugging it in.
            self.controller_connected(key[0] or "", away_s=None if gone is None else now - gone)

    def controller_connected(self, name="", away_s=None, idle_off=False):
        """A controller connected. While asleep it only wakes Lantern (and the
        TV) if turning it on took a press: it was away RECONNECT_S or more, or
        Lantern itself turned it off for being idle. A link that drops and
        comes straight back is not a press."""
        with self.lock:
            # time.monotonic() counts from boot on Linux: a controller that was on through a
            # reboot reconnects by itself, with no disconnect on record.
            if away_s is None and not idle_off and (time.monotonic() - self.started < START_GRACE_S
                                                    or time.monotonic() < BOOT_GRACE_S):
                # Reported as Lantern starts (a restart, an update): it was already on.
                self.log(f"power: {name or 'a controller'} was already connected when Lantern started; not a press")
                return
            deliberate = (idle_off and (away_s is None or away_s >= IDLE_OFF_MIN_AWAY_S)) \
                or (not idle_off and (away_s is None or away_s >= RECONNECT_S))
            if self.state == "asleep":
                if deliberate:
                    why = f"{name or 'controller'} turned on" + (" after its idle turn-off" if idle_off else "")
                    self.wake(why, switch_input=True, trigger="reconnect")
                else:
                    self.log(f"power: {name or 'a controller'} reconnected after {away_s:.0f} s (a dropped link, "
                             "not a press); staying asleep")
                return
            if deliberate:
                self.last_input = time.time()
                self.confirmed = True
                if self.state == "screensaver":
                    self.wake("controller connected", switch_input=False)
                if idle_off and self.mode == "launcher" and not self.tv_shows_lantern():
                    # Turned back on after Lantern switched it off: someone wants Lantern.
                    self.tv_on(f"{name or 'controller'} turned on after its idle turn-off", "reconnect")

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
        hdmi = self.hdmi_connected()
        if not hdmi and self._hdmi_was:
            self.hdmi_blip = now
            self.tv_owned = False  # input switched or TV turned off: not ours to turn off any more
            self.log(f"power: HDMI connection dropped ({self.state}, {mode}); no CEC sent")
            if hasattr(self.cec, "forget"):
                self.cec.forget("HDMI disconnected")
        elif hdmi and not self._hdmi_was:
            self.log(f"power: HDMI connection back ({self.state}, {mode}); no CEC sent")
        self._hdmi_was = hdmi
        with self.lock:
            if mode != self.mode:
                if self.mode == "stream" and mode == "launcher":
                    self.last_input = now  # back from a game: start the idle clock fresh
                    self.confirmed = True
                if mode == "stream" and self._input_known() is None and hasattr(self.cec, "assume_us"):
                    # A game was just started from the screen: the TV shows the Pi.
                    self.cec.assume_us("a game started from Lantern")
                self.mode = mode
                if self.on_mode:
                    self.on_mode(mode)
                self.hub.publish("power", self.status())

            self._input_changed()

            # Sleep timer (runs during streams too)
            if self.timer_deadline and now >= self.timer_deadline:
                self.timer_deadline = self.timer_minutes = None
                self.log("power: sleep timer fired")
                if self.mode == "stream" and self.end_stream:
                    self.end_stream()
                self.sleep("timer")
                return

            if self.mode != "launcher":
                # Keep knowing whether the TV is on during games too (see CEC.tv_power).
                if self._cec_on() and now - self.last_tv_poll > TV_POLL_S:
                    self.last_tv_poll = now
                    threading.Thread(target=self._poll_tv, daemon=True).start()
                return

            # Safety net: awake, but nobody has confirmed it.
            if self.state != "asleep" and not self.confirmed and now - self.woke_at >= SAFETY_S:
                # The TV goes off too only if it's Lantern's to turn off: Lantern
                # turned it on, it reports Lantern as its input, or Lantern woke
                # out of sleep without anyone (a remote key it didn't ask for).
                # After a restart someone may be watching something else.
                ours = self.tv_owned or self.woke_from_sleep or self._tv_shows_lantern()
                self.log(f"power: awake {SAFETY_S // 60} min with nobody using Lantern; back to sleep "
                         f"(safety net{', TV too' if ours else ', TV left alone'})")
                self.sleep("safety net", tv=ours)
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
            # Asleep: still ask now and then, so Lantern knows when the TV went off silently.
            gap = 15 if self.state != "asleep" else TV_POLL_S
            if self._cec_on() and now - self.last_tv_poll > gap \
                    and now - self.last_tv_on > 30 and now - self.last_input > 30:
                self.last_tv_poll = now
                threading.Thread(target=self._poll_tv, daemon=True).start()

        if not self.maybe_update:
            return
        if self.state == "asleep" or self.dormant:
            self.maybe_update("asleep" if self.state == "asleep" else "dormant")
        elif self.idle_update_ok(now):
            self.maybe_update("idle")

    def idle_update_ok(self, now=None):
        """Sleep off: nobody has touched Lantern for IDLE_UPDATE_S, and it shows the
        launcher or the screensaver (never a game, classic Moonlight or another screen)."""
        now = time.time() if now is None else now
        return (not self._minutes("sleep_after") and self.state in ("awake", "screensaver")
                and self.mode == "launcher" and now - self.last_input >= IDLE_UPDATE_S)

    def _tv_shows_lantern(self):
        """The TV itself (not a soundbar) reports Lantern as the active input."""
        if not self._cec_on():
            return False
        if getattr(self.cec, "confirmed_us", False) and not getattr(self.cec, "maybe_elsewhere", lambda: False)():
            return True  # the TV itself chose Lantern, and nobody has claimed the screen since
        src, la = self.cec.active_source()
        return la == 0 and src == self.cec.phys

    def _poll_tv(self):
        before = self.cec.tv_power
        power = self.cec.query_power()
        if power == "standby" and before != "standby":
            with self.lock:
                if self.state != "asleep" and self.mode == "launcher" and time.time() - self.last_tv_on > 30:
                    self.sleep("TV turned off", tv=False)
