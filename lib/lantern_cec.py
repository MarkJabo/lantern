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

_clock = time.monotonic  # one clock for every timing below (tests drive their own)

# Timings from docs/cec-behavior.md.
ANSWER_DELAY = 3.0      # wait before answering the TV choosing Lantern's input
CLAIM_LOOKBACK = 10.0   # another device's claim this recent cancels any answer
TV_WAKE_WINDOW = 10.0   # routing this soon after the TV wakes is its last input, not a choice
ECHO_WINDOW = 3.0       # tracking only: a claim this soon after the TV chose another input
TV_POWER_FRESH = 90.0   # an "on" older than this is unknown: the TV may have gone off silently

CEC_ROLES = {0: "the TV", 1: "recorder 1", 2: "recorder 2", 3: "tuner 1", 4: "playback device 1",
             5: "the audio system", 6: "tuner 2", 7: "tuner 3", 8: "playback device 2", 9: "recorder 3",
             10: "tuner 4", 11: "playback device 3", 14: "a specific-use device", 15: "unregistered"}

# For the bus log (cec.log): message names as in the HDMI-CEC standard.
OPCODES = {
    0x00: "FEATURE_ABORT", 0x04: "IMAGE_VIEW_ON", 0x0D: "TEXT_VIEW_ON", 0x1A: "GIVE_DECK_STATUS",
    0x1B: "DECK_STATUS", 0x32: "SET_MENU_LANGUAGE", 0x36: "STANDBY", 0x41: "PLAY", 0x42: "DECK_CONTROL",
    0x44: "USER_CONTROL_PRESSED", 0x45: "USER_CONTROL_RELEASED", 0x46: "GIVE_OSD_NAME", 0x47: "SET_OSD_NAME",
    0x70: "SYSTEM_AUDIO_MODE_REQUEST", 0x71: "GIVE_AUDIO_STATUS", 0x72: "SET_SYSTEM_AUDIO_MODE",
    0x7A: "REPORT_AUDIO_STATUS", 0x7D: "GIVE_SYSTEM_AUDIO_MODE_STATUS", 0x7E: "SYSTEM_AUDIO_MODE_STATUS",
    0x80: "ROUTING_CHANGE", 0x81: "ROUTING_INFORMATION", 0x82: "ACTIVE_SOURCE", 0x83: "GIVE_PHYSICAL_ADDR",
    0x84: "REPORT_PHYSICAL_ADDR", 0x85: "REQUEST_ACTIVE_SOURCE", 0x86: "SET_STREAM_PATH",
    0x87: "DEVICE_VENDOR_ID", 0x89: "VENDOR_COMMAND", 0x8A: "VENDOR_REMOTE_BUTTON_DOWN",
    0x8B: "VENDOR_REMOTE_BUTTON_UP", 0x8C: "GIVE_DEVICE_VENDOR_ID", 0x8D: "MENU_REQUEST", 0x8E: "MENU_STATUS",
    0x8F: "GIVE_DEVICE_POWER_STATUS", 0x90: "REPORT_POWER_STATUS", 0x91: "GET_MENU_LANGUAGE",
    0x9D: "INACTIVE_SOURCE", 0x9E: "CEC_VERSION", 0x9F: "GET_CEC_VERSION", 0xA0: "VENDOR_COMMAND_WITH_ID",
    0xA5: "GIVE_FEATURES", 0xA6: "REPORT_FEATURES", 0xC0: "INITIATE_ARC", 0xC1: "REPORT_ARC_INITIATED",
    0xC2: "REPORT_ARC_TERMINATED", 0xC3: "REQUEST_ARC_INITIATION", 0xC4: "REQUEST_ARC_TERMINATION",
    0xC5: "TERMINATE_ARC", 0xFF: "ABORT",
}
POWER_STATES = {0: "on", 1: "standby", 2: "turning on", 3: "turning off"}
BUS_LOG_MAX = 2_000_000  # bytes; then it moves to cec.log.old


def describe(raw):
    """One CEC message (header, opcode, operands) in words, e.g.
    '4 (playback device 1) -> 15 (everyone): ACTIVE_SOURCE 3.0.0.0  [4f 82 30 00]'."""
    hexs = " ".join(f"{b:02x}" for b in raw)
    if not raw:
        return "(empty)"
    init, dest = raw[0] >> 4, raw[0] & 15
    head = f"{init} ({CEC_ROLES.get(init, '?')}) -> {dest} ({'everyone' if dest == 15 else CEC_ROLES.get(dest, '?')})"
    if len(raw) == 1:
        return f"{head}: poll  [{hexs}]"
    op, pl = raw[1], raw[2:]
    name, args = OPCODES.get(op, f"opcode 0x{op:02x}"), ""
    phys = [f"{pl[i] >> 4}.{pl[i] & 15}.{pl[i + 1] >> 4}.{pl[i + 1] & 15}" for i in range(0, len(pl) - 1, 2)]
    if op in (0x82, 0x86, 0x9D, 0x81, 0x84, 0x70) and phys:
        args = phys[0]
    elif op == 0x80 and len(phys) >= 2:
        args = f"{phys[0]} to {phys[1]}"
    elif op == 0x90 and pl:
        args = POWER_STATES.get(pl[0], f"0x{pl[0]:02x}")
    elif op in (0x72, 0x7E) and pl:
        args = "on" if pl[0] else "off"
    elif op == 0x47:
        args = repr(bytes(pl).decode("ascii", "replace"))
    elif op == 0x00 and len(pl) >= 2:
        args = f"{OPCODES.get(pl[0], f'0x{pl[0]:02x}')}, reason {pl[1]}"
    elif pl:
        args = " ".join(f"{b:02x}" for b in pl)
    return f"{head}: {name}{' ' + args if args else ''}  [{hexs}]"


class CEC:
    def __init__(self, log=print, mock=False):
        self.log = log
        self.mock = mock
        self.dev = None          # adapter index, e.g. 1 for /dev/cec1
        self.phys = None         # our physical address, e.g. "1.0.0.0"
        self.tv_vendor = None
        self._tv_power, self._tv_power_at = None, -1e9  # see tv_power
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
        self.power_state = lambda: "on"   # () -> "on" | "standby": Lantern's, for Report Power Status
        self.enabled = lambda: True       # () -> bool: "Control the TV" is on (off: Lantern sends nothing)
        self.on_other_claim = None  # () -> None: another device took the screen
        self.on_tv_gone = None      # () -> None: the TV went to standby or Lantern lost track of it
        self.on_input = None        # () -> None: the TV's input changed, or became unknown
        self.us_at = -1e9           # when the TV (or Lantern, for a press) last made Lantern the input
        self._claim_gen = 0         # bumped by every other device's claim: cancels a pending one
        self.other_claim_at = -1e9  # when another device last claimed the screen (even an "echo")
        self.tv_woke_at = -1e9      # when the TV last came out of standby (heard on the bus)
        # The TV itself said it shows Lantern (or Lantern switched it for a user action),
        # since it last woke and since Lantern last had an address. Guesses don't count.
        self.confirmed_us = False
        # Timestamped log of every message heard and sent, and adapter events, for
        # diagnosing what the TV and other devices do (set by the API: cec.log).
        self.bus_log = None
        self._bus_lock = threading.Lock()

    @property
    def tv_power(self):
        """"on" | "standby" | None (unknown / no answer). "on" expires after
        TV_POWER_FRESH: many TVs go to standby without saying so, and a TV that's
        then woken by another device names its last input (maybe Lantern's) first."""
        if self._tv_power == "on" and _clock() - self._tv_power_at > TV_POWER_FRESH:
            return None
        return self._tv_power

    @tv_power.setter
    def tv_power(self, value):
        self._tv_power, self._tv_power_at = value, _clock()

    # ------------------------------------------------------------ helpers
    def _run(self, *args, timeout=6):
        started = time.time()
        try:
            p = subprocess.run(["cec-ctl", *args], capture_output=True, text=True, timeout=timeout)
            code, out = p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            code, out = 124, "timed out"
        except FileNotFoundError:
            code, out = 127, "cec-ctl not installed"
        if "--to" in args or "--playback" in args:
            what = " ".join(args[2:] if args[:1] == ("-d",) else args)
            self.bus(f"SENT {what}: {self._tx_result(code, out)}", at=started)
        return code, out

    @staticmethod
    def _tx_result(code, out):
        """What came of one cec-ctl transmission, for the bus log."""
        if code:
            return f"failed ({code}): {out.strip().splitlines()[-1][:160] if out.strip() else '?'}"
        if "NACK" in out or "Not Acknowledged" in out:
            return "nobody acknowledged it (NACK)"
        if "Timed out" in out or "Time Out" in out:
            return "no reply (timed out)"
        if "Received from" in out:
            reply = out.split("Received from", 1)[1].split("Sequence:", 1)[0]
            return "reply from " + " ".join(reply.split())[:200]
        if "Logical Address" in out and "Transmit from" not in out:
            m = re.search(r"Logical Address\s*:\s*(\d+)", out.split("Logical Addresses", 1)[-1])
            return f"registered at logical address {m.group(1) if m else '?'}"
        return "acknowledged"

    def snapshot(self):
        return (f"[TV {self.tv_power or 'power unknown'}, input {self.active_phys or 'unknown'}"
                f"{' (' + self.active_from + ')' if self.active_phys else ''}, TV confirmed Lantern: "
                f"{'yes' if self.confirmed_us else 'no'}, Lantern {self.phys} / logical {self.log_addr}]")

    def note(self, msg):
        """A decision (above all one not to send something): the journal and the bus log."""
        self.log(f"cec: {msg}")
        self.bus(f"NOTE {msg} {self.snapshot()}")

    def bus(self, line, at=None):
        """One timestamped line in the CEC bus log (cec.log), if there is one."""
        if not self.bus_log:
            return
        t = time.time() if at is None else at
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"
        try:
            with self._bus_lock:
                if os.path.exists(self.bus_log) and os.path.getsize(self.bus_log) > BUS_LOG_MAX:
                    os.replace(self.bus_log, str(self.bus_log) + ".old")
                with open(self.bus_log, "a") as f:
                    f.write(f"{stamp} {line}\n")
        except OSError:
            pass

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

    def _held_address(self):
        """The logical address Lantern's playback setup holds now, or None if the
        adapter isn't set up as Lantern (or holds no address)."""
        if fcntl is None or self.dev is None:
            return None
        try:
            fd = os.open(f"/dev/cec{self.dev}", os.O_RDWR)
            try:
                buf = bytearray(LOG_ADDRS.size)
                fcntl.ioctl(fd, CEC_ADAP_G_LOG_ADDRS, buf)
            finally:
                os.close(fd)
        except OSError:
            return None
        f = LOG_ADDRS.unpack(bytes(buf))
        if f[3] and f[6].rstrip(b"\0") == b"Lantern":
            # 15 = none right now (no TV: the kernel claims it again when one appears)
            return f[0][0] if f[0][0] < 15 else 15
        return None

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
            held = self._held_address()
            if held is not None:
                # Already set up (a restart or an update keeps the kernel's setup; two
                # callers at start): registering again would drop the address and claim
                # it anew, so the TV sees Lantern leave and rejoin.
                self.registered = True
                if held < 15:
                    self.log_addr = held
                self.bus(f"EVENT already registered ({'logical address ' + str(held) if held < 15 else 'no address while no TV answers'};"
                         f" reason: {reason}); nothing sent")
                return True
            self.log(f"cec: register as a playback device (reason: {reason}; no power or input command)")
            code, out = self._run(*self._d(), "--playback", "--osd-name", "Lantern")
            self.registered = code == 0 and "Logical Address" in out
            if self.registered:
                try:
                    self.log_addr = self._prefer_address(PREFERRED_LA)
                    self.log(f"cec: Lantern is playback device at logical address {self.log_addr}")
                    self.bus(f"EVENT Lantern holds logical address {self.log_addr} (reason: {reason})")
                    if self.log_addr == 4:
                        self.log("cec: Lantern holds logical address 4, which a streaming box that was asleep "
                                 "may also use; restart Lantern once the other devices are on")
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
        self.note(f"send image-view-on + active-source{' + system-audio-mode-request' if audio else ''} "
                 f"(reason: {reason or '?'}; trigger: {trigger or '?'})")
        if self.mock:
            self.tv_power = "on"
            return True
        if not self._ensure():
            return False
        gen = self._claim_gen
        ok1, out1 = self._run(*self._d(), "--to", "0", "--image-view-on")
        ok2, out2 = self._run(*self._d(), "--to", "15", "--active-source", f"phys-addr={self.phys}")
        if ok2 == 0 and gen != self._claim_gen:
            self.note("another device claimed the screen while Lantern was switching to itself: "
                      "the TV follows whichever came last, so the input is left as that device's")
        elif ok2 == 0:
            # Not "the TV said": another device claiming the screen right after
            # this is real (the TV follows the latest claim), never an echo.
            self._set_active(self.phys, "Lantern")
            self.confirmed_us = True  # Lantern switched it, for a user action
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
        self.note(f"send standby to {'every HDMI device' if everything else 'the TV'} (reason: {reason or '?'})")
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
            self.confirmed_us = False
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
        """Nothing was announced yet, but Lantern is clearly on screen. A guess:
        it saves a needless switch, but never lets Lantern answer for the TV."""
        if self.active_phys is None and self.phys:
            self._set_active(self.phys, f"inference: {why}")

    def forget(self, why):
        """Lost track of the TV (its HDMI went away, the listener restarted):
        input and power unknown until the TV says again."""
        if self.active_phys is not None or self.tv_power is not None or self.confirmed_us:
            self.log(f"cec: TV input and power now unknown ({why})")
        self.active_phys, self.tv_power, self.confirmed_us = None, None, False
        if self.on_tv_gone:
            self.on_tv_gone()
        if self.on_input:
            self.on_input()

    def address_event(self, line, now=None):
        """An adapter event from the listener, e.g. 'State Change: PA: 2.0.0.0, LA mask: 0x0100'.
        The physical address goes to f.f.f.f when the TV drops the HDMI connection
        (long standby on many TVs); when it comes back, the TV has just woken."""
        now = _clock() if now is None else now
        m = re.search(r"PA:\s*([0-9a-f.]+)", line)
        if not m:
            return
        pa = m.group(1)
        if pa == "f.f.f.f":
            if not getattr(self, "_pa_lost", False):
                self._pa_lost = True
                self.forget("the TV dropped the HDMI connection")
            return
        if getattr(self, "_pa_lost", False):
            self._pa_lost = False
            self.tv_woke_at = now  # anything routed in the next moments is the TV waking up
            self.log(f"cec: the TV's HDMI connection is back (physical address {pa})")
        if pa != self.phys and self.phys is not None:
            self.log(f"cec: Lantern's physical address changed from {self.phys} to {pa}")
            self.forget("physical address changed")
        self.phys = pa
        if not self.registered and self.enabled() and not self.mock:
            # No TV when Lantern started: register now (registration only, no claim).
            threading.Thread(target=self.register, kwargs={"reason": "a TV appeared"}, daemon=True).start()
        mm = re.search(r"LA mask:\s*0x([0-9a-f]+)", line)
        if mm and int(mm.group(1), 16):
            mask = int(mm.group(1), 16)
            self.log_addr = (mask & -mask).bit_length() - 1

    def maybe_elsewhere(self):
        """Another device claimed the screen after the TV last showed Lantern
        (input tracking may still say Lantern, for an echo)."""
        return self.other_claim_at > self.us_at

    def _set_active(self, phys, who):
        if phys == self.phys:
            self.us_at = _clock()
        if phys != self.active_phys:
            ours = " (Lantern)" if phys == self.phys else ""
            self.log(f"cec: TV input is now {phys}{ours}, announced by {who}")
            self.bus(f"NOTE TV input is now {phys}{ours}, announced by {who}")
        changed = phys != self.active_phys
        self.active_phys, self.active_from = phys, who
        if changed and self.on_input:
            self.on_input()

    def heard(self, raw, now=None):
        """One message from the bus (raw bytes: header, opcode, operands).

        Tracks which input the TV shows (docs/cec-behavior.md, section 5). The
        TV switching inputs broadcasts SET_STREAM_PATH (or ROUTING_CHANGE) with
        the new input's address; a device taking the screen broadcasts
        ACTIVE_SOURCE, and that always wins. The soundbar (logical address 5) is
        ignored: it claims to be the active source whatever the TV shows. The
        only things this ever sends are answers that can't switch the input."""
        now = _clock() if now is None else now
        if len(raw) < 2:
            return
        init, dest, op, pl = raw[0] >> 4, raw[0] & 15, raw[1], raw[2:]
        who = CEC_ROLES.get(init, f"logical address {init}")
        if op == 0x36:  # STANDBY
            self.log(f"cec: heard Standby from {who} to {'everyone' if dest == 15 else CEC_ROLES.get(dest, dest)}")
            if dest == 15:  # everything on the bus goes to standby, the TV too
                self.tv_power = "standby"
                self.active_phys = None
                self.confirmed_us = False
                if self.on_tv_gone:
                    self.on_tv_gone()
            return
        if op in (0x86, 0x80, 0x81) and init == 0 and len(pl) >= 2:  # SET_STREAM_PATH, ROUTING_CHANGE/INFO
            phys = self._phys(pl[2], pl[3]) if op == 0x80 and len(pl) >= 4 else self._phys(pl[0], pl[1])
            if self.tv_power != "on":
                # Out of standby, or not known to be on (a long TV-off, a restart): the
                # TV is waking up on its last input, which isn't a choice of Lantern.
                self.tv_woke_at = now
            waking = now - self.tv_woke_at < TV_WAKE_WINDOW
            self.tv_said, self.tv_said_at = phys, now
            self.tv_power = "on"
            if phys == self.phys and now - self.other_claim_at < CLAIM_LOOKBACK:
                # Naming Lantern's input just after a device claimed the screen (often
                # the TV waking up on its last input, even when Lantern didn't know it
                # was off): the TV is about to follow that device, which stays the input.
                self.note(f"the TV named Lantern's input, but {self.active_from or 'another device'} "
                          "claimed the screen moments ago: that device wins")
                return
            self._set_active(phys, who)
            # Only a choice made on a TV that's already on confirms Lantern.
            self.confirmed_us = phys == self.phys and not waking
            if phys == self.phys and self.on_tv_chose_us:
                self.on_tv_chose_us()  # shows Lantern's screen; sends nothing
            if op == 0x86 and phys == self.phys:
                if waking:
                    self.note("not answering the TV naming Lantern's input: it's waking up on its last "
                              "input, and a device that woke it may be about to take it")
                else:
                    # The TV chose Lantern's input (its remote or menu). A playback
                    # device answers with Active Source (TVs forward their remote's keys
                    # to the active source only), but only if nobody else claims the
                    # screen meanwhile and Lantern is in use (see _may_answer).
                    self._announce_later("the TV chose Lantern's input")
            return
        if op == 0x85 and not self._from_us(init):  # REQUEST_ACTIVE_SOURCE from someone else
            if self.active_phys == self.phys and self.tv_power != "standby":
                ok, why_not = self._may_answer(now)
                if ok:
                    self._announce(f"{who} asked who is on screen, and it's Lantern")
                else:
                    self.note(f"{who} asked who is on screen; not answering ({why_not})")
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
            if phys == self.phys:
                return  # Lantern's own claim (by address: a box may share Lantern's logical address)
            # Another device (or the TV for its own apps) took the screen: that always
            # wins. Cancel any answer Lantern was about to give, even for an "echo".
            self._claim_gen += 1
            self.other_claim_at = now
            self.confirmed_us = False
            if self.on_other_claim:
                self.on_other_claim()
            if init != 0 and self.tv_said and phys != self.tv_said and now - self.tv_said_at < ECHO_WINDOW \
                    and now - self.tv_woke_at >= TV_WAKE_WINDOW:
                # Tracking only: an echo right after someone chose another input on a
                # TV that was already on. (When the TV just woke, the device that
                # woke it is taking over: that one counts.)
                self.note(f"{who} claimed {phys} just after the TV chose {self.tv_said}: "
                          "input tracking keeps the TV's choice; any answer Lantern had pending is cancelled")
                return
            if init == 0:
                self.tv_said, self.tv_said_at = phys, now
            self._set_active(phys, who)
            return
        if op == 0x9D and len(pl) >= 2:  # INACTIVE_SOURCE
            if self._phys(pl[0], pl[1]) == self.active_phys:
                self.active_phys = None
                self.confirmed_us = False
            return
        if op == 0x90 and init == 0 and pl:  # REPORT_POWER_STATUS from the TV
            self.tv_power = "on" if pl[0] in (0, 2) else "standby" if pl[0] in (1, 3) else self.tv_power
            if self.tv_power == "standby":
                self.confirmed_us = False
                if self.on_tv_gone:
                    self.on_tv_gone()
            return
        if dest == self.log_addr and dest != 15 and init != dest:
            self._answer_query(init, op)

    def _answer_query(self, init, op):
        """Directed questions the kernel leaves to Lantern (its listener counts as a
        follower, so the kernel doesn't answer these itself). Neither can switch input."""
        if not self.enabled():
            return
        if op == 0x8F:  # GIVE_DEVICE_POWER_STATUS
            state = self.power_state()
            args = ["--report-power-status", f"pwr-state={1 if state == 'standby' else 0}"]
        elif op in (0x1A, 0x8D, 0x08, 0x41, 0x42):  # deck, menu, tuner and play requests: not supported
            args = ["--feature-abort", f"abort-msg={op},reason=0"]
        else:
            return
        threading.Thread(target=self._run, args=(*self._d(), "--to", str(init), *args),
                         kwargs={"timeout": 5}, daemon=True).start()

    def _may_answer(self, now):
        """(ok, why not): may Lantern send Active Source without a user action right now?
        Only when that can't switch the TV's input (docs/cec-behavior.md, rule R3)."""
        if not self.enabled():
            return False, "HDMI-CEC control is off"
        if not self.may_claim():
            return False, "Lantern isn't in use (idle, asleep, nobody pressed anything since it woke, or CEC off)"
        if not self.confirmed_us or self.active_phys != self.phys:
            return False, "the TV hasn't itself said it shows Lantern"
        if self.tv_power != "on":
            return False, "the TV isn't known to be on"
        if now - self.other_claim_at < CLAIM_LOOKBACK:
            return False, "another device claimed the screen moments ago"
        if now - self.tv_woke_at < TV_WAKE_WINDOW:
            return False, "the TV is just waking up"
        return True, ""

    def _from_us(self, init):
        return init == self.log_addr

    def _announce_later(self, why, delay=ANSWER_DELAY):
        gen = self._claim_gen
        asked = _clock()

        def fire():
            now = _clock()
            if gen != self._claim_gen or self.other_claim_at >= asked - CLAIM_LOOKBACK:
                self.note(f"not announcing Active Source ({why}): another device took the screen")
                return
            ok, why_not = self._may_answer(now)
            if ok and self.active_phys == self.phys:
                self._announce(why)
            else:
                self.note(f"not announcing Active Source ({why}): {why_not or 'the TV shows something else'}")
        t = threading.Timer(delay, fire)
        t.daemon = True
        t.start()

    def _announce(self, why):
        """Broadcast Active Source for Lantern, which the TV already shows."""
        now = _clock()
        if now - getattr(self, "_announced_at", -1e9) < 2:
            return
        self._announced_at = now
        self.note(f"announce Active Source ({why}; acknowledgement, not a TV-on or input switch)")
        threading.Thread(target=self._run, args=(*self._d(), "--to", "15", "--active-source", f"phys-addr={self.phys}"),
                         kwargs={"timeout": 5}, daemon=True).start()

    def _ask_who_is_on_screen(self):
        if not self.enabled():
            return
        self.asked_at = _clock()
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
                self.bus(f"EVENT listening on /dev/cec{self.dev} (hears broadcasts and messages to Lantern; "
                         "not messages between other devices)")
                threading.Timer(1.5, self._ask_who_is_on_screen).start()
                for line in proc.stdout:
                    if "Event:" in line:  # e.g. the physical address changing as the TV's HDMI comes and goes
                        self.bus("EVENT " + line.strip())
                        self.address_event(line)
                    m = raw_re.search(line)
                    if m:
                        try:
                            raw = bytes(int(x, 16) for x in m.group(1).split())
                            self.bus("HEARD " + describe(raw))
                            self.heard(raw)
                        except Exception as e:
                            self.log(f"cec: couldn't read a message: {e!r}")
                proc.wait()
                self.bus(f"EVENT listener stopped (cec-ctl exited {proc.returncode})")
            except Exception as e:
                self.log(f"cec: listener: {e!r}")
            self.forget("the CEC listener restarted; it may have missed messages")
            time.sleep(5)

    def active_source(self):
        """Ask the bus who's showing on the TV. Returns (phys_addr, logical_addr) or (None, None).

        Soundbars (logical address 5) often answer for themselves no matter
        what's on screen, so callers should only trust playback devices."""
        if self.mock:
            return self.phys, 8
        if not self._ensure():
            return None, None
        self.asked_at = _clock()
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
