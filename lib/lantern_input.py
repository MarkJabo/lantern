"""
Input bridge.

Chromium's Gamepad API inside cage loses controllers that disconnect and
reconnect, so the API reads /dev/input/event* itself (python3-evdev) and
streams normalized button events to the UI over Server-Sent Events:

    up down left right a b lb rb start select y home

Each event is a transition of the combined state of every connected pad
(press on one pad, release on another is handled correctly), so the UI
does key-repeat itself and a press never fires twice.

It also keeps track of keyboards and the TV remote (HDMI-CEC shows up as an
input device too), only to know that someone is there: keyboards reach the
UI through cage as normal key events, so the bridge never forwards them.

Volume keys on keyboards (KEY_VOLUMEUP/DOWN/MUTE, usually on the keyboard's
separate "Consumer Control" device) go to on_volume, in the launcher and
during games. During a game the bridge grabs just those devices and passes
every other key on through a virtual copy (uinput), so Moonlight never sees
the volume keys and doesn't send them to the PC.

Link stalls. A Bluetooth link can go quiet for a moment (interference, a
power-saving schedule). Button events only come on change, so a press whose
release is stuck in the stall would stay held, and a held direction would
keep scrolling. The bridge watches each controller's motion-sensor device,
which reports continuously while the link works: when it goes silent longer
than that controller's normal gaps while a button is held, the bridge
releases its buttons and ignores it until reports flow again, then reads the
real button state from the kernel (EVIOCGKEY). The same resync runs after
SYN_DROPPED, so a lost release can't leave a button stuck. The gaps are also
counted (dropouts per minute, for the Controllers page), during games too.
"""

import collections
import glob
import os
import selectors
import struct
import threading
import time

try:
    import evdev
    from evdev import ecodes as E
except ImportError:  # not installed, or not Linux (mock mode on a dev PC)
    evdev = None
    E = None

BUTTONS = ("up", "down", "left", "right", "a", "b", "lb", "rb", "start", "select", "y", "home")
STICK_ON, STICK_OFF = 0.55, 0.35  # hysteresis so a resting stick doesn't chatter
SKIP_NAMES = ("touchpad", "motion sensors", "consumer control", "system control", "mouse")
NOT_MEDIA = ("touchpad", "motion sensors", "mouse")
UINPUT_PHYS = "lantern-uinput"  # our own virtual copies; never picked up again
STALL_MIN, STALL_MAX = 0.10, 0.40  # silence that counts as a stall: 4x the controller's usual worst gap, within these
DROPOUT_S = 0.20                    # a gap this long is a dropout on the Controllers page
LOG_GAP_S = 0.50                    # and this long goes in the log
BUS_BLUETOOTH, BUS_CEC = 0x05, 0x1E
VENDOR_FAMILY = {0x054C: "ps"}  # Sony. Everything else gets Xbox-style names.


PS_NAMES = ("dualsense", "dualshock")


def family_from_names(names):
    """Button-name family from controller names, e.g. the Bluetooth controllers
    this Pi has paired. A Sony pad also calls itself just "Wireless Controller"."""
    for n in names or ():
        low = (n or "").lower()
        if any(k in low for k in PS_NAMES) or low.strip() == "wireless controller":
            return "ps"
    return "xbox" if names else None


def choose_family(pads, last_used, remembered, hint):
    """Which button names to show. Never mixes families on one screen.

    pads:       families of the controllers connected now, in order
    last_used:  family of the controller pressed most recently
    remembered: family of the last controller that was connected at all
    hint:       family guessed from paired controllers (when nothing ever connected)"""
    if pads:
        return last_used if last_used in pads else pads[0]
    return last_used or remembered or hint or "xbox"


def _key_map():
    return {
        E.BTN_SOUTH: "a", E.BTN_EAST: "b", E.BTN_TL: "lb", E.BTN_TR: "rb", E.BTN_START: "start",
        E.BTN_SELECT: "select", E.BTN_MODE: "home",
        # The top face button (Triangle / Y). Drivers disagree on NORTH vs WEST
        # for Xbox pads, and X/Square does nothing in Lantern, so accept both.
        E.BTN_NORTH: "y", E.BTN_WEST: "y",
        E.BTN_DPAD_UP: "up", E.BTN_DPAD_DOWN: "down", E.BTN_DPAD_LEFT: "left", E.BTN_DPAD_RIGHT: "right",
    }


def _remote_map():
    # Only keys Chromium wouldn't understand on its own. The TV remote's arrows,
    # Enter and Back already arrive in the UI as ordinary key presses.
    return {E.KEY_OK: "a", E.KEY_SELECT: "a", E.KEY_EXIT: "b"}


def _battery_dir(path):
    """sysfs power_supply of the device behind /dev/input/eventN, if it reports one."""
    try:
        node = os.path.realpath(f"/sys/class/input/{os.path.basename(path)}/device")
    except OSError:
        return None
    for _ in range(4):
        ps = os.path.join(node, "power_supply")
        if os.path.isdir(ps):
            for name in os.listdir(ps):
                if os.path.exists(os.path.join(ps, name, "capacity")):
                    return os.path.join(ps, name)
        node = os.path.dirname(node)
    return None


class Device:
    def __init__(self, dev, ident, kind):
        self.dev = dev
        self.ident = ident
        self.kind = kind  # pad | keyboard | media | remote
        self.name = dev.name
        self.uniq = (dev.uniq or "").upper()
        self.bluetooth = dev.info.bustype == BUS_BLUETOOTH
        self.family = VENDOR_FAMILY.get(dev.info.vendor, "xbox")
        self.battery_dir = _battery_dir(dev.path) if kind == "pad" else None
        self.held = set()  # (source, button)
        self.tapped = set()    # buttons pressed since the last recompute (a press and release can share a frame)
        self.stalled = False   # its link went quiet: buttons count as released until reports flow again
        self.dropping = False  # after SYN_DROPPED, until the next SYN_REPORT
        self.group = InputBridge._group(dev)
        self.last_event = time.monotonic()
        self.last_input = time.monotonic()  # a real press or stick movement (for turning idle controllers off)
        # Live once it has sent a button or stick event. An Xbox controller can
        # get an input device (and battery) while it's still blinking, before
        # any input flows; the UI calls it connected only once it's live.
        self.live = False
        self.axes = {}
        if kind == "pad":
            for code in (E.ABS_X, E.ABS_Y):
                try:
                    info = dev.absinfo(code)
                    self.axes[code] = ((info.min + info.max) / 2, max(1, (info.max - info.min) / 2))
                except Exception:
                    pass

    def battery(self):
        if not self.battery_dir:
            return None
        try:
            with open(os.path.join(self.battery_dir, "capacity")) as f:
                cap = int(f.read().strip())
            with open(os.path.join(self.battery_dir, "status")) as f:
                status = f.read().strip()
            return {"level": cap, "charging": status in ("Charging", "Full")}
        except (OSError, ValueError):
            return None

    def buttons(self):
        return set() if self.stalled else {b for _, b in self.held}


# Reading events. Not with InputDevice.read(): python-evdev before 1.9.3 (Debian
# and Raspberry Pi OS ship 1.9.1) leaks about 80 bytes for every event it reads.
# A DualSense's motion sensors send ~3000 events a second, so that came to almost
# 1 GB per hour of play, until the Pi ran out of memory. The kernel's format is a
# plain struct, so Lantern reads it itself, which works with every version.
_EVENT = struct.Struct("llHHi")  # struct input_event: sec, usec, type, code, value


class InputEvent:
    __slots__ = ("sec", "usec", "type", "code", "value")

    def __init__(self, sec, usec, type_, code, value):
        self.sec, self.usec, self.type, self.code, self.value = sec, usec, type_, code, value

    def timestamp(self):
        return self.sec + self.usec / 1e6


def read_raw(dev):
    """Waiting events as (sec, usec, type, code, value). Raises BlockingIOError
    when there are none, OSError when the device is gone, like InputDevice.read()."""
    return _EVENT.iter_unpack(os.read(dev.fd, _EVENT.size * 64))


def read_events(dev):
    return [InputEvent(*e) for e in read_raw(dev)]


class Link:
    """Report timing of one controller, from a device of it that reports
    continuously while the link works (the DualSense's motion sensors)."""

    def __init__(self, dev, ident, group, log):
        self.dev, self.ident, self.group, self.log = dev, ident, group, log
        self.name = dev.name.replace(" Motion Sensors", "")
        self.last = None              # kernel time of the latest report
        self.synced = False           # False across a buffer overrun: that gap isn't known
        self.gaps = collections.deque(maxlen=500)
        self.reports = collections.deque()   # kernel times of reports in the last 5 s
        self.dropouts = collections.deque()  # (kernel time, gap s), last 10 min
        self.started = time.time()

    def drain(self):
        """Read everything that arrived. True if at least one report came in."""
        got = False
        try:
            for sec, usec, typ, code, _ in read_raw(self.dev):
                if typ != E.EV_SYN:
                    continue
                if code == E.SYN_DROPPED:
                    self.synced = False
                elif code == E.SYN_REPORT:
                    t = sec + usec / 1e6
                    if self.last is not None and self.synced:
                        self.note_gap(t, t - self.last)
                    self.last, self.synced, got = t, True, True
                    self.reports.append(t)
        except BlockingIOError:
            pass
        while self.reports and self.reports[0] < (self.last or 0) - 5:
            self.reports.popleft()
        return got

    def note_gap(self, t, g):
        self.gaps.append(g)
        if g >= DROPOUT_S:
            self.dropouts.append((t, g))
            if g >= LOG_GAP_S:
                self.log(f"input: {self.name}: no reports for {g * 1000:.0f} ms")
        while self.dropouts and self.dropouts[0][0] < t - 600:
            self.dropouts.popleft()

    def threshold(self):
        if len(self.gaps) < 50:
            return STALL_MAX
        worst = sorted(self.gaps)[int(len(self.gaps) * .98)]
        return min(STALL_MAX, max(STALL_MIN, 4 * worst))

    def silent_for(self, now):
        return None if self.last is None else now - self.last

    def stats(self, now=None):
        now = now or time.time()
        last_min = [g for t, g in self.dropouts if t >= now - 60]
        silent = self.silent_for(now) or 0
        return {"rate": round(len(self.reports) / min(5, max(1, now - self.started))) if self.reports else 0,
                "dropouts_1m": len(last_min) + (1 if silent >= DROPOUT_S else 0),
                "longest_1m_ms": round(max(last_min + [silent if silent >= DROPOUT_S else 0]) * 1000),
                "dropouts_10m": len(self.dropouts), "since": round(now - self.started)}


class InputBridge:
    # Owns its thread rather than subclassing Thread: Thread keeps private
    # attributes (_ident, _handle, ...) that silently shadow same-named methods.
    def __init__(self, hub, mock=False):
        self.thread = threading.Thread(target=self.run, daemon=True, name="input-bridge")
        self.hub = hub
        self.mock = mock
        self.available = evdev is not None and not mock and os.path.isdir("/dev/input")
        self.error = None if self.available else ("python3-evdev not installed" if evdev is None else "mock")
        self.devices = {}    # path -> Device
        self.ignored = {}    # path -> ident, for devices we don't care about
        self.warm_until = 0  # devices found before this (monotonic) count as working already
        self.state = set()   # combined pad buttons currently held
        self.last_family = None
        self.remembered_family = None   # last controller that was connected, kept after it leaves
        self.family_hint = None         # () -> "ps" | "xbox" | None, from paired controllers (set by the API)
        self.lock = threading.Lock()
        self.sel = selectors.DefaultSelector()
        # Hooks set by the API:
        #   gate(button, down) -> bool: False swallows the event (e.g. the press that wakes Lantern)
        #   on_activity(kind, button): any key press from any device we watch
        self.gate = None
        self.on_activity = None
        #   on_volume(key, repeat): key is "up" | "down" | "mute", from a keyboard
        self.on_volume = None
        #   on_stream_press(button): a controller press during a game (watched, not grabbed)
        self.on_stream_press = None
        self.grabs = {}        # path -> (device, uinput copy), during a game
        self.links = {}        # path -> Link (motion-sensor devices), also during a game
        self.link_skip = {}    # path -> ident: not a motion-sensor device
        self.grab_skip = {}  # path -> ident: not a volume-key device, or it couldn't be grabbed
        self.log = lambda msg: print(msg, flush=True)
        # While a game streams, Moonlight gets the controllers to itself: the
        # bridge closes every device and opens nothing until the stream ends.
        self.paused = False
        if self.available:
            self.keymap = _key_map()
            self.remotemap = _remote_map()
            self.vol_keys = {E.KEY_VOLUMEUP: "up", E.KEY_VOLUMEDOWN: "down", E.KEY_MUTE: "mute"}
        else:
            self.vol_keys = {}

    # ------------------------------------------------------------ public
    def start(self):
        self.warm_until = time.monotonic() + 5
        self.thread.start()

    def status(self):
        with self.lock:
            devs = list(self.devices.values())
        now = time.monotonic()
        pads = [{"name": d.name, "mac": d.uniq, "bluetooth": d.bluetooth, "family": d.family,
                 "battery": d.battery(), "quiet_s": round(now - d.last_event, 1), "idle_s": round(now - getattr(d, "last_input", d.last_event), 1), "live": d.live,
                 "link": self.link_stats(d.uniq)}
                for d in devs if d.kind == "pad"]
        hint = None
        if not pads and not self.last_family and not self.remembered_family and self.family_hint:
            try:
                hint = self.family_hint()
            except Exception:
                hint = None
        family = choose_family([p["family"] for p in pads], self.last_family, self.remembered_family, hint)
        return {"available": self.available, "error": self.error, "pads": pads, "family": family,
                "keyboards": [d.name for d in devs if d.kind == "keyboard"]}

    def set_paused(self, paused):
        if paused != self.paused:
            self.paused = paused
            if not paused:
                self.warm_until = time.monotonic() + 5  # controllers coming back from the game
                self.ignored.clear()  # keyboards and the TV remote were skipped during the game
            self.log("input: " + ("game started: only watching controllers (never grabbed)" if paused else "game over: controllers drive Lantern again"))

    def link_stats(self, mac):
        """Dropouts of a controller's link, or None if it has nothing that reports continuously."""
        mac = (mac or "").upper()
        for link in list(self.links.values()):
            if mac and link.group.upper() == mac:
                return link.stats()
        return None

    def idle_pads(self, seconds):
        """[(mac, name, idle seconds)] for Bluetooth controllers nobody has
        touched for at least `seconds` (presses and stick moves count)."""
        now = time.monotonic()
        with self.lock:
            return [(d.uniq, d.name, now - d.last_input) for d in self.devices.values()
                    if d.kind == "pad" and d.bluetooth and d.uniq and now - d.last_input >= seconds]

    def has_pad(self, mac):
        mac = mac.upper()
        with self.lock:
            return any(d.kind == "pad" and d.uniq == mac for d in self.devices.values())

    def pad_live(self, mac):
        mac = mac.upper()
        with self.lock:
            return any(d.kind == "pad" and d.uniq == mac and d.live for d in self.devices.values())

    def someone_connected(self):
        """A controller or keyboard is plugged in or connected (the TV remote doesn't count)."""
        with self.lock:
            return any(d.kind in ("pad", "keyboard") for d in self.devices.values())

    def pad_count(self):
        with self.lock:
            return sum(1 for d in self.devices.values() if d.kind == "pad")

    # ------------------------------------------------------------ internals
    @staticmethod
    def _node_id(path):
        try:
            st = os.stat(path)
            return (st.st_ino, st.st_rdev)
        except OSError:
            return None

    def _classify(self, dev):
        name = dev.name.lower()
        keys = set(dev.capabilities().get(E.EV_KEY, []))
        if dev.info.bustype == BUS_CEC:
            return "remote"
        if dev.phys == UINPUT_PHYS:
            return None
        if any(s in name for s in SKIP_NAMES):
            # A keyboard's media keys arrive on its own "Consumer Control" device.
            if keys & set(self.vol_keys) and not any(s in name for s in NOT_MEDIA) and E.BTN_SOUTH not in keys:
                return "media"
            return None
        if E.BTN_SOUTH in keys or E.BTN_GAMEPAD in keys:
            return "pad"
        letters = {getattr(E, f"KEY_{c}") for c in "QWERTYUIOPASDFGHJKLZXCVBNM"}
        if len(keys & letters) >= 20:
            return "keyboard"
        return None

    def _scan(self, pads_only=False):
        paths = set(glob.glob("/dev/input/event*"))
        changed = False
        for path in list(self.devices):
            if path not in paths or self._node_id(path) != self.devices[path].ident:
                self._drop(path)
                changed = True
        for path in list(self.ignored):
            if path not in paths or self._node_id(path) != self.ignored[path]:
                del self.ignored[path]
        for path in sorted(paths):
            if path in self.devices or path in self.ignored:
                continue
            ident = self._node_id(path)
            try:
                dev = evdev.InputDevice(path)
            except (OSError, PermissionError) as e:
                # Not readable yet (udev still applying permissions) or gone again; retry next scan.
                if getattr(e, "errno", None) == 13:
                    self.error = "No permission to read /dev/input (is the user in the 'input' group?)"
                continue
            try:
                kind = self._classify(dev)
                if not kind or (pads_only and kind != "pad"):
                    # (During a game only controllers are watched; set_paused
                    # forgets these again when the game ends.)
                    dev.close()
                    self.ignored[path] = ident
                    continue
                d = Device(dev, ident, kind)
                # Already connected when Lantern started, or coming back after a
                # game: it was working, and an idle controller sends nothing, so
                # don't make it prove itself again. Only fresh connections must.
                if time.monotonic() < self.warm_until:
                    d.live = True
            except OSError:
                dev.close()
                continue
            with self.lock:
                self.devices[path] = d
            if kind == "pad":
                self.remembered_family = d.family
                self.log(f"input: controller added: {d.name} ({path})")
            self.sel.register(dev.fd, selectors.EVENT_READ, path)
            if kind != "remote":
                changed = True
        if changed:
            self._publish_pads()
            self._recompute()

    def _drop(self, path, quiet=False):
        with self.lock:
            d = self.devices.pop(path, None)
        if not d:
            return
        if d.kind == "pad" and not quiet:
            self.log(f"input: controller removed: {d.name} ({path})")
        try:
            self.sel.unregister(d.dev.fd)
        except Exception:
            pass
        try:
            d.dev.close()
        except Exception:
            pass

    def _publish_pads(self):
        self.hub.publish("pads", self.status())

    def _recompute(self):
        with self.lock:
            now, from_pads, taps = set(), set(), set()
            for d in self.devices.values():
                now |= d.buttons()
                if d.kind != "remote":
                    from_pads |= d.buttons()
                    if not d.stalled:
                        taps |= d.tapped
                d.tapped = set()
        # A button pressed and released within one frame: report the press
        # (then the release below) instead of losing it.
        for b in taps - now - self.state:
            if self.paused:
                if self.on_stream_press:
                    try:
                        self.on_stream_press(b)
                    except Exception as e:
                        self.log(f"input: stream press: {e!r}")
                continue
            if self.gate is None or self.gate(b, True, "pad"):
                self.hub.publish("input", {"b": b, "down": True, "family": self.last_family})
            if self.gate is None or self.gate(b, False, "pad"):
                self.hub.publish("input", {"b": b, "down": False, "family": self.last_family})
        for b in BUTTONS:
            if (b in now) != (b in self.state):
                down = b in now
                if self.paused:
                    # A game is streaming: the press belongs to Moonlight, which
                    # reads the controller itself. Only tell the power logic.
                    if down and self.on_stream_press:
                        try:
                            self.on_stream_press(b)
                        except Exception as e:
                            self.log(f"input: stream press: {e!r}")
                    continue
                source = "pad" if b in from_pads or not down else "remote"
                if self.gate is None or self.gate(b, down, source):
                    self.hub.publish("input", {"b": b, "down": down, "family": self.last_family})
        self.state = now

    def _activity(self, kind, button=None):
        if self.on_activity:
            try:
                self.on_activity(kind, button)
            except Exception:
                pass

    def _volume(self, code, value):
        key = self.vol_keys.get(code)
        if not key or value not in (1, 2) or (key == "mute" and value == 2):
            return
        self._activity("volume")  # not a wake: volume is for whatever is on screen
        if self.on_volume:
            try:
                self.on_volume(key, value == 2)
            except Exception as e:
                self.log(f"input: volume: {e!r}")

    def _handle(self, d, ev):
        if ev.type == E.EV_KEY and ev.value == 1 and d.kind == "pad":
            d.last_input = time.monotonic()
        if ev.type == E.EV_KEY:
            if d.kind in ("keyboard", "media") and ev.code in self.vol_keys:
                self._volume(ev.code, ev.value)
                return False
            if d.kind == "media":
                return False
            if ev.value == 2:  # kernel autorepeat; the UI does its own
                return False
            if d.kind == "keyboard":
                if ev.value:
                    # The key's name, so Home / Windows can bring Lantern back from another input.
                    key = E.KEY.get(ev.code, ev.code)
                    self._activity("keyboard", key[0] if isinstance(key, list) else str(key))
                return False
            b = (self.remotemap if d.kind == "remote" else self.keymap).get(ev.code)
            if ev.value:
                if d.kind == "pad":
                    self.last_family = d.family
                name = b
                if not name and d.kind == "remote":
                    key = E.KEY.get(ev.code, ev.code)
                    name = key[0] if isinstance(key, list) else str(key)
                self._activity(d.kind, name)
            if not b:
                return False
            key = ("key", b)
            if ev.value:
                d.held.add(key)
                d.tapped.add(b)  # seen down in this frame, even if it's released before we look
            else:
                d.held.discard(key)
            return True
        if ev.type == E.EV_ABS and d.kind == "pad":
            if ev.code in (E.ABS_HAT0X, E.ABS_HAT0Y):
                neg, pos = ("left", "right") if ev.code == E.ABS_HAT0X else ("up", "down")
                d.held -= {("hat", neg), ("hat", pos)}
                if ev.value:
                    d.held.add(("hat", neg if ev.value < 0 else pos))
                    d.last_input = time.monotonic()
                    self.last_family = d.family
                    self._activity("pad", neg if ev.value < 0 else pos)
                return True
            if ev.code in d.axes:
                center, half = d.axes[ev.code]
                v = (ev.value - center) / half
                neg, pos = ("left", "right") if ev.code == E.ABS_X else ("up", "down")
                before = set(d.held)
                for name, sign in ((neg, -1), (pos, 1)):
                    k = ("stick", name)
                    if v * sign > STICK_ON:
                        d.held.add(k)
                    elif v * sign < STICK_OFF:
                        d.held.discard(k)
                if d.held - before:
                    d.last_input = time.monotonic()
                    self.last_family = d.family
                    self._activity("pad")
                return d.held != before
        return False

    # ------------------------------------------------------------ link stalls
    def _link_scan(self):
        paths = set(glob.glob("/dev/input/event*"))
        for path in list(self.links):
            if path not in paths or self._node_id(path) != self.links[path].ident:
                link = self.links.pop(path)
                try:
                    link.dev.close()
                except Exception:
                    pass
        for path in list(self.link_skip):
            if path not in paths or self._node_id(path) != self.link_skip[path]:
                del self.link_skip[path]
        for path in sorted(paths - set(self.links) - set(self.link_skip)):
            ident = self._node_id(path)
            try:
                dev = evdev.InputDevice(path)
            except OSError:
                continue
            if dev.name.lower().endswith("motion sensors") and dev.phys != UINPUT_PHYS:
                self.links[path] = Link(dev, ident, self._group(dev), self.log)
            else:
                dev.close()
                self.link_skip[path] = ident

    def _resync(self, d):
        """Held buttons from the kernel's current state (after a stall or SYN_DROPPED)."""
        held = set()
        try:
            for code in d.dev.active_keys():
                b = self.keymap.get(code)
                if b:
                    held.add(("key", b))
            for code, neg, pos in ((E.ABS_HAT0X, "left", "right"), (E.ABS_HAT0Y, "up", "down")):
                try:
                    v = d.dev.absinfo(code).value
                except Exception:
                    continue
                if v:
                    held.add(("hat", neg if v < 0 else pos))
            for code, (center, half) in d.axes.items():
                v = (d.dev.absinfo(code).value - center) / half
                neg, pos = ("left", "right") if code == E.ABS_X else ("up", "down")
                if v < -STICK_ON:
                    held.add(("stick", neg))
                elif v > STICK_ON:
                    held.add(("stick", pos))
        except OSError:
            return
        d.held = held

    def _link_tick(self):
        """Read the links; release a controller whose link went quiet while it
        held a button, and take it back when reports flow again. True if the
        combined button state may have changed."""
        alive = set()
        for link in list(self.links.values()):
            try:
                if link.drain():
                    alive.add(link.group)
            except OSError:
                pass
        if self.paused:
            return False
        dirty = False
        now = time.time()
        by_group = {link.group: link for link in self.links.values()}
        with self.lock:
            pads = [d for d in self.devices.values() if d.kind == "pad"]
        for d in pads:
            link = by_group.get(d.group)
            if not link:
                continue
            if d.stalled and d.group in alive:
                d.stalled = False
                self._resync(d)
                self.log(f"input: {link.name}: reports again; buttons read fresh")
                dirty = True
            elif not d.stalled and d.held:
                quiet = link.silent_for(now)
                if quiet is not None and quiet > link.threshold():
                    d.stalled = True
                    self.log(f"input: {link.name}: no reports for {quiet * 1000:.0f} ms with a button held; released it")
                    dirty = True
        return dirty

    # ------------------------------------------------------------ volume keys during a game
    @staticmethod
    def _group(dev):
        """Devices of one physical keyboard: same Bluetooth address, or same USB port."""
        return dev.uniq or (dev.phys or "").rsplit("/", 1)[0] or dev.name

    def _grab_scan(self):
        paths = set(glob.glob("/dev/input/event*"))
        for path in list(self.grabs):
            if path not in paths:
                self._ungrab(path)
        for path in list(self.grab_skip):
            if path not in paths or self._node_id(path) != self.grab_skip[path]:
                del self.grab_skip[path]
        found = []
        for path in sorted(paths - set(self.grabs) - set(self.grab_skip)):
            try:
                dev = evdev.InputDevice(path)
            except OSError:
                continue
            try:
                kind = self._classify(dev)
                keys = set(dev.capabilities().get(E.EV_KEY, []))
            except OSError:
                kind, keys = None, set()
            if kind in ("keyboard", "media") and keys & set(self.vol_keys):
                found.append((path, dev, kind))
            else:
                dev.close()
                self.grab_skip[path] = self._node_id(path)  # not one of ours; don't reopen every second
        # A keyboard whose volume keys come on its own Consumer Control device
        # is left alone: only that device is grabbed, typing stays untouched.
        media = {self._group(dev) for _, dev, k in found if k == "media"}
        media |= {self._group(dev) for dev, _ in self.grabs.values()
                  if any(s in dev.name.lower() for s in ("consumer control",))}
        for path, dev, kind in found:
            if kind == "keyboard" and self._group(dev) in media:
                dev.close()
                self.grab_skip[path] = self._node_id(path)
                continue
            try:
                copy = evdev.UInput.from_device(dev, name=dev.name, phys=UINPUT_PHYS,
                                                filtered_types=(E.EV_SYN, E.EV_FF, E.EV_REP))
            except Exception as e:  # no access to /dev/uinput: leave the device to Moonlight
                self.log(f"input: can't hold back volume keys of {dev.name}: {e}")
                dev.close()
                self.grab_skip[path] = self._node_id(path)
                continue
            try:
                dev.grab()
            except OSError as e:
                self.log(f"input: can't grab {dev.name}: {e}")
                copy.close()
                dev.close()
                self.grab_skip[path] = self._node_id(path)
                continue
            self.grabs[path] = (dev, copy)
            self.gsel.register(dev.fd, selectors.EVENT_READ, path)
            self.log(f"input: volume keys of {dev.name} stay on the Pi during the game")

    def _ungrab(self, path):
        dev, copy = self.grabs.pop(path)
        for fn in (lambda: self.gsel.unregister(dev.fd), dev.ungrab, copy.close, dev.close):
            try:
                fn()
            except Exception:
                pass

    def _release_grabs(self):
        for path in list(self.grabs):
            self._ungrab(path)
        self.grab_skip.clear()

    def _grab_pump(self, timeout):
        if not self.grabs:
            time.sleep(timeout)
            return
        for key, _ in self.gsel.select(timeout=timeout):
            path = key.data
            if path not in self.grabs:
                continue
            dev, copy = self.grabs[path]
            try:
                for ev in read_events(dev):
                    if ev.type == E.EV_KEY and ev.code in self.vol_keys:
                        self._volume(ev.code, ev.value)
                        continue
                    copy.write_event(ev)
            except BlockingIOError:
                pass
            except OSError:
                self._ungrab(path)

    def _read_device(self, path):
        """Read and handle everything a device sent."""
        d = self.devices.get(path)
        if not d:
            return
        dirty = False
        d.last_event = time.monotonic()
        became_live = False
        resync = False
        try:
            for ev in read_events(d.dev):
                if ev.type == E.EV_SYN and ev.code == E.SYN_DROPPED:
                    d.dropping = True  # events were lost: skip to the next report, then read the state
                    continue
                if d.dropping:
                    if ev.type == E.EV_SYN and ev.code == E.SYN_REPORT:
                        d.dropping, resync = False, True
                    continue
                if not d.live and ev.type in (E.EV_KEY, E.EV_ABS):
                    d.live = became_live = True
                dirty |= self._handle(d, ev)
                if dirty and ev.type == E.EV_SYN and ev.code == E.SYN_REPORT:
                    # One frame at a time: a press and its release can arrive in one read
                    # (xpadneo sends the Xbox button that way), and must not cancel out.
                    self._recompute()
                    dirty = False
            if d.stalled and d.kind == "pad":
                d.stalled, resync = False, True  # its own events prove the link is back
            if resync and d.kind == "pad":
                self._resync(d)
                dirty = True
        except BlockingIOError:
            pass
        except OSError:
            became_live = False
            # Unplugged / Bluetooth dropped. Release whatever it held.
            kind = d.kind
            self._drop(path)
            if kind != "remote":
                self._publish_pads()
            dirty = True
        except Exception as e:  # a bug here must not stop controller input for good
            self.error = f"read: {e!r}"
        if became_live:
            self._publish_pads()
        if dirty:
            self._recompute()

    def run(self):
        if not self.available:
            return
        self.gsel = selectors.DefaultSelector()
        last_scan = 0
        while True:
            if self.paused:
                # A game is streaming. Controllers stay open but only watched:
                # never grabbed, so Moonlight gets every event; presses only go
                # to on_stream_press and the idle timer. Keyboards, the TV
                # remote and media keys are let go (volume keys are grabbed
                # separately and passed on).
                for path, d in list(self.devices.items()):
                    if d.kind != "pad":
                        self._drop(path, quiet=True)
                now = time.monotonic()
                if now - last_scan > 1.0:
                    try:
                        self._scan(pads_only=True)
                        self._grab_scan()
                        self._link_scan()
                    except Exception as e:
                        self.error = f"grab: {e}"
                    last_scan = now
                try:
                    # Links are read at least every 20 ms: their buffers hold well over that.
                    self._grab_pump(0.02 if (self.links or self.devices) else 0.25)
                    for key, _ in self.sel.select(timeout=0):
                        self._read_device(key.data)
                    self._link_tick()
                except Exception as e:
                    self.error = f"grab: {e!r}"
                continue
            if self.grabs or self.grab_skip:
                self._release_grabs()
                last_scan = 0
            now = time.monotonic()
            if now - last_scan > 1.0:
                try:
                    self._scan()
                    self._link_scan()
                except Exception as e:  # never let a weird device kill the bridge
                    self.error = f"scan: {e}"
                last_scan = now
            if not self.devices:
                time.sleep(0.02 if self.links else 1.0)
                self._link_tick()
                continue
            for key, _ in self.sel.select(timeout=0.02 if self.links else 1.0):
                self._read_device(key.data)
            try:
                if self._link_tick():
                    self._recompute()
            except Exception as e:
                self.error = f"link: {e!r}"
