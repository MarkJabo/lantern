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
"""

import glob
import os
import selectors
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
        self.last_event = time.monotonic()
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
        return {b for _, b in self.held}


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
        self.grabs = {}        # path -> (device, uinput copy), during a game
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
                 "battery": d.battery(), "quiet_s": round(now - d.last_event, 1), "live": d.live}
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
            self.log("input: " + ("releasing controllers for the stream" if paused else "taking controllers back"))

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

    def _scan(self):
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
                if not kind:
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
            now = set()
            for d in self.devices.values():
                now |= d.buttons()
        for b in BUTTONS:
            if (b in now) != (b in self.state):
                down = b in now
                if self.gate is None or self.gate(b, down):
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
        self._activity("keyboard")
        if self.on_volume:
            try:
                self.on_volume(key, value == 2)
            except Exception as e:
                self.log(f"input: volume: {e!r}")

    def _handle(self, d, ev):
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
                    self._activity("keyboard")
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
            else:
                d.held.discard(key)
            return True
        if ev.type == E.EV_ABS and d.kind == "pad":
            if ev.code in (E.ABS_HAT0X, E.ABS_HAT0Y):
                neg, pos = ("left", "right") if ev.code == E.ABS_HAT0X else ("up", "down")
                d.held -= {("hat", neg), ("hat", pos)}
                if ev.value:
                    d.held.add(("hat", neg if ev.value < 0 else pos))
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
                    self.last_family = d.family
                    self._activity("pad")
                return d.held != before
        return False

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
                for ev in dev.read():
                    if ev.type == E.EV_KEY and ev.code in self.vol_keys:
                        self._volume(ev.code, ev.value)
                        continue
                    copy.write_event(ev)
            except BlockingIOError:
                pass
            except OSError:
                self._ungrab(path)

    def run(self):
        if not self.available:
            return
        self.gsel = selectors.DefaultSelector()
        last_scan = 0
        while True:
            if self.paused:
                if self.devices:
                    for path in list(self.devices):
                        self._drop(path, quiet=True)
                    self.ignored.clear()
                    self.state = set()
                now = time.monotonic()
                if now - last_scan > 1.0:
                    try:
                        self._grab_scan()
                    except Exception as e:
                        self.error = f"grab: {e}"
                    last_scan = now
                try:
                    self._grab_pump(0.25)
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
                except Exception as e:  # never let a weird device kill the bridge
                    self.error = f"scan: {e}"
                last_scan = now
            if not self.devices:
                time.sleep(1.0)
                continue
            for key, _ in self.sel.select(timeout=1.0):
                path = key.data
                d = self.devices.get(path)
                if not d:
                    continue
                dirty = False
                d.last_event = time.monotonic()
                became_live = False
                try:
                    for ev in d.dev.read():
                        if not d.live and ev.type in (E.EV_KEY, E.EV_ABS):
                            d.live = became_live = True
                        dirty |= self._handle(d, ev)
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
