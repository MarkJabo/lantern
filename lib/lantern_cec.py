"""
HDMI-CEC: turn the TV on and switch it to Lantern, or put it in standby.

Uses cec-ctl (v4l-utils). The Pi 5 has one CEC adapter per HDMI port
(/dev/cec0 = HDMI 0 next to USB-C power, /dev/cec1 = HDMI 1). We use whichever
one has a TV attached, i.e. a real physical address instead of f.f.f.f.

Everything degrades quietly: no cec-ctl, no TV, a TV that ignores CEC, all
just mean tv_on()/tv_off() do nothing and status() says why.
"""

import glob
import re
import shutil
import subprocess
import threading
import time


class CEC:
    def __init__(self, log=print, mock=False):
        self.log = log
        self.mock = mock
        self.dev = None          # adapter index, e.g. 1 for /dev/cec1
        self.phys = None         # our physical address, e.g. "1.0.0.0"
        self.tv_vendor = None
        self.tv_power = None     # "on" | "standby" | None (unknown / no answer)
        self.last_error = None
        self.registered = False
        self.lock = threading.Lock()

    # ------------------------------------------------------------ helpers
    def _run(self, *args, timeout=6):
        try:
            p = subprocess.run(["cec-ctl", *args], capture_output=True, text=True, timeout=timeout)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            return 124, "timed out"
        except FileNotFoundError:
            return 127, "cec-ctl not installed"

    def available(self):
        return self.mock or (bool(shutil.which("cec-ctl")) and bool(glob.glob("/dev/cec*")))

    def detect(self):
        """Find the adapter with a TV on it. Returns True if found."""
        if self.mock:
            self.dev, self.phys = 0, "1.0.0.0"
            return True
        if not self.available():
            self.last_error = "HDMI-CEC isn't available (cec-ctl or /dev/cec* missing)"
            return False
        for path in sorted(glob.glob("/dev/cec[0-9]*")):
            idx = int(re.sub(r"\D", "", path))
            code, out = self._run("-d", str(idx))
            m = re.search(r"Physical Address\s*:\s*([0-9a-f.]+)", out)
            if m and m.group(1) != "f.f.f.f":
                if self.dev != idx:
                    self.registered = False
                self.dev, self.phys = idx, m.group(1)
                return True
        self.dev = self.phys = None
        self.last_error = "No TV found on either HDMI port"
        return False

    def _d(self):
        return ["-d", str(self.dev)]

    # ------------------------------------------------------------ public
    def register(self, reason="start"):
        """Announce ourselves as a playback device (like a streaming box).
        This claims a logical address; it doesn't turn anything on."""
        with self.lock:
            if self.mock:
                self.detect()
                self.registered = True
                return True
            if self.dev is None and not self.detect():
                return False
            self.log(f"cec: register as a playback device (reason: {reason}; no power or input command)")
            code, out = self._run(*self._d(), "--playback", "--osd-name", "Lantern")
            self.registered = code == 0 and "Logical Address" in out
            if not self.registered:
                self.last_error = "Couldn't register on HDMI-CEC: " + (out.strip().splitlines() or ["?"])[-1]
            return self.registered

    def _ensure(self):
        if self.dev is None and not self.detect():
            return False
        if not self.registered:
            return self.register()
        return True

    def tv_on(self, audio=True, reason="", trigger=""):
        """Wake the TV and make Lantern its active input. With audio, also ask
        the audio system (a soundbar or receiver on HDMI ARC) to turn on and
        play the TV's sound, so it comes back after a broadcast standby.
        Every call is logged with its reason and trigger."""
        self.log(f"cec: send image-view-on + active-source{' + system-audio-mode-request' if audio else ''} "
                 f"(reason: {reason or '?'}; trigger: {trigger or '?'})")
        if self.mock:
            self.tv_power = "on"
            return True
        if not self._ensure():
            return False
        ok1, out1 = self._run(*self._d(), "--to", "0", "--image-view-on")
        ok2, out2 = self._run(*self._d(), "--to", "15", "--active-source", f"phys-addr={self.phys}")
        ok = ok1 == 0 and ok2 == 0 and "NACK" not in out1
        if ok:
            self.tv_power = "on"
            self.last_error = None
        else:
            self.last_error = "The TV didn't respond to HDMI-CEC"
            self.log(f"cec: tv_on: {out1.strip()[-200:]} {out2.strip()[-200:]}")
        if audio:
            # Logical address 5 is the audio system. No soundbar: a harmless NACK.
            code, out = self._run(*self._d(), "--to", "5", "--system-audio-mode-request",
                                  f"phys-addr={self.phys}")
            if code == 0 and "NACK" not in out:
                self.log("cec: asked the audio system to turn on")
        return ok

    def tv_off(self, everything=True, reason=""):
        """Standby. everything=True broadcasts it, so every HDMI device on the
        bus (a soundbar on ARC, say) turns off too, the way streaming boxes do;
        otherwise only the TV."""
        self.log(f"cec: send standby to {'every HDMI device' if everything else 'the TV'} (reason: {reason or '?'})")
        if self.mock:
            self.tv_power = "standby"
            return True
        if not self._ensure():
            return False
        code, out = self._run(*self._d(), "--to", "15" if everything else "0", "--standby")
        ok = code == 0 and "NACK" not in out
        if ok:
            self.tv_power = "standby"
            self.last_error = None
        else:
            self.last_error = "The TV didn't respond to HDMI-CEC"
            self.log(f"cec: tv_off: {out.strip()[-200:]}")
        return ok

    def active_source(self):
        """Ask the bus who's showing on the TV. Returns (phys_addr, logical_addr) or (None, None).

        Soundbars (logical address 5) often answer for themselves no matter
        what's on screen, so callers should only trust playback devices."""
        if self.mock:
            return self.phys, 8
        if not self._ensure():
            return None, None
        code, out = self._run(*self._d(), "--to", "15", "--request-active-source", timeout=5)
        m = re.search(r"Received from [^(]*\((\d+)\).*?ACTIVE_SOURCE.*?phys-addr:\s*([0-9a-f.]+)", out, re.S)
        return (m.group(2), int(m.group(1))) if m else (None, None)

    def device_power(self, la):
        """Power status of any device on the bus, e.g. 5 for the audio system."""
        if self.mock or not self._ensure():
            return None
        code, out = self._run(*self._d(), "--to", str(la), "--give-device-power-status", timeout=5)
        m = re.search(r"pwr-state:\s*(\w[\w-]*)", out)
        return m.group(1) if m else None

    def query_power(self):
        """Ask the TV whether it's on. Updates and returns self.tv_power."""
        if self.mock:
            return self.tv_power or "on"
        if not self._ensure():
            self.tv_power = None
            return None
        code, out = self._run(*self._d(), "--to", "0", "--give-device-power-status", timeout=5)
        m = re.search(r"pwr-state:\s*(\w[\w-]*)", out)
        if not m:
            self.tv_power = None
            return None
        state = m.group(1)
        self.tv_power = "on" if state in ("on", "to-on") else "standby" if state in ("standby", "to-standby") else None
        return self.tv_power

    def status(self):
        return {"available": self.available(), "adapter": None if self.dev is None else f"/dev/cec{self.dev}",
                "hdmi_port": self.dev, "phys": self.phys, "registered": self.registered,
                "tv_power": self.tv_power, "error": self.last_error, "checked": time.time()}
