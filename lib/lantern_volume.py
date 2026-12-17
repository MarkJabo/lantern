"""
Volume, the way a streaming box does it.

If the audio system on HDMI (a soundbar or receiver on the TV's ARC port)
takes HDMI-CEC volume commands, Lantern presses its volume keys over CEC
(User Control Pressed: Volume Up / Down / Mute, to logical address 5) and
reads back the level it reports (Give Audio Status). The Pi's own HDMI output
then stays at 100%, so the soundbar's volume is the only one that matters.
Otherwise Lantern sets the Pi's HDMI output volume in PipeWire (wpctl).

All changes go through one worker thread: key repeats and slider moves pile
up as a pending change, and the worker sends them as fast as the bus allows.
"""

import json
import os
import re
import subprocess
import threading
import time

CEC_AUDIO = "5"
PI_STEP = 5           # percent per step on the Pi's own output
PROBE_EVERY = 300     # seconds between checks of whether CEC volume works
RETRY_EVERY = 20      # while a known audio system isn't answering
REMEMBER_S = 30 * 86400  # an audio system that answered within this is still there


def parse_audio_status(text):
    """(level 0-100, muted) from cec-ctl's REPORT_AUDIO_STATUS output, the last one."""
    found = re.findall(r"aud-mute-status:\s*(on|off).*?aud-vol-status:\s*(\d+)", text, re.S)
    if not found:
        return None
    mute, vol = found[-1]
    return min(100, int(vol)), mute == "on"


def parse_wpctl(text):
    m = re.search(r"Volume:\s*([\d.]+)(.*)", text or "")
    if not m:
        return None
    return round(float(m.group(1)) * 100), "MUTED" in m.group(2)


class Volume:
    def __init__(self, cec, hub, settings, log=print, mock=False, memory=None):
        self.cec = cec
        # Where Lantern remembers that an audio system answered over CEC, so a
        # soundbar that's asleep or slow to answer after a restart doesn't
        # move volume to the Pi's own output.
        self.memory = memory
        self.hub = hub
        self.settings = settings
        self.log = log
        self.mock = mock
        self.backend = None      # "cec" | "pipewire" | None (nothing works)
        self.device = None       # the audio system's name on CEC, e.g. "Soundbar"
        self.level = None
        self.muted = None
        self.last_probe = 0
        self.pending = 0         # steps still to send
        self.target = None       # a level to reach (slider)
        self.mute_req = None     # "toggle" | True | False
        self.source = "ui"
        self.cv = threading.Condition()
        self.thread = threading.Thread(target=self._worker, daemon=True, name="volume")

    def start(self):
        self.thread.start()
        with self.cv:
            self.cv.notify()

    # ------------------------------------------------------------ public
    def status(self):
        return {"backend": self.backend, "device": self.device, "level": self.level, "muted": self.muted,
                "available": self.backend is not None, "step": 1 if self.backend == "cec" else PI_STEP}

    def step(self, n, source="ui", repeat=False):
        with self.cv:
            if repeat and abs(self.pending) >= 3:
                return  # a held key mustn't queue up more than the bus can send
            self.pending = max(-5, min(5, self.pending + n))
            self.target = None
            self.source = source
            self.cv.notify()
            predicted = None if self.level is None else \
                max(0, min(100, self.level + self.pending * (1 if self.backend == "cec" else PI_STEP)))
        # Show the change right away; the worker reports the real level after the round trip.
        if predicted is not None:
            try:
                self.hub.publish("volume", {**self.status(), "level": predicted, "muted": False, "source": source})
            except Exception:
                pass

    def set_level(self, level, source="ui"):
        with self.cv:
            self.target = max(0, min(100, int(level)))
            self.pending = 0
            self.source = source
            self.cv.notify()

    def mute(self, how="toggle", source="ui"):
        with self.cv:
            self.mute_req = how
            self.source = source
            self.cv.notify()

    def refresh(self):
        with self.cv:
            self.last_probe = 0
            self.cv.notify()

    # ------------------------------------------------------------ PipeWire
    @staticmethod
    def _env():
        env = dict(os.environ)
        # lantern-api is a system service: point wpctl at the user's PipeWire.
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        return env

    def _wpctl(self, *args):
        try:
            p = subprocess.run(["wpctl", *args], capture_output=True, text=True, timeout=5, env=self._env())
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, str(e)

    def pi_get(self):
        if self.mock:
            return (100, False)
        return parse_wpctl(self._wpctl("get-volume", "@DEFAULT_AUDIO_SINK@")[1])

    def pi_set(self, level):
        if not self.mock:
            self._wpctl("set-volume", "@DEFAULT_AUDIO_SINK@", f"{max(0, min(100, level)) / 100:.2f}")

    def pi_mute(self, how):
        if not self.mock:
            self._wpctl("set-mute", "@DEFAULT_AUDIO_SINK@", "toggle" if how == "toggle" else ("1" if how else "0"))

    # ------------------------------------------------------------ CEC
    def _cec(self, *msgs):
        """Send messages to the audio system, then ask for its audio status.
        Returns (level, muted) or None if it didn't answer."""
        if self.mock:
            lvl, mute = self.level if self.level is not None else 20, bool(self.muted)
            for i, m in enumerate(msgs):
                if m == "--user-control-pressed":
                    cmd = msgs[i + 1]
                    lvl += 1 if cmd.endswith("volume-up") else -1 if cmd.endswith("volume-down") else 0
                    mute = not mute if cmd.endswith("=mute") else mute
            time.sleep(0.08)
            return max(0, min(100, lvl)), mute
        if not self.settings().get("cec", True) or not self.cec._ensure():
            return None
        code, out = self.cec._run(*self.cec._d(), "--to", CEC_AUDIO, *msgs, "--give-audio-status", timeout=6)
        return parse_audio_status(out)

    def _press(self, key):
        return self._cec("--user-control-pressed", f"ui-cmd={key}", "--user-control-released")

    def _probe(self):
        self.last_probe = time.time()
        before = self.backend
        try:
            self._first_use()
        except Exception as e:
            self.log(f"volume: {e!r}")
        st = self._cec()
        if st:
            self.backend = "cec"
            self.level, self.muted = st
            if self.device is None and not self.mock:
                code, out = self.cec._run(*self.cec._d(), "--to", CEC_AUDIO, "--give-osd-name", timeout=5)
                m = re.search(r"name:\s*(.+)", out)
                self.device = m.group(1).strip() if m else "Audio system"
            elif self.mock:
                self.device = "Soundbar"
            # The soundbar's volume is the one that counts: keep the Pi at 100%.
            pi = self.pi_get()
            if pi and (pi[0] != 100 or pi[1]):
                self.pi_set(100)
                self.pi_mute(False)
                self.log(f"volume: Pi output set to 100% (was {pi[0]}%{' muted' if pi[1] else ''}); "
                         "the soundbar's volume is controlled over HDMI-CEC")
            self._remember()
        elif self.settings().get("cec", True) and self._remembered():
            # The audio system answered before: it's asleep or busy, not gone.
            # Keep pressing its keys (the Pi's output stays at 100%), ask again soon.
            if self.backend != "cec":
                self.device = self._remembered()[0]
                self.level, self.muted = None, None
                self.log(f"volume: {self.device} isn't answering over HDMI-CEC yet; "
                         "keeping its volume there (the Pi's output stays at 100%)")
            self.backend = "cec"
            self.last_probe = time.time() - PROBE_EVERY + RETRY_EVERY
        else:
            pi = self.pi_get()
            self.backend = "pipewire" if pi else None
            self.device = None
            if pi:
                self.level, self.muted = pi
        if self.backend != before:
            self.log(f"volume: using {self.backend or 'nothing'}"
                     f"{f' ({self.device})' if self.backend == 'cec' else ''}")

    def _mem(self):
        if not self.memory:
            return {}
        try:
            with open(self.memory) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _mem_update(self, **kv):
        if not self.memory:
            return
        d = self._mem()
        d.update(kv)
        try:
            tmp = f"{self.memory}.tmp"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, self.memory)
        except OSError:
            pass

    def _remembered(self):
        """(name, when) of the audio system that last answered over CEC, or None."""
        d = self._mem()
        try:
            if time.time() - float(d["at"]) < REMEMBER_S:
                return d.get("device") or "Audio system", float(d["at"])
        except (KeyError, TypeError, ValueError):
            pass
        return None

    def _remember(self):
        self._mem_update(device=self.device, at=time.time())

    def pi_output(self):
        """The Pi's current audio output (PipeWire node name), or None."""
        if self.mock:
            return "mock-hdmi"
        m = re.search(r'node\.name = "([^"]+)"', self._wpctl("inspect", "@DEFAULT_AUDIO_SINK@")[1])
        return m.group(1) if m else None

    def _first_use(self):
        """A Pi audio output Lantern hasn't seen before starts at 100%, unmuted
        (PipeWire starts new outputs lower, often at 40-50%). After that its
        level is the user's."""
        if not self.memory:
            return  # nowhere to remember it: every check would look like the first
        name = self.pi_output()
        if not name:
            return
        seen = self._mem().get("pi_outputs", [])
        if name in seen:
            return
        before = self.pi_get()
        self.pi_set(100)
        self.pi_mute(False)
        self._mem_update(pi_outputs=(seen + [name])[-10:])
        self.log(f"volume: new Pi audio output {name}: set to 100%"
                 + (f" (was {before[0]}%{' muted' if before[1] else ''})" if before else ""))

    # ------------------------------------------------------------ worker
    def _publish(self, source):
        try:
            self.hub.publish("volume", {**self.status(), "source": source})
        except Exception:
            pass

    def _worker(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.pending or self.target is not None or self.mute_req is not None
                                 or time.time() - self.last_probe > PROBE_EVERY, timeout=PROBE_EVERY)
            try:
                if not self.backend or time.time() - self.last_probe > PROBE_EVERY:
                    self._probe()
                    self._publish("probe")
                self._apply()
            except Exception as e:  # never let a CEC hiccup stop volume for good
                self.log(f"volume: {e!r}")
                time.sleep(1)

    def _take(self):
        with self.cv:
            op = None
            if self.mute_req is not None:
                op, self.mute_req = ("mute", self.mute_req), None
            elif self.target is not None:
                op = ("target", self.target)
            elif self.pending:
                n = 1 if self.pending > 0 else -1
                self.pending -= n
                op = ("step", n)
            return op, self.source

    def _apply(self):
        stuck = 0
        while True:
            op, source = self._take()
            if not op:
                return
            kind, v = op
            if self.backend == "cec":
                if kind == "mute":
                    want_toggle = v == "toggle" or bool(v) != bool(self.muted)
                    st = self._press("mute") if want_toggle else self._cec()
                else:
                    if kind == "target":
                        if self.level is None or self.level == v:
                            with self.cv:
                                if self.target == v:
                                    self.target = None
                            self._publish(source)
                            continue
                        n = 1 if v > self.level else -1
                    else:
                        n = v
                    before = self.level
                    st = self._press("volume-up" if n > 0 else "volume-down")
                    if st and st[0] == before and kind == "target":
                        stuck += 1
                        if stuck >= 3:  # it isn't moving: stop chasing the target
                            with self.cv:
                                self.target = None
                    else:
                        stuck = 0
                if st:
                    self.level, self.muted = st
                elif kind == "step" and self.level is not None:
                    self.level = max(0, min(100, self.level + v))
            elif self.backend == "pipewire":
                if kind == "mute":
                    self.pi_mute(v)
                else:
                    lvl = v if kind == "target" else (self.level or 0) + v * PI_STEP
                    self.pi_set(lvl)
                    if kind == "target":
                        with self.cv:
                            if self.target == v:
                                self.target = None
                st = self.pi_get()
                if st:
                    self.level, self.muted = st
            else:
                with self.cv:
                    self.pending, self.target = 0, None
                return
            self._publish(source)
