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
import struct
import os
import shutil
import subprocess
import threading
import time

try:
    import fcntl
except ImportError:  # not Linux (mock mode on a dev PC)
    fcntl = None


# Logical addresses as the HDMI-CEC standard assigns them.
# struct cec_log_addrs (linux/cec.h) and its ioctls ('a' 3 get, 'a' 4 set).
LOG_ADDRS = struct.Struct("<4sHBBII15s4s4s4s48sx")
CEC_ADAP_G_LOG_ADDRS = (2 << 30) | (LOG_ADDRS.size << 16) | (ord("a") << 8) | 3
CEC_ADAP_S_LOG_ADDRS = (3 << 30) | (LOG_ADDRS.size << 16) | (ord("a") << 8) | 4
# Playback devices claim address 4 first, then 8, then 11. Most streaming boxes
# hold 4, and one that's asleep may not answer for it: Lantern claiming it then
# would share it with that box once it wakes (the TV gets confused, and Lantern's
# kernel drops the box's messages as its own). So Lantern asks for 8 first.
PREFERRED_LA = 8

CEC_ROLES = {0: "the TV", 1: "recorder 1", 2: "recorder 2", 3: "tuner 1", 4: "playback device 1",
             5: "the audio system", 6: "tuner 2", 7: "tuner 3", 8: "playback device 2", 9: "recorder 3",
             10: "tuner 4", 11: "playback device 3", 14: "a specific-use device", 15: "unregistered"}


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
        # Which input the TV shows, from what the TV and devices announce on
        # the bus (see heard()). None = not known yet.
        self.active_phys = None
        self.active_from = ""            # who announced it
        self.tv_said_at = 0.0            # monotonic time of the TV's last routing message
        self.tv_said = None
        self.asked_at = -1e9             # monotonic time Lantern last asked "who's on screen?"
        self.log_addr = 8           # the kernel's choice; read back when registering
        self.listening = False
        self.on_tv_chose_us = None  # () -> None: the TV switched to Lantern's input
        # () -> bool: may Lantern say it's the active source right now? Only while
        # awake: idle or asleep, another device turning on must always win.
        self.may_claim = lambda: True
        self._claim_gen = 0         # bumped by every other device's claim: cancels a pending one
        self.tv_woke_at = -1e9      # when the TV last came out of standby (heard on the bus)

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

    def _prefer_address(self, la):
        """Register again with `la` as the address to try first (the kernel
        tries the last one it held first, then its usual list). Returns the
        address held."""
        fd = os.open(f"/dev/cec{self.dev}", os.O_RDWR)
        try:
            buf = bytearray(LOG_ADDRS.size)
            fcntl.ioctl(fd, CEC_ADAP_G_LOG_ADDRS, buf)
            f = list(LOG_ADDRS.unpack(bytes(buf)))
            if f[3] == 0 or f[0][0] == la:
                return f[0][0] if f[3] else None
            fcntl.ioctl(fd, CEC_ADAP_S_LOG_ADDRS, bytearray(LOG_ADDRS.size))  # unconfigure
            f[0], f[1] = bytes([la, 0xFF, 0xFF, 0xFF]), 0
            buf = bytearray(LOG_ADDRS.pack(*f))
            fcntl.ioctl(fd, CEC_ADAP_S_LOG_ADDRS, buf)  # waits until it's claimed
            return LOG_ADDRS.unpack(bytes(buf))[0][0]
        finally:
            os.close(fd)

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
            if self.registered:
                try:
                    self.log_addr = self._prefer_address(PREFERRED_LA)
                    self.log(f"cec: Lantern is playback device at logical address {self.log_addr}")
                except OSError as e:
                    self.log(f"cec: couldn't ask for logical address {PREFERRED_LA}: {e}")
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
        if ok2 == 0:
            # Not "the TV said": another device claiming the screen right after
            # this is real (the TV follows the latest claim), never an echo.
            self._set_active(self.phys, "Lantern")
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
            self.active_phys = None
            self.last_error = None
        else:
            self.last_error = "The TV didn't respond to HDMI-CEC"
            self.log(f"cec: tv_off: {out.strip()[-200:]}")
        return ok

    # ------------------------------------------------------------ listening
    @staticmethod
    def _phys(hi, lo):
        return f"{hi >> 4}.{hi & 15}.{lo >> 4}.{lo & 15}"

    def input_is_us(self):
        """True / False if the TV is known to show Lantern or something else, None if unknown."""
        if self.mock:
            return None
        if self.tv_power == "standby":
            return False
        if self.active_phys is None or self.phys is None:
            return None
        return self.active_phys == self.phys

    def assume_us(self, why):
        """Nothing was announced yet, but Lantern is clearly on screen."""
        if self.active_phys is None and self.phys:
            self._set_active(self.phys, f"inference: {why}")

    def _set_active(self, phys, who):
        if phys != self.active_phys:
            ours = " (Lantern)" if phys == self.phys else ""
            self.log(f"cec: TV input is now {phys}{ours}, announced by {who}")
        self.active_phys, self.active_from = phys, who

    def heard(self, raw, now=None):
        """One message from the bus (raw bytes: header, opcode, operands).

        The TV switching inputs broadcasts SET_STREAM_PATH (or ROUTING_CHANGE)
        with the new input's address; a device taking the screen broadcasts
        ACTIVE_SOURCE. The soundbar (logical address 5) is ignored: it claims
        to be the active source whatever the TV shows. A device's claim within
        3 s of the TV naming a different input is an echo, not a switch."""
        now = time.monotonic() if now is None else now
        if len(raw) < 2:
            return
        init, dest, op, pl = raw[0] >> 4, raw[0] & 15, raw[1], raw[2:]
        who = CEC_ROLES.get(init, f"logical address {init}")
        if op == 0x36:  # STANDBY
            self.log(f"cec: heard Standby from {who} to {'everyone' if dest == 15 else CEC_ROLES.get(dest, dest)}")
            if dest == 15:  # everything on the bus goes to standby, the TV too
                self.tv_power = "standby"
                self.active_phys = None
            return
        if op in (0x86, 0x80, 0x81) and init == 0 and len(pl) >= 2:  # SET_STREAM_PATH, ROUTING_CHANGE/INFO
            phys = self._phys(pl[2], pl[3]) if op == 0x80 and len(pl) >= 4 else self._phys(pl[0], pl[1])
            if self.tv_power == "standby":
                self.tv_woke_at = now  # another device's One Touch Play wakes the TV on its last input first
            self.tv_said, self.tv_said_at = phys, now
            self.tv_power = "on"
            self._set_active(phys, who)
            if op in (0x86, 0x80, 0x81) and phys == self.phys and self.on_tv_chose_us:
                self.on_tv_chose_us()  # wakes Lantern's screen; sends nothing
            if op == 0x86 and phys == self.phys:
                # The TV chose Lantern's input. A playback device answers with
                # Active Source (TVs forward their remote's keys to the active
                # source only), but not at once: a TV turned on by another
                # device (an Apple TV's One Touch Play) often names its previous
                # input first, and that device must win. So 3 s later, if Lantern
                # is awake, nobody else has claimed the screen and the TV still
                # shows Lantern.
                self._announce_later("the TV chose Lantern's input")
            return
        if op == 0x85 and not self._from_us(init):  # REQUEST_ACTIVE_SOURCE from someone else
            if self.active_phys == self.phys and self.tv_power != "standby":
                if self.may_claim():
                    self._announce(f"{who} asked who is on screen, and it's Lantern")
                else:
                    self.log(f"cec: {who} asked who is on screen; not answering while Lantern is idle or asleep")
            return
        if op == 0x82 and len(pl) >= 2:  # ACTIVE_SOURCE
            phys = self._phys(pl[0], pl[1])
            if init == 5:
                return  # audio systems often claim it whatever the TV shows
            if init == 0 and now - self.asked_at < 3:
                # The TV answering Lantern's question names itself when nothing
                # else answers, including while it shows Lantern (which doesn't
                # announce itself). Only the TV's own unprompted announcement counts.
                return
            if init != 0 and self.tv_said and phys != self.tv_said and now - self.tv_said_at < 3 \
                    and now - self.tv_woke_at >= 5:
                # An echo right after someone chose another input on a TV that was
                # already on. (When the TV just woke up, it's the device that woke
                # it taking over: that one counts, and wins.)
                self.log(f"cec: ignored {who} claiming {phys}: the TV had just chosen {self.tv_said}")
                return
            if not self._from_us(init) and phys != self.phys:
                self._claim_gen += 1  # another device took the screen: Lantern doesn't answer back
            if init == 0:
                self.tv_said, self.tv_said_at = phys, now
            self._set_active(phys, who)
            return
        if op == 0x9D and len(pl) >= 2:  # INACTIVE_SOURCE
            if self._phys(pl[0], pl[1]) == self.active_phys:
                self.active_phys = None
            return
        if op == 0x90 and init == 0 and pl:  # REPORT_POWER_STATUS from the TV
            self.tv_power = "on" if pl[0] in (0, 2) else "standby" if pl[0] in (1, 3) else self.tv_power

    def _from_us(self, init):
        return init == self.log_addr

    def _announce_later(self, why, delay=3.0):
        gen = self._claim_gen

        def fire():
            if gen != self._claim_gen:
                self.log(f"cec: not announcing Active Source ({why}): another device took the screen")
            elif not self.may_claim():
                self.log(f"cec: not announcing Active Source ({why}): Lantern is idle or asleep")
            elif self.active_phys == self.phys and self.tv_power != "standby":
                self._announce(why)
        t = threading.Timer(delay, fire)
        t.daemon = True
        t.start()

    def _announce(self, why):
        """Broadcast Active Source for Lantern, which the TV already shows."""
        now = time.monotonic()
        if now - getattr(self, "_announced_at", -1e9) < 2:
            return
        self._announced_at = now
        self.log(f"cec: announce Active Source ({why}; acknowledgement, not a TV-on or input switch)")
        threading.Thread(target=self._run, args=(*self._d(), "--to", "15", "--active-source", f"phys-addr={self.phys}"),
                         kwargs={"timeout": 5}, daemon=True).start()

    def _ask_who_is_on_screen(self):
        self.asked_at = time.monotonic()
        self._run(*self._d(), "--to", "15", "--request-active-source", timeout=5)

    def start_listener(self):
        """Keep a cec-ctl reading the bus (messages to Lantern and broadcasts;
        no root needed), feeding heard()."""
        if self.mock or self.listening or not self.available():
            return
        self.listening = True
        threading.Thread(target=self._listen_loop, daemon=True, name="cec-listen").start()

    def _listen_loop(self):
        raw_re = re.compile(r"Raw:\s*((?:0x[0-9a-fA-F]{2}\s*)+)")
        while True:
            if self.dev is None and not self.detect():
                time.sleep(15)
                continue
            try:
                proc = subprocess.Popen(["cec-ctl", "-d", str(self.dev), "--wait-for-msgs", "--show-raw"],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                # Ask once who's on screen; the answers are broadcasts heard above.
                # A query only: it turns nothing on and switches nothing.
                threading.Timer(1.5, self._ask_who_is_on_screen).start()
                for line in proc.stdout:
                    m = raw_re.search(line)
                    if m:
                        try:
                            self.heard(bytes(int(x, 16) for x in m.group(1).split()))
                        except Exception as e:
                            self.log(f"cec: couldn't read a message: {e!r}")
                proc.wait()
            except Exception as e:
                self.log(f"cec: listener: {e!r}")
            self.active_phys = None  # missed messages while it was down
            time.sleep(5)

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
