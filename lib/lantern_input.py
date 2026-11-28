"""
Gamepad input bridge.

Chromium's Gamepad API inside cage loses controllers that disconnect and
reconnect, so the API reads /dev/input/event* itself (python3-evdev) and
streams normalized button events to the UI over Server-Sent Events:

    up down left right a b lb rb start

Each event is a transition of the combined state of every connected pad
(press on one pad, release on another is handled correctly), so the UI
does key-repeat itself and a press never fires twice.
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

BUTTONS = ("up", "down", "left", "right", "a", "b", "lb", "rb", "start")
STICK_ON, STICK_OFF = 0.55, 0.35  # hysteresis so a resting stick doesn't chatter
SKIP_NAMES = ("touchpad", "motion sensors", "consumer control", "system control")


def _key_map():
    return {
        E.BTN_SOUTH: "a", E.BTN_EAST: "b", E.BTN_TL: "lb", E.BTN_TR: "rb", E.BTN_START: "start",
        E.BTN_DPAD_UP: "up", E.BTN_DPAD_DOWN: "down", E.BTN_DPAD_LEFT: "left", E.BTN_DPAD_RIGHT: "right",
    }


class Pad:
    def __init__(self, dev, ident):
        self.dev = dev
        self.ident = ident
        self.name = dev.name
        self.uniq = (dev.uniq or "").upper()
        self.bluetooth = dev.info.bustype == 0x05
        self.held = set()  # (source, button)
        self.axes = {}
        for code in (E.ABS_X, E.ABS_Y):
            try:
                info = dev.absinfo(code)
                self.axes[code] = ((info.min + info.max) / 2, max(1, (info.max - info.min) / 2))
            except Exception:
                pass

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
        self.pads = {}       # path -> Pad
        self.ignored = {}    # path -> ident, for devices that aren't gamepads
        self.state = set()   # combined buttons currently held
        self.lock = threading.Lock()
        self.sel = selectors.DefaultSelector()
        if self.available:
            self.keymap = _key_map()

    # ------------------------------------------------------------ public
    def start(self):
        self.thread.start()

    def status(self):
        with self.lock:
            return {"available": self.available, "error": self.error,
                    "pads": [{"name": p.name, "mac": p.uniq, "bluetooth": p.bluetooth} for p in self.pads.values()]}

    def has_pad(self, mac):
        mac = mac.upper()
        with self.lock:
            return any(p.uniq == mac for p in self.pads.values())

    # ------------------------------------------------------------ internals
    @staticmethod
    def _node_id(path):
        try:
            st = os.stat(path)
            return (st.st_ino, st.st_rdev)
        except OSError:
            return None

    def _is_gamepad(self, dev):
        if any(s in dev.name.lower() for s in SKIP_NAMES):
            return False
        keys = set(dev.capabilities().get(E.EV_KEY, []))
        return E.BTN_SOUTH in keys or E.BTN_GAMEPAD in keys

    def _scan(self):
        paths = set(glob.glob("/dev/input/event*"))
        changed = False
        for path in list(self.pads):
            if path not in paths or self._node_id(path) != self.pads[path].ident:
                self._drop(path)
                changed = True
        for path in list(self.ignored):
            if path not in paths or self._node_id(path) != self.ignored[path]:
                del self.ignored[path]
        for path in sorted(paths):
            if path in self.pads or path in self.ignored:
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
                if not self._is_gamepad(dev):
                    dev.close()
                    self.ignored[path] = ident
                    continue
                pad = Pad(dev, ident)
            except OSError:
                dev.close()
                continue
            with self.lock:
                self.pads[path] = pad
            self.sel.register(dev.fd, selectors.EVENT_READ, path)
            changed = True
        if changed:
            self._publish_pads()
            self._recompute()

    def _drop(self, path):
        with self.lock:
            pad = self.pads.pop(path, None)
        if not pad:
            return
        try:
            self.sel.unregister(pad.dev.fd)
        except Exception:
            pass
        try:
            pad.dev.close()
        except Exception:
            pass

    def _publish_pads(self):
        self.hub.publish("pads", self.status())

    def _recompute(self):
        with self.lock:
            now = set()
            for p in self.pads.values():
                now |= p.buttons()
        for b in BUTTONS:
            if (b in now) != (b in self.state):
                self.hub.publish("input", {"b": b, "down": b in now, "t": time.time()})
        self.state = now

    def _handle(self, pad, ev):
        if ev.type == E.EV_KEY:
            b = self.keymap.get(ev.code)
            if not b or ev.value == 2:  # 2 = kernel autorepeat; the UI does its own
                return False
            key = ("key", b)
            if ev.value:
                pad.held.add(key)
            else:
                pad.held.discard(key)
            return True
        if ev.type == E.EV_ABS:
            if ev.code == E.ABS_HAT0X:
                pad.held -= {("hat", "left"), ("hat", "right")}
                if ev.value < 0:
                    pad.held.add(("hat", "left"))
                elif ev.value > 0:
                    pad.held.add(("hat", "right"))
                return True
            if ev.code == E.ABS_HAT0Y:
                pad.held -= {("hat", "up"), ("hat", "down")}
                if ev.value < 0:
                    pad.held.add(("hat", "up"))
                elif ev.value > 0:
                    pad.held.add(("hat", "down"))
                return True
            if ev.code in pad.axes:
                center, half = pad.axes[ev.code]
                v = (ev.value - center) / half
                neg, pos = ("left", "right") if ev.code == E.ABS_X else ("up", "down")
                before = set(pad.held)
                for name, sign in ((neg, -1), (pos, 1)):
                    k = ("stick", name)
                    if v * sign > STICK_ON:
                        pad.held.add(k)
                    elif v * sign < STICK_OFF:
                        pad.held.discard(k)
                return pad.held != before
        return False

    def run(self):
        if not self.available:
            return
        last_scan = 0
        while True:
            now = time.monotonic()
            if now - last_scan > 1.0:
                try:
                    self._scan()
                except Exception as e:  # never let a weird device kill the bridge
                    self.error = f"scan: {e}"
                last_scan = now
            if not self.pads:
                time.sleep(1.0)
                continue
            for key, _ in self.sel.select(timeout=1.0):
                path = key.data
                pad = self.pads.get(path)
                if not pad:
                    continue
                dirty = False
                try:
                    for ev in pad.dev.read():
                        dirty |= self._handle(pad, ev)
                except BlockingIOError:
                    pass
                except OSError:
                    # Unplugged / Bluetooth dropped. Release whatever it held.
                    self._drop(path)
                    self._publish_pads()
                    dirty = True
                except Exception as e:  # a bug here must not stop controller input for good
                    self.error = f"read: {e!r}"
                if dirty:
                    self._recompute()
