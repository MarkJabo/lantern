"""
Bluetooth for Lantern, over BlueZ's D-Bus API (python3-dbus + GLib).

Why D-Bus instead of shelling out to bluetoothctl:
  * A pairing agent has to stay registered. A one-off `bluetoothctl` agent
    disappears the moment that process exits, which is what made pairing and
    re-pairing flaky.
  * Signals tell us the instant a controller connects or drops, so the UI
    can say "DualSense disconnected" right away.
  * Real error names (AuthenticationFailed, Page Timeout, ...) instead of
    scraping text.

All D-Bus traffic runs on one GLib main-loop thread. HTTP threads hand work
to it with GLib.idle_add and wait for the async reply, so a slow Pair() can
never block the agent callbacks it depends on.
"""

import re
import subprocess
import threading
import time

PRIV = "/usr/local/lib/lantern/lantern-priv"

try:
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib
except Exception:  # not installed, or a dev PC
    dbus = None

MAC_RE = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}")
CONTROLLER_HINTS = ("controller", "dualsense", "dualshock", "xbox", "gamepad", "joy-con",
                    "pro controller", "8bitdo", "stadia", "joystick")
BLUEZ = "org.bluez"
AGENT_PATH = "/lantern/agent"
DEVICE = "org.bluez.Device1"
ADAPTER = "org.bluez.Adapter1"
PROPS = "org.freedesktop.DBus.Properties"

FRIENDLY_ERRORS = {
    "AuthenticationFailed": "The controller refused to pair. Put it back in pairing mode and try again.",
    "AuthenticationRejected": "The controller refused to pair. Put it back in pairing mode and try again.",
    "AuthenticationCanceled": "Pairing was cancelled by the controller. Put it in pairing mode and try again.",
    "AuthenticationTimeout": "The controller didn't answer in time. Put it in pairing mode and try again.",
    "ConnectionAttemptFailed": "Couldn't reach the controller. It may have left pairing mode.",
    "InProgress": "Bluetooth is busy with another request. Wait a moment and try again.",
    "NotReady": "Bluetooth isn't ready. Try again in a few seconds.",
    "DoesNotExist": "The controller went away. Put it in pairing mode and scan again.",
}


def is_gamepad(icon=None, klass=None, appearance=None):
    """Strict test, used for automatic pairing: only what the device itself
    declares counts, never its name."""
    if icon == "input-gaming":
        return True
    if klass is not None and (int(klass) >> 8) & 0x1F == 0x05 and (int(klass) >> 2) & 0x0F in (1, 2):
        return True  # Class of Device: major Peripheral, minor joystick / gamepad (e.g. 0x002508)
    return appearance is not None and int(appearance) in (0x03C3, 0x03C4)  # BLE: joystick / gamepad


RECENTLY_PAIRED = 600   # s: a controller we knew this recently is reconnecting, not asking to pair
PAIRING_MODE_MIN = 2    # s: heard twice, at least this far apart = really in pairing mode
SEEN_WINDOW = 45        # s: ... the second time within this long of the last. Over classic
                        # Bluetooth, BlueZ reports a device once per inquiry cycle (~10 s),
                        # so a short scan sees it once; the next scan (or a brief extension
                        # of this one, see autopair_loop) confirms it.


SETTLE_S = 20           # s: no discovery this soon after a controller connects (its driver
                        # asks the controller for reports while starting; discovery takes
                        # most of the radio's time and makes those requests time out)
HEAL_BACKOFF = (30, 120, 600)  # s between automatic driver restarts for one connection;
                               # after the last one Lantern stops until it reconnects
STEP_LIMIT = 20         # s: no single pairing step may take longer than this


def heal_wait(attempts):
    """Seconds to wait before automatic driver restart number attempts+1, or
    None when Lantern has tried enough for this connection."""
    if attempts == 0:
        return 0
    if attempts > len(HEAL_BACKOFF):
        return None
    return HEAL_BACKOFF[attempts - 1]


def controllers_settling(connected, now):
    """connected: [(connected_at, has_pad)] for connected controllers. True while
    any of them is still starting (connected recently, or connected without a
    working gamepad device): discovery must stay off then."""
    return any(now - since < SETTLE_S or not has_pad for since, has_pad in connected)


def hid_device_exists(mac, sys_root="/sys"):
    """True if the kernel has a HID device for this Bluetooth address (with or
    without a driver). If it has none, the input channel never opened, and
    restarting drivers can't help."""
    from pathlib import Path
    want = mac.lower()
    for d in Path(sys_root, "bus/hid/devices").glob("*"):
        try:
            for line in (d / "uevent").read_text().splitlines():
                if line.startswith("HID_UNIQ=") and line.split("=", 1)[1].strip().lower() == want:
                    return True
        except OSError:
            continue
    return False


class PairError(Exception):
    """A pairing failure with the real reason and one clear next step."""

    def __init__(self, reason, next_step):
        super().__init__(f"{reason} {next_step}")


def note_seen(seen, mac, now):
    """Record that a device was heard advertising. seen: mac -> [first, last, count]."""
    s = seen.get(mac)
    if not s or now - s[1] > SEEN_WINDOW:
        seen[mac] = [now, now, 1]
    else:
        s[1], s[2] = now, s[2] + 1


STALE_S = 120  # an unpaired device not heard for this long is gone


def choose_adapter(paths, bus_of, prefer, usb_failed=None):
    """Which BlueZ adapter to use: (path, why).

    paths: BlueZ adapter object paths (/org/bluez/hci0, ...)
    bus_of: path -> "usb" | "uart" | "other"
    prefer: "usb" or "builtin"
    usb_failed: paths of USB adapters that wouldn't power on

    The USB adapter is only used once it's there and working; otherwise the
    built-in radio, so a missing or broken adapter never leaves Lantern with no
    Bluetooth."""
    usb_failed = usb_failed or set()
    paths = sorted(paths)
    builtin = [p for p in paths if bus_of(p) != "usb"]
    usb = [p for p in paths if bus_of(p) == "usb"]
    if prefer == "usb":
        good = [p for p in usb if p not in usb_failed]
        if good:
            return good[0], "the USB adapter"
        why = "the USB adapter wouldn't start" if usb else "the USB adapter isn't plugged in"
        return (builtin[0] if builtin else (usb[0] if usb else None)), f"built-in Bluetooth ({why})"
    if builtin:
        return builtin[0], "built-in Bluetooth"
    return (usb[0] if usb else None), "the USB adapter (no built-in Bluetooth)"


def dedupe_devices(devs, now, user_scanning=False):
    """One entry per physical device.

    Bluetooth LE controllers (Xbox) advertise under private addresses that
    change every few minutes, and BlueZ makes a new device entry for each one
    it hears, all with the same name. Paired, trusted and connected devices
    are always kept (BlueZ resolves a paired device's private addresses to
    its one identity). Unpaired private-address entries named like a paired
    device are that device advertising: hidden, except during a Scan the user
    started, where they could be a second controller of the same kind, and
    even then only the most recently heard one per name. Unpaired entries not
    heard for STALE_S are dropped."""
    keep = [d for d in devs if d["paired"] or d["trusted"] or d["connected"]]
    paired_names = {d["name"] for d in keep}
    loose = {}
    for d in devs:
        if d in keep:
            continue
        if now - d.get("last_seen", 0) > STALE_S:
            continue
        private = d.get("addr_type") == "random"
        if private and d["name"] in paired_names and not user_scanning:
            continue
        best = loose.get(d["name"])
        if best is None or d.get("last_seen", 0) > best.get("last_seen", 0):
            loose[d["name"]] = d
    return keep + list(loose.values())


def stale_private_entries(devs, now):
    """MACs of unpaired private-address entries BlueZ can forget: never paired,
    trusted or connected, and not heard for STALE_S."""
    return [d["mac"] for d in devs
            if d.get("addr_type") == "random" and not (d["paired"] or d["trusted"] or d["connected"])
            and now - d.get("last_seen", 0) > STALE_S]


def offer_candidate(dev, seen, now, recently_paired):
    """Should Lantern offer (or auto-pair) this BlueZ device?

    Only a gamepad that's genuinely asking to pair: not one BlueZ already
    knows as paired, bonded, trusted or connected; not a controller we had
    paired a few minutes ago that's just reconnecting; and heard advertising
    steadily, not in one brief blip."""
    mac = str(dev.get("Address", ""))
    if not mac:
        return False
    if any(dev.get(k) for k in ("Paired", "Bonded", "Trusted", "Connected")):
        return False
    if now - recently_paired.get(mac, 0) < RECENTLY_PAIRED:
        return False
    s = seen.get(mac)
    if not s or now - s[1] > SEEN_WINDOW or s[2] < 2 or s[1] - s[0] < PAIRING_MODE_MIN:
        return False
    return is_gamepad(dev.get("Icon"), dev.get("Class"), dev.get("Appearance"))


def scan_schedule(screen, asleep, has_paired_controller, pads, someone_connected, watching):
    """When background discovery may run, how often, and what it does.

    Discovery shares the Pi's radio with connected controllers. Measured on a
    Pi 5 with a DualSense: while discovering, its reports drop from ~88/s to
    ~15/s and the median gap grows from 6 ms to 66 ms. So:
      screen != "launcher" (a game is streaming)  -> never, not even a user's scan
      asleep with a controller paired             -> never
      no controller connected                     -> often (10/25 s auto-pair, 8/24 s offer)
      a controller connected                      -> no background scans, not even on the
                                                     Controllers page (a scan there caused the
                                                     very dropouts the page counts); Scan works
    Returns (allowed, mode, duty). allowed=False stops every scan; duty=None
    means no background scans but leaves a user's Scan alone. mode "auto"
    pairs by itself, "offer" only offers (a controller or keyboard is connected)."""
    if screen != "launcher":
        return False, None, None
    if asleep and has_paired_controller:
        return False, None, None
    mode = "offer" if someone_connected else "auto"
    if pads == 0:
        return True, mode, (10, 25) if mode == "auto" else (8, 24)
    return True, mode, None


def offer_payload(mac, name, pads_connected):
    """The "wants to connect" event. `press` names the shortcut button only
    when there's a connected controller to press it on; with just a keyboard
    or remote the card says "choose Pair" instead."""
    return {"mac": mac, "name": name, "press": "select" if pads_connected else None}


def is_controller(name, icon=None, klass=None, appearance=None):
    """Looser test for labelling the device list."""
    if is_gamepad(icon, klass, appearance):
        return True
    return any(h in (name or "").lower() for h in CONTROLLER_HINTS)


def friendly(err):
    if dbus is not None and isinstance(err, dbus.exceptions.DBusException):
        name = (err.get_dbus_name() or "").rsplit(".", 1)[-1]
        msg = err.get_dbus_message() or ""
        if "page timeout" in msg.lower() or "host is down" in msg.lower():
            return "Couldn't reach the controller. Make sure it's on and in pairing mode."
        return FRIENDLY_ERRORS.get(name) or f"{name}: {msg}".strip(": ") or "Bluetooth error"
    return str(err) or "Bluetooth error"


class PairJob:
    def __init__(self):
        self.mac = None
        self.name = None
        self.state = "idle"     # idle | running | paired | failed
        self.step = ""
        self.message = ""
        self.started = 0
        self.auto = False       # started by automatic pairing, not by the user

    def as_dict(self):
        return {"mac": self.mac, "name": self.name, "state": self.state, "step": self.step,
                "message": self.message, "auto": self.auto}


# ====================================================================== D-Bus
if dbus is not None:
    class Agent(dbus.service.Object):
        """NoInputNoOutput agent. Only says yes to the device we're pairing,
        or to devices the user already trusts, never to random strangers."""

        def __init__(self, bus, owner):
            super().__init__(bus, AGENT_PATH)
            self.owner = owner

        def _allowed(self, device):
            return self.owner.agent_allows(str(device))

        def _reject(self):
            raise dbus.exceptions.DBusException("org.bluez.Error.Rejected", "Not pairing this device")

        @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
        def Release(self):
            pass

        @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s")
        def RequestPinCode(self, device):
            if not self._allowed(device):
                self._reject()
            return "0000"

        @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u")
        def RequestPasskey(self, device):
            if not self._allowed(device):
                self._reject()
            return dbus.UInt32(0)

        @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
        def DisplayPasskey(self, device, passkey, entered):
            pass

        @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
        def DisplayPinCode(self, device, pincode):
            pass

        @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
        def RequestConfirmation(self, device, passkey):
            if not self._allowed(device):
                self._reject()

        @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
        def RequestAuthorization(self, device):
            if not self._allowed(device):
                self._reject()

        @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
        def AuthorizeService(self, device, uuid):
            if not self._allowed(device):
                self._reject()

        @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
        def Cancel(self):
            pass


class BlueZ:
    """Persistent BlueZ client. Use start(); check .ok before relying on it."""

    def __init__(self, hub, input_bridge=None, log=print):
        self.hub = hub
        self.input = input_bridge
        self.log = log
        self.ok = False
        self.error = None
        self.objects = {}           # path -> {iface: {prop: value}}
        self.lock = threading.Lock()
        self.adapter = None
        self.scan_until = 0
        self.scan_timer = None
        self.pairing_path = None
        self.job = PairJob()
        self.job_lock = threading.Lock()
        # Automatic pairing (see autopair_loop)
        self.policy = None          # () -> (allowed: bool, mode: "auto" | "offer")
        self.seen = {}              # mac -> [first, last, count] heard while discovering
        self.prefer = "builtin"     # "usb": use a USB adapter when one is working
        self.adapter_why = ""
        self.unblock = None         # ("hci1") -> result: clears a leftover rfkill block before power-on
        self.started_at = time.time()  # devices never heard since then count as last seen now
        self.recently_paired = {}   # mac -> last time BlueZ had it paired or connected
        self.fails = {}             # mac -> consecutive failed automatic pairings
        self.offered = {}           # mac -> time we last offered it to the user
        self.declined = {}          # mac -> time the user said "not now"
        self.user_scan_until = 0
        self.bg_mode = None
        self.heal_tries = {}        # mac -> automatic driver restarts this connection
        self.heal_next = {}         # mac -> earliest time for the next one
        self.healing_now = set()    # macs with a restart in progress
        self.heal_lock = threading.Lock()
        self.connected_at = {}      # mac -> when this controller connected
        self.pad_missing = {}       # mac -> since when it's been connected without a gamepad device
        self.needs_repair = set()   # macs whose input channel never opens (BlueZ lacks their HID record)
        self.confirming = {}        # mac -> when we last extended a scan to confirm it
        self.radio_hint = None      # () -> advice about radio interference, or None
        self.settling_logged = False

    # ------------------------------------------------------------ setup
    def start(self):
        if dbus is None:
            self.error = "python3-dbus / python3-gi not available"
            return False
        try:
            dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
            self.bus = dbus.SystemBus()
            self.agent = Agent(self.bus, self)
        except Exception as e:
            self.error = f"D-Bus: {e}"
            return False
        b = self.bus
        b.add_signal_receiver(self._on_props, dbus_interface=PROPS, signal_name="PropertiesChanged",
                              bus_name=BLUEZ, path_keyword="path")
        b.add_signal_receiver(self._on_added, dbus_interface="org.freedesktop.DBus.ObjectManager",
                              signal_name="InterfacesAdded", bus_name=BLUEZ)
        b.add_signal_receiver(self._on_removed, dbus_interface="org.freedesktop.DBus.ObjectManager",
                              signal_name="InterfacesRemoved", bus_name=BLUEZ)
        b.add_signal_receiver(self._on_owner, dbus_interface="org.freedesktop.DBus",
                              signal_name="NameOwnerChanged", arg0=BLUEZ)
        self.loop = GLib.MainLoop()
        threading.Thread(target=self.loop.run, daemon=True, name="bluez-loop").start()
        self.ok = True
        GLib.idle_add(self._bootstrap)
        threading.Thread(target=self.autopair_loop, daemon=True, name="bt-autopair").start()
        return True

    def _bootstrap(self):
        """(Re)load everything from bluetoothd. Runs on the loop thread."""
        try:
            om = dbus.Interface(self.bus.get_object(BLUEZ, "/"), "org.freedesktop.DBus.ObjectManager")
            objs = om.GetManagedObjects(timeout=10)
        except Exception as e:
            self.error = f"bluetoothd not reachable: {friendly(e)}"
            self.log(f"bluetooth: {self.error}")
            return False
        with self.lock:
            self.objects = {str(p): {str(i): dict(v) for i, v in ifs.items()} for p, ifs in objs.items()}
        if not self._select_adapter():
            self.error = "No Bluetooth adapter found"
            return False
        self.error = None
        for d in [dict(ifs[DEVICE]) for ifs in self.objects.values() if DEVICE in ifs]:
            if d.get("Address") and any(d.get(k) for k in ("Paired", "Trusted", "Connected")):
                self.recently_paired[str(d["Address"])] = time.time()
            ctl = is_controller(str(d.get("Name", "")), d.get("Icon"), d.get("Class"), d.get("Appearance"))
            if ctl and (d.get("Paired") or d.get("Bonded")) and not d.get("Trusted"):
                threading.Thread(target=self._trust, args=(str(d["Address"]), "it was paired but not trusted"),
                                 daemon=True).start()
            if d.get("Connected") and ctl:
                self.connected_at.setdefault(str(d["Address"]), time.time())
                threading.Thread(target=self._heal_input, args=(str(d["Address"]), 12),
                                 kwargs={"reason": "was connected when Lantern started"}, daemon=True).start()
        try:
            mgr = dbus.Interface(self.bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.AgentManager1")
            try:
                mgr.UnregisterAgent(AGENT_PATH, timeout=5)
            except Exception:
                pass
            mgr.RegisterAgent(AGENT_PATH, "NoInputNoOutput", timeout=5)
            mgr.RequestDefaultAgent(AGENT_PATH, timeout=5)
            self.log("bluetooth: agent registered (NoInputNoOutput)")
        except Exception as e:
            self.error = f"Couldn't register pairing agent: {friendly(e)}"
            self.log(f"bluetooth: {self.error}")
        return False

    # ------------------------------------------------------------ which adapter
    def _bus_of(self, path):
        try:
            import lantern_hci
            name = str(path).rsplit("/", 1)[-1]
            for a in lantern_hci.adapters():
                if a["name"] == name:
                    return a["bus"]
        except Exception:
            pass
        return "other"

    def _set_powered(self, path, on):
        if on and self.unblock:
            try:
                if self.unblock(path.rsplit("/", 1)[-1]) == "unblocked":
                    time.sleep(0.5)  # bluetoothd picks up the rfkill change
            except Exception as e:
                self.log(f"bluetooth: couldn't clear the rfkill block on {path.rsplit('/', 1)[-1]}: {e}")
        try:
            self.bus.get_object(BLUEZ, path).Set(ADAPTER, "Powered", dbus.Boolean(on), dbus_interface=PROPS,
                                                 timeout=8)
            return True
        except Exception as e:
            self.log(f"bluetooth: couldn't power {'on' if on else 'off'} {path.rsplit('/', 1)[-1]}: {friendly(e)}")
            return False

    def _select_adapter(self):
        """Pick the adapter (see choose_adapter), power it on and the others off.
        Runs on the loop thread, at start and whenever an adapter comes or goes."""
        with self.lock:
            paths = [p for p, ifs in self.objects.items() if ADAPTER in ifs]
        failed = set()
        while True:
            path, why = choose_adapter(paths, self._bus_of, self.prefer, failed)
            if not path:
                self.adapter, self.adapter_why = None, "no Bluetooth adapter"
                return False
            if self._set_powered(path, True) or self.objects.get(path, {}).get(ADAPTER, {}).get("Powered"):
                break
            if self._bus_of(path) == "usb" and path not in failed:
                failed.add(path)  # it didn't start: fall back to the built-in radio
                continue
            break
        if path != self.adapter:
            self.log(f"bluetooth: using {path.rsplit('/', 1)[-1]}: {why}")
        self.adapter, self.adapter_why = path, why
        for other in paths:
            if other != path and self.objects.get(other, {}).get(ADAPTER, {}).get("Powered"):
                self._set_powered(other, False)  # one radio at a time: controllers know one address
        return True

    def _reselect(self):
        """GLib callback: choose the adapter again and tell the UI. Runs once."""
        self._select_adapter()
        self.hub.publish("bt", {"event": "changed"})
        return False

    def set_preference(self, prefer):
        """"usb" or "builtin"; takes effect right away, no restart."""
        self.prefer = prefer
        if self.ok:
            GLib.idle_add(self._reselect)

    def _on_owner(self, name, old, new):
        if new:  # bluetoothd (re)started; our agent registration died with it
            self.log("bluetooth: bluetoothd restarted, re-registering")
            GLib.timeout_add(500, self._bootstrap)
        else:
            with self.lock:
                self.objects = {}

    # ------------------------------------------------------------ signals (loop thread)
    def _on_added(self, path, ifaces):
        with self.lock:
            entry = self.objects.setdefault(str(path), {})
            for i, props in ifaces.items():
                entry[str(i)] = dict(props)
        if ADAPTER in [str(i) for i in ifaces]:
            self.log(f"bluetooth: adapter {str(path).rsplit('/', 1)[-1]} appeared")
            GLib.timeout_add(1500, self._reselect)  # give a new USB adapter's firmware a moment
        if DEVICE in ifaces:
            mac = str(ifaces[DEVICE].get("Address", ""))
            if self.scanning() and "RSSI" in ifaces[DEVICE]:
                note_seen(self.seen, mac, time.time())
            self.hub.publish("bt", {"event": "found", "mac": mac})

    def _on_removed(self, path, ifaces):
        with self.lock:
            entry = self.objects.get(str(path))
            if entry is not None:
                for i in ifaces:
                    entry.pop(str(i), None)
                if not entry:
                    self.objects.pop(str(path), None)
        if ADAPTER in [str(i) for i in ifaces]:
            self.log(f"bluetooth: adapter {str(path).rsplit('/', 1)[-1]} went away")
            if str(path) == self.adapter:
                self.adapter = None
            GLib.idle_add(self._reselect)
        if DEVICE in [str(i) for i in ifaces]:
            self.hub.publish("bt", {"event": "removed"})

    def _on_props(self, iface, changed, invalidated, path=None):
        iface, path = str(iface), str(path)
        with self.lock:
            entry = self.objects.setdefault(path, {}).setdefault(iface, {})
            before = dict(entry)
            entry.update({str(k): v for k, v in changed.items()})
            for k in invalidated:
                entry.pop(str(k), None)
            dev = dict(self.objects.get(path, {}).get(DEVICE, {}))
        if iface == DEVICE and "RSSI" in changed and dev.get("Address"):
            note_seen(self.seen, str(dev["Address"]), time.time())  # heard it advertising just now
        if iface == DEVICE and dev.get("Address") and any(dev.get(k) for k in ("Paired", "Trusted", "Connected")):
            mac = str(dev["Address"])
            self.recently_paired[mac] = time.time()
            if mac in self.offered:  # it got paired some other way: take the card down
                self.offered.pop(mac, None)
                self.hub.publish("pairoffer_withdrawn", {"mac": mac})
        if iface == DEVICE and "Connected" in changed and bool(before.get("Connected")) != bool(changed["Connected"]):
            name = str(dev.get("Alias") or dev.get("Name") or dev.get("Address") or "Device")
            ctl = is_controller(name, dev.get("Icon"), dev.get("Class"), dev.get("Appearance"))
            self.hub.publish("bt", {"event": "connected" if changed["Connected"] else "disconnected",
                                    "mac": str(dev.get("Address", "")), "name": name, "controller": ctl})
            mac = str(dev.get("Address", ""))
            if changed["Connected"] and ctl and mac:
                self.connected_at[mac] = time.time()
                self.heal_tries.pop(mac, None)
                self.heal_next.pop(mac, None)
                if self.job.state != "running" or self.job.mac != mac:
                    threading.Thread(target=self._heal_input, args=(mac, 10),
                                     kwargs={"reason": "just connected"}, daemon=True).start()
            elif not changed["Connected"] and mac:
                self.connected_at.pop(mac, None)
                self.heal_tries.pop(mac, None)
                self.heal_next.pop(mac, None)
        elif iface == ADAPTER and "Discovering" in changed:
            self.hub.publish("bt", {"event": "scan", "scanning": bool(changed["Discovering"])})
        elif iface in (DEVICE, "org.bluez.Battery1"):
            self.hub.publish("bt", {"event": "changed"})

    # ------------------------------------------------------------ agent policy
    def agent_allows(self, device_path):
        """Called on the loop thread for every agent request."""
        if device_path == self.pairing_path:
            return True
        with self.lock:
            dev = self.objects.get(device_path, {}).get(DEVICE, {})
        if dev.get("Trusted"):
            return True
        if dev.get("Paired") or dev.get("Bonded"):
            # Bonded means a pairing completed, which takes pairing mode on
            # the controller: not a stranger. (A Pair() that timed out on our
            # side can still finish bonding; refusing it here left a
            # "connected" controller whose input never opened.)
            mac = str(dev.get("Address", ""))
            if mac:
                threading.Thread(target=self._trust, args=(mac, "it reconnected paired but not trusted"),
                                 daemon=True).start()
            return True
        return False

    def _trust(self, mac, why):
        try:
            if not self._dev(mac).get("Trusted"):
                self._set(self._dev_path(mac), DEVICE, "Trusted", dbus.Boolean(True))
                self.log(f"bluetooth: trusting {mac}: {why}")
        except Exception as e:
            self.log(f"bluetooth: couldn't trust {mac}: {friendly(e)}")

    # ------------------------------------------------------------ controllers starting up
    def _connected_controllers(self):
        """[(mac, name, connected_at, has_pad)] for connected controllers."""
        with self.lock:
            items = [dict(ifs[DEVICE]) for ifs in self.objects.values() if DEVICE in ifs]
        out, now = [], time.time()
        have_input = bool(self.input and self.input.available)
        for d in items:
            if not d.get("Connected"):
                continue
            name = str(d.get("Alias") or d.get("Name") or "")
            if not is_controller(name, d.get("Icon"), d.get("Class"), d.get("Appearance")):
                continue
            mac = str(d.get("Address", ""))
            since = self.connected_at.setdefault(mac, now)
            out.append((mac, name, since, self.input.has_pad(mac) if have_input else True))
        return out

    def settling(self):
        if getattr(self.input, "paused", False):
            return False  # a game has the controllers; the stream policy already stops discovery
        # A controller Lantern has given up repairing doesn't hold discovery off forever.
        return controllers_settling([(since, has_pad or heal_wait(self.heal_tries.get(mac, 0)) is None)
                                     for mac, _, since, has_pad in self._connected_controllers()], time.time())

    # ------------------------------------------------------------ calls from HTTP threads
    def _call(self, path, iface, method, *args, timeout=25, signature=None):
        done = threading.Event()
        res = {}

        def ok(*r):
            res["ok"] = r
            done.set()

        def err(e):
            res["err"] = e
            done.set()

        def go():
            try:
                obj = self.bus.get_object(BLUEZ, path, introspect=False)
                kw = {"signature": signature} if signature else {}
                getattr(obj, method)(*args, dbus_interface=iface, reply_handler=ok, error_handler=err,
                                     timeout=timeout, **kw)
            except Exception as e:
                err(e)
            return False

        GLib.idle_add(go)
        if not done.wait(timeout + 5):
            raise RuntimeError("Bluetooth didn't respond")
        if "err" in res:
            raise res["err"]
        r = res.get("ok") or ()
        return r[0] if len(r) == 1 else None

    def _set(self, path, iface, prop, value):
        # Without introspection dbus-python can't know the value is a variant.
        return self._call(path, PROPS, "Set", iface, prop, value, timeout=5, signature="ssv")

    def _dev_path(self, mac):
        return f"{self.adapter}/dev_{mac.replace(':', '_')}"

    def _dev(self, mac):
        with self.lock:
            return dict(self.objects.get(self._dev_path(mac), {}).get(DEVICE, {}))

    def scanning(self):
        with self.lock:
            return bool(self.objects.get(self.adapter, {}).get(ADAPTER, {}).get("Discovering"))

    def _all_devices(self):
        """Every named device BlueZ knows on the adapter in use, duplicates included."""
        out = []
        prefix = f"{self.adapter}/" if self.adapter else ""
        with self.lock:
            items = [(p, dict(ifs.get(DEVICE, {})), dict(ifs.get("org.bluez.Battery1", {})))
                     for p, ifs in self.objects.items() if DEVICE in ifs and str(p).startswith(prefix)]
        for path, d, bat in items:
            name = d.get("Name")
            if not name:  # unnamed devices are noise on a TV
                continue
            name = str(d.get("Alias") or name)
            mac = str(d.get("Address", ""))
            ctl = is_controller(name, d.get("Icon"), d.get("Class"), d.get("Appearance"))
            seen = self.seen.get(mac)
            out.append({"mac": mac, "name": name, "paired": bool(d.get("Paired") or d.get("Bonded")),
                        "trusted": bool(d.get("Trusted")), "connected": bool(d.get("Connected")),
                        "controller": ctl, "battery": int(bat["Percentage"]) if "Percentage" in bat else None,
                        "input": self.input.has_pad(mac) if (self.input and self.input.available and ctl) else None,
                        "needs_repair": mac in self.needs_repair,
                        "live": self.input.pad_live(mac) if (self.input and self.input.available and ctl) else None,
                        "addr_type": str(d.get("AddressType", "public")),
                        "last_seen": seen[1] if seen else self.started_at})
        return out

    def devices(self):
        out = dedupe_devices(self._all_devices(), time.time(), user_scanning=time.time() < self.user_scan_until)
        out.sort(key=lambda d: (not d["connected"], not d["paired"], not d["controller"], d["name"].lower()))
        return out

    def prune_stale(self):
        """Forget unpaired private-address entries that have gone quiet (the
        leftovers of an LE controller's rotating addresses). Paired devices
        are never touched."""
        removed = 0
        for mac in stale_private_entries(self._all_devices(), time.time()):
            try:
                self._call(self.adapter, ADAPTER, "RemoveDevice", dbus.ObjectPath(self._dev_path(mac)), timeout=10)
                removed += 1
            except Exception:
                pass
        if removed:
            self.log(f"bluetooth: forgot {removed} stale unpaired device entr{'y' if removed == 1 else 'ies'}")
        return removed

    def start_scan(self, seconds=30, background=False):
        if not self.adapter:
            raise RuntimeError(self.error or "No Bluetooth adapter")
        if not background:
            self.user_scan_until = time.time() + seconds
        self.scan_until = max(self.scan_until, time.time() + seconds)
        if not self.scanning():
            try:
                self._call(self.adapter, ADAPTER, "SetDiscoveryFilter",
                           dbus.Dictionary({"Transport": "auto"}, signature="sv"), timeout=5)
            except Exception:
                pass
            try:
                self._call(self.adapter, ADAPTER, "StartDiscovery", timeout=5)
            except dbus.exceptions.DBusException as e:
                if "InProgress" not in (e.get_dbus_name() or ""):
                    raise RuntimeError(friendly(e))

        def stop_later():
            if self.scan_timer:
                self.scan_timer.cancel()
            delay = max(0.5, self.scan_until - time.time())
            self.scan_timer = threading.Timer(delay, self._maybe_stop)
            self.scan_timer.daemon = True
            self.scan_timer.start()
        stop_later()

    def _maybe_stop(self):
        if time.time() >= self.scan_until - 0.2:
            self.stop_scan()

    def stop_scan(self):
        self.scan_until = 0
        if self.scanning():
            try:
                self._call(self.adapter, ADAPTER, "StopDiscovery", timeout=5)
            except Exception:
                pass

    def simple(self, verb, mac):
        if not MAC_RE.fullmatch(mac or ""):
            return False, "Bad address"
        path = self._dev_path(mac)
        try:
            if verb == "connect":
                self._call(path, DEVICE, "Connect", timeout=20)
                return True, "Connected"
            if verb == "disconnect":
                self._call(path, DEVICE, "Disconnect", timeout=10)
                return True, "Disconnected"
            if verb == "remove":
                self._call(self.adapter, ADAPTER, "RemoveDevice", dbus.ObjectPath(path), timeout=10)
                self.recently_paired.pop(mac, None)  # the user wants to pair it again
                return True, "Removed"
        except Exception as e:
            return False, friendly(e)
        return False, "Bad request"

    # ------------------------------------------------------------ pairing
    def pair_status(self):
        return self.job.as_dict()

    def has_paired_controller(self):
        with self.lock:
            devs = [dict(ifs[DEVICE]) for ifs in self.objects.values() if DEVICE in ifs]
        return any(d.get("Paired") and is_controller(str(d.get("Name", "")), d.get("Icon"), d.get("Class"),
                                                     d.get("Appearance")) for d in devs)

    def decline_offer(self, mac):
        self.declined[mac] = time.time()

    def start_pair(self, mac, auto=False):
        if not MAC_RE.fullmatch(mac or ""):
            raise ValueError("Bad address")
        if not self.adapter:
            raise RuntimeError(self.error or "No Bluetooth adapter")
        with self.job_lock:
            if self.job.state == "running":
                if self.job.mac == mac:
                    return self.job.as_dict()
                raise RuntimeError(f"Already pairing {self.job.name}")
            name = str(self._dev(mac).get("Alias") or mac)
            self.job = PairJob()
            self.job.mac, self.job.name, self.job.state, self.job.started = mac, name, "running", time.time()
            self.job.auto = auto
        if self.offered.pop(mac, None):
            self.hub.publish("pairoffer_withdrawn", {"mac": mac})
        self.recently_paired.pop(mac, None)
        threading.Thread(target=self._pair_worker, args=(self.job,), daemon=True).start()
        return self.job.as_dict()

    def _step(self, job, text):
        job.step = text
        self.hub.publish("btpair", job.as_dict())
        if job.auto:
            self.hub.publish("autopair", {"state": "connecting", "mac": job.mac, "name": job.name, "step": text})

    # ------------------------------------------------------------ automatic pairing
    def _first_sightings(self, now):
        """Unpaired gamepads heard exactly once, just now."""
        with self.lock:
            items = [dict(ifs[DEVICE]) for ifs in self.objects.values() if DEVICE in ifs]
        out = []
        for d in items:
            mac = str(d.get("Address", ""))
            s = self.seen.get(mac)
            if s and s[2] == 1 and now - s[1] < 10 and not any(d.get(k) for k in ("Paired", "Bonded", "Trusted", "Connected"))                     and is_gamepad(d.get("Icon"), d.get("Class"), d.get("Appearance")):
                out.append(mac)
        return out

    def _candidates(self):
        """Gamepads genuinely in pairing mode right now (see offer_candidate)."""
        now = time.time()
        with self.lock:
            items = [dict(ifs[DEVICE]) for ifs in self.objects.values() if DEVICE in ifs]
        # A controller whose pairing broke (no HID record) and is back in pairing
        # mode is asking to be paired again, even if it was paired minutes ago.
        recent = {m: t for m, t in self.recently_paired.items() if m not in self.needs_repair}
        return [(str(d["Address"]), str(d.get("Alias") or d.get("Name") or "Controller"))
                for d in items if offer_candidate(d, self.seen, now, recent)]

    def autopair_loop(self):
        """Background discovery, so a controller in pairing mode is noticed
        without anyone pressing Scan. How often is decided by the policy hook
        (see scan_schedule): never during a stream, rarely while a controller
        is in use, often when none is connected."""
        last_scan = time.time() - 20  # first scan a few seconds after start, not instantly
        while True:
            time.sleep(1)
            try:
                if not self.adapter:
                    continue
                self._maybe_heal()
                if self.job.state == "running" or not self.policy:
                    continue
                if self.settling():
                    # A controller is starting up (or connected but not working):
                    # keep the radio free for it. This includes a user's scan.
                    if self.scanning():
                        self.log("bluetooth: pausing discovery while a controller starts up")
                        self.user_scan_until = 0
                        self.stop_scan()
                    continue
                allowed, mode, duty = self.policy()
                self.bg_mode = mode if allowed else None
                now = time.time()
                if not allowed:
                    # Includes a scan the user started: a game must never share
                    # the radio with discovery.
                    if self.scanning():
                        self.log("bluetooth: stopping discovery (game or sleep)")
                        self.user_scan_until = 0
                        self.stop_scan()
                    continue
                if duty:
                    dur, period = duty
                    if now - last_scan >= period and not self.scanning():
                        self.start_scan(dur, background=True)
                        last_scan = now
                    # A gamepad heard once: keep listening one more inquiry cycle to
                    # confirm it's in pairing mode, instead of waiting for the next scan.
                    for mac in self._first_sightings(now):
                        if now - self.confirming.get(mac, 0) > 60:
                            self.confirming[mac] = now
                            self.start_scan(12, background=True)
                for mac, name in self._candidates():
                    if mode == "auto" and self.fails.get(mac, 0) < 3:
                        self.log(f"bluetooth: auto-pairing {name}")
                        self.hub.publish("autopair", {"state": "found", "mac": mac, "name": name})
                        self.start_pair(mac, auto=True)
                        break
                    if mode == "offer" and now - self.offered.get(mac, 0) > 120 \
                            and now - self.declined.get(mac, 0) > 600:
                        self.offered[mac] = now
                        pads = self.input.pad_count() > 0 if (self.input and self.input.available) else False
                        self.hub.publish("pairoffer", offer_payload(mac, name, pads))
            except Exception as e:
                self.log(f"bluetooth: autopair: {e!r}")
                time.sleep(5)

    def _maybe_heal(self):
        """Connected controllers without a gamepad device get their driver
        restarted, with growing pauses (see HEAL_BACKOFF), never in a loop."""
        if not (self.input and self.input.available) or getattr(self.input, "paused", False):
            return
        now = time.time()
        connected = self._connected_controllers()
        for mac in set(self.pad_missing) - {c[0] for c in connected}:
            self.pad_missing.pop(mac, None)
        for mac, name, since, has_pad in connected:
            if has_pad:
                self.pad_missing.pop(mac, None)
                continue
            # Missing for a while, not just for the moment between a controller
            # turning off (its input device goes first) and BlueZ noticing.
            missing = now - self.pad_missing.setdefault(mac, now)
            if mac in self.healing_now or now - since < 12 or missing < 10:
                continue
            if self.job.state == "running" and self.job.mac == mac:
                continue
            if heal_wait(self.heal_tries.get(mac, 0)) is None or now < self.heal_next.get(mac, 0):
                continue
            threading.Thread(target=self._heal_input, args=(mac, 0),
                             kwargs={"reason": f"has had no gamepad device for {int(missing)} s"},
                             daemon=True).start()

    def _heal_input(self, mac, wait=10, force=False, reason="connected"):
        """A controller can connect while its kernel driver fails to start (the
        DualSense's firmware-info feature report times out when the radio is
        busy), leaving a "connected" controller that does nothing. If no
        gamepad shows up, ask the kernel to probe it again: with discovery
        stopped, logged with the reason, and backing off between attempts.
        Returns True if a gamepad exists."""
        if not (self.input and self.input.available) or getattr(self.input, "paused", False):
            return True  # (paused: a game has the controllers; Moonlight sees them directly)
        if self._wait(lambda: self.input.has_pad(mac), wait):
            self.heal_tries.pop(mac, None)
            self.needs_repair.discard(mac)
            return True
        if not self._dev(mac).get("Connected"):
            return False
        tries = self.heal_tries.get(mac, 0)
        if not force:
            delay = heal_wait(tries)
            if delay is None or time.time() < self.heal_next.get(mac, 0):
                return False
        with self.heal_lock:
            if mac in self.healing_now:
                return False
            self.healing_now.add(mac)
        try:
            tries += 1
            self.heal_tries[mac] = tries
            nxt = heal_wait(tries)
            self.heal_next[mac] = time.time() + (nxt if nxt is not None else 0)
            if self.scanning():
                self.user_scan_until = 0
                self.stop_scan()  # the driver's start-up requests need the radio
                time.sleep(1)
            dev = self._dev(mac)
            le = dev.get("Class") is None  # Bluetooth LE: the input device comes several seconds after connecting
            if not hid_device_exists(mac) and le and time.time() - self.connected_at.get(mac, time.time()) < 30:
                self.heal_tries[mac] = tries - 1  # not an attempt: it's still starting
                self.heal_next[mac] = 0
                return False
            if not hid_device_exists(mac):
                # Connected, but its input channel never opened. Seen when BlueZ
                # has the bond but never got the controller's HID record (it
                # refuses the connection: "Could not parse HID SDP record").
                # Only pairing it from scratch fixes that.
                self.log(f"bluetooth: {mac} {reason}, and its input channel never opened "
                         f"(BlueZ has no HID record for it); it needs to be forgotten and paired again")
                self.needs_repair.add(mac)
                self.heal_next[mac] = time.time() + 600
                return False
            self.log(f"bluetooth: {mac} {reason}; restarting its driver "
                     f"(attempt {tries} of {len(HEAL_BACKOFF) + 1})")
            try:
                r = subprocess.run(["sudo", "-n", PRIV, "hid-reprobe"], capture_output=True, text=True, timeout=15)
                if r.stdout.strip():
                    self.log(f"bluetooth: {r.stdout.strip()}")
            except Exception as e:
                self.log(f"bluetooth: hid-reprobe: {e!r}")
            ok = self._wait(lambda: self.input.has_pad(mac), 10)
            if ok:
                self.log(f"bluetooth: {mac} is working now")
                self.heal_tries.pop(mac, None)
                self.needs_repair.discard(mac)
            elif nxt is None:
                self.log(f"bluetooth: {mac} still has no gamepad device; not retrying until it reconnects")
            else:
                self.log(f"bluetooth: {mac} still has no gamepad device; next try in {nxt} s")
            return ok
        finally:
            self.healing_now.discard(mac)

    def _seen_since(self, mac, since):
        s = self.seen.get(mac)
        return bool(s and s[1] >= since)

    def _next_step(self, fallback):
        try:
            hint = self.radio_hint() if self.radio_hint else None
        except Exception:
            hint = None
        return hint or fallback

    def _wait(self, fn, seconds, every=0.25):
        end = time.time() + seconds
        while time.time() < end:
            if fn():
                return True
            time.sleep(every)
        return fn()

    def _pair_worker(self, job):
        """Every step is bounded (STEP_LIMIT) and every failure says why and
        what to do next. An existing pairing is only removed once the
        controller is seen in pairing mode, so choosing Pair on a controller
        that isn't in pairing mode never breaks a pairing that works."""
        mac, path = job.mac, self._dev_path(job.mac)
        name = job.name
        try:
            dev = self._dev(mac)
            name = str(dev.get("Alias") or job.name)
            ctl = is_controller(name, dev.get("Icon"), dev.get("Class"), dev.get("Appearance"))
            if re.search(r"dualsense|dualshock|wireless controller", name, re.I) and "xbox" not in name.lower():
                again = "Hold Create (or Share) and the PS button until the light flashes fast, then choose Pair again."
            elif "xbox" in name.lower():
                again = "Hold the pair button on top until the Xbox button flashes fast, then choose Pair again."
            elif ctl:
                again = "Put it in pairing mode (see its manual), then choose Pair again."
            else:
                again = (f"Put {name} in pairing mode (see its manual; often a long press on its Bluetooth or "
                         "Connect button), then choose Pair again.")
            # Classic controllers in pairing mode answer every inquiry, so a fresh
            # sighting proves pairing mode. Bluetooth LE devices and others aren't
            # reported again while duplicate filtering is on: for them, being in
            # the list from this scan is enough.
            fresh_only = ctl and dev.get("Class") is not None
            have_input = bool(self.input and self.input.available)
            # 0. Connected but doing nothing: restart its driver before touching the pairing.
            if dev.get("Connected") and (dev.get("Paired") or dev.get("Bonded")) and ctl and have_input \
                    and mac not in self.needs_repair:
                if self.input.has_pad(mac):
                    job.state, job.step, job.message = "paired", "Done", f"{name} is already connected and working"
                    return
                self._step(job, "Restarting the controller's driver")
                if self._heal_input(mac, 2, force=True, reason="Pair was chosen while it wasn't responding"):
                    job.state, job.step, job.message = "paired", "Done", f"{name} is working again"
                    return
            # 1. Find it in pairing mode. The old pairing stays until we know it can pair again.
            self._step(job, f"Looking for {name} in pairing mode")
            since = time.time() - 8  # heard this recently = still in pairing mode (auto-pairing just did)
            self.start_scan(30)
            if not self._wait(lambda: self._seen_since(mac, since) or (not fresh_only and "RSSI" in self._dev(mac)),
                              STEP_LIMIT):
                raise PairError(f"Couldn't find {name} in pairing mode.", again)
            # 2. Clear a stale bond: the usual reason a controller "won't pair again".
            dev = self._dev(mac)
            if dev and (dev.get("Paired") or dev.get("Bonded") or dev.get("Trusted")):
                self._step(job, "Removing the old pairing")
                try:
                    self._call(self.adapter, ADAPTER, "RemoveDevice", dbus.ObjectPath(path), timeout=10)
                except Exception:
                    pass
                self._wait(lambda: not self._dev(mac), 5)
                # Pair it the way Forget-then-pair does, which works reliably:
                # let BlueZ finish forgetting it, then wait for a genuinely new
                # sighting. Pairing the instant it reappeared left BlueZ without
                # the controller's HID record (its service query went unanswered).
                self.stop_scan()
                time.sleep(2)
                removed_at = time.time()
                self.start_scan(30)
                self._step(job, f"Finding {name} again")
                if not self._wait(lambda: bool(self._dev(mac)) and (self._seen_since(mac, removed_at) or not fresh_only),
                                  STEP_LIMIT):
                    raise PairError(f"{name} left pairing mode.", again)
                self.needs_repair.discard(mac)
            # Inquiry scanning interferes with paging; stop it before pairing.
            self.stop_scan()
            time.sleep(1)
            # 3. Pair. The agent says yes only for this device.
            self._step(job, "Pairing")
            self.pairing_path = path
            try:
                self._call(path, DEVICE, "Pair", timeout=STEP_LIMIT - 5)
            except Exception as e:
                ename = e.get_dbus_name() if isinstance(e, dbus.exceptions.DBusException) else ""
                if "AlreadyExists" in (ename or ""):
                    pass
                elif self._wait(lambda: self._dev(mac).get("Paired") or self._dev(mac).get("Bonded"), 5):
                    self.log(f"bluetooth: Pair() for {mac} returned {ename or e!r}, but it bonded; continuing")
                elif "NoReply" in (ename or "") or isinstance(e, RuntimeError):
                    raise PairError(f"{name} didn't answer the pairing request within {STEP_LIMIT} seconds.",
                                    self._next_step(again))
                else:
                    raise PairError(friendly(e), self._next_step(again))
            # 4. Trust, so it can reconnect by itself whenever it's turned on.
            self._step(job, "Remembering the controller")
            self._set(path, DEVICE, "Trusted", dbus.Boolean(True))
            # 5. Connect (controllers usually connect on their own right after pairing).
            self._step(job, "Connecting")
            if not self._wait(lambda: self._dev(mac).get("Connected"), 4):
                try:
                    self._call(path, DEVICE, "Connect", timeout=STEP_LIMIT - 6)
                except dbus.exceptions.DBusException as e:
                    n = e.get_dbus_name() or ""
                    if "AlreadyConnected" not in n and "InProgress" not in n:
                        raise PairError("Paired, but it didn't connect: " + friendly(e),
                                        "Turn it on, or press a button on it, then choose Connect.")
                except RuntimeError:
                    raise PairError("Paired, but it didn't connect in time.",
                                    "Turn it on, or press a button on it, then choose Connect.")
            # 6. Verify the way bluetoothctl info would: Paired, Trusted, Connected.
            self._step(job, "Checking the connection")
            ok = self._wait(lambda: all(self._dev(mac).get(k) for k in ("Paired", "Trusted", "Connected")), 12)
            d = self._dev(mac)
            if not ok:
                missing = [k for k in ("Paired", "Trusted", "Connected") if not d.get(k)]
                raise PairError("Pairing didn't stick (not " + ", ".join(missing).lower() + ").", again)
            # 7. For controllers, make sure Linux actually made an input device.
            name = str(d.get("Alias") or name)
            if have_input and is_controller(name, d.get("Icon"), d.get("Class")):
                self._step(job, "Waiting for the controller to respond")
                wait = 20 if d.get("Class") is None else 8  # LE controllers take longer to show up
                if not self._heal_input(mac, wait, force=True, reason="was just paired"):
                    raise PairError("Paired and connected, but the controller isn't answering its driver.",
                                    self._next_step("Turn it off (hold the PS / Xbox button), then press it once "
                                                    "to reconnect."))
            job.name = name
            job.state, job.step, job.message = "paired", "Done", f"{name} is paired"
            self.log(f"bluetooth: paired {name} ({mac}) in {int(time.time() - job.started)} s")
            self.fails.pop(mac, None)
        except Exception as e:
            job.state = "failed"
            job.message = str(e) if isinstance(e, (PairError, RuntimeError)) else friendly(e)
            self.log(f"bluetooth: pairing {mac} failed: {job.message}")
            if job.auto:
                self.fails[mac] = self.fails.get(mac, 0) + 1
                if self.fails[mac] >= 3:
                    job.message += " Lantern won't try this one again on its own. Pair it from Controllers."
        finally:
            self.pairing_path = None
            self.seen.pop(mac, None)
            self.hub.publish("btpair", job.as_dict())
            if job.auto:
                self.hub.publish("autopair", {"state": "ready" if job.state == "paired" else "failed",
                                              "mac": mac, "name": job.name, "message": job.message})
            self.hub.publish("bt", {"event": "changed"})


# ====================================================================== fallback
class BluetoothCtl:
    """Used when D-Bus bindings are missing. One scan process at a time."""

    def __init__(self, hub, input_bridge=None, log=print):
        self.hub, self.input, self.log = hub, input_bridge, log
        self.ok = True
        self.error = "Using bluetoothctl fallback (python3-dbus missing)"
        self.scan_proc = None
        self.scan_until = 0
        self.job = PairJob()

    def _run(self, args, timeout=10, input_text=None):
        try:
            p = subprocess.run(["bluetoothctl", *args], capture_output=True, text=True, timeout=timeout,
                               input=input_text)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired as e:
            out = e.stdout or ""
            return 124, out.decode(errors="replace") if isinstance(out, bytes) else out
        except FileNotFoundError:
            return 127, "bluetoothctl not installed"

    def scanning(self):
        return time.time() < self.scan_until

    def devices(self):
        _, all_out = self._run(["devices"], 5)
        out = []
        for mac, name in re.findall(r"Device ([0-9A-F:]{17}) (.+)", all_out):
            if name.replace("-", ":") == mac:
                continue
            _, info = self._run(["info", mac], 5)
            bat = re.search(r"Battery Percentage: 0x[0-9a-f]+ \((\d+)\)", info)
            ctl = is_controller(name, "input-gaming" if "Icon: input-gaming" in info else None)
            out.append({"mac": mac, "name": name.strip(), "paired": "Paired: yes" in info,
                        "trusted": "Trusted: yes" in info, "connected": "Connected: yes" in info,
                        "controller": ctl, "battery": int(bat.group(1)) if bat else None,
                        "input": self.input.has_pad(mac) if (self.input and self.input.available and ctl) else None,
                        "needs_repair": mac in self.needs_repair,
                        "live": self.input.pad_live(mac) if (self.input and self.input.available and ctl) else None})
        out.sort(key=lambda d: (not d["connected"], not d["paired"], not d["controller"], d["name"].lower()))
        return out

    def start_scan(self, seconds=30):
        self.scan_until = time.time() + seconds
        if self.scan_proc and self.scan_proc.poll() is None:
            return
        self._run(["power", "on"], 5)
        self.scan_proc = subprocess.Popen(["bluetoothctl", "--timeout", str(seconds), "scan", "on"],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop_scan(self):
        self.scan_until = 0
        if self.scan_proc and self.scan_proc.poll() is None:
            self.scan_proc.terminate()

    def simple(self, verb, mac):
        if not MAC_RE.fullmatch(mac or "") or verb not in ("connect", "disconnect", "remove"):
            return False, "Bad request"
        code, out = self._run([verb, mac], 15)
        return code == 0, (out.strip().splitlines() or [verb])[-1]

    def pair_status(self):
        return self.job.as_dict()

    policy = None
    bg_mode = None
    user_scan_until = 0

    def has_paired_controller(self):
        return any(d["paired"] and d["controller"] for d in self.devices())

    def decline_offer(self, mac):
        pass

    def start_pair(self, mac, auto=False):
        if not MAC_RE.fullmatch(mac or ""):
            raise ValueError("Bad address")
        self.job = PairJob()
        self.job.mac, self.job.name, self.job.state = mac, mac, "running"
        threading.Thread(target=self._worker, args=(self.job,), daemon=True).start()
        return self.job.as_dict()

    def _worker(self, job):
        mac = job.mac
        _, info = self._run(["info", mac], 5)
        if "Paired: yes" in info or "Trusted: yes" in info:
            job.step = "Removing the old pairing"
            self._run(["remove", mac], 10)
            self.start_scan(30)
            time.sleep(6)
        self.stop_scan()
        job.step = "Pairing"
        script = f"agent NoInputNoOutput\ndefault-agent\npair {mac}\n"
        _, out = self._run(["--timeout", "25"], 30, input_text=script)
        if "Pairing successful" not in out and "AlreadyExists" not in out:
            job.state, job.message = "failed", (out.strip().splitlines() or ["Pairing failed"])[-1]
            return
        self._run(["trust", mac], 5)
        self._run(["connect", mac], 20)
        _, info = self._run(["info", mac], 5)
        if all(f"{k}: yes" in info for k in ("Paired", "Trusted", "Connected")):
            job.state, job.message = "paired", "Paired"
        else:
            job.state, job.message = "failed", "Pairing didn't stick. Try again."


class MockBT:
    def __init__(self, hub, *a, **k):
        self.hub = hub
        self.ok = True
        self.error = None
        self.scan_until = 0
        self.job = PairJob()
        self.devs = [
            {"mac": "AA:BB:CC:00:11:22", "name": "DualSense Wireless Controller", "paired": True, "trusted": True,
             "connected": True, "controller": True, "battery": 80, "input": True},
            {"mac": "AA:BB:CC:00:11:33", "name": "Xbox Wireless Controller", "paired": True, "trusted": True,
             "connected": False, "controller": True, "battery": None, "input": None},
            {"mac": "AA:BB:CC:00:11:44", "name": "Wireless Controller", "paired": False, "trusted": False,
             "connected": False, "controller": True, "battery": None, "input": None},
        ]

    def scanning(self):
        return time.time() < self.scan_until

    def devices(self):
        return [dict(d) for d in self.devs]

    def start_scan(self, seconds=30):
        self.scan_until = time.time() + seconds

    def stop_scan(self):
        self.scan_until = 0

    def simple(self, verb, mac):
        for d in self.devs:
            if d["mac"] == mac:
                if verb == "remove":
                    self.devs.remove(d)
                else:
                    d["connected"] = verb == "connect"
                    self.hub.publish("bt", {"event": "connected" if d["connected"] else "disconnected",
                                            "mac": mac, "name": d["name"], "controller": True})
        return True, verb

    def pair_status(self):
        return self.job.as_dict()

    policy = None
    bg_mode = None
    user_scan_until = 0

    def has_paired_controller(self):
        return any(d["paired"] and d["controller"] for d in self.devs)

    def decline_offer(self, mac):
        pass

    def simulate(self, what):
        """Dev helper for the UI (LANTERN_MOCK=1): fake an automatic pairing or an offer."""
        if what == "offer":
            self.hub.publish("pairoffer", offer_payload("AA:BB:CC:00:11:55", "Xbox Wireless Controller", False))
            return
        mac, name = "AA:BB:CC:00:11:66", "DualSense Wireless Controller"

        def go():
            self.hub.publish("autopair", {"state": "found", "mac": mac, "name": name})
            time.sleep(1.5)
            for st in ("Pairing", "Connecting"):
                self.hub.publish("autopair", {"state": "connecting", "mac": mac, "name": name, "step": st})
                time.sleep(1.2)
            if what == "fail":
                self.hub.publish("autopair", {"state": "failed", "mac": mac, "name": name,
                                              "message": "The controller refused to pair. Put it back in pairing mode and try again."})
            else:
                self.devs.append({"mac": mac, "name": name, "paired": True, "trusted": True, "connected": True,
                                  "controller": True, "battery": 60, "input": True})
                self.hub.publish("autopair", {"state": "ready", "mac": mac, "name": name})
                self.hub.publish("bt", {"event": "changed"})
        threading.Thread(target=go, daemon=True).start()

    def start_pair(self, mac, auto=False):
        self.job = PairJob()
        self.job.mac, self.job.name, self.job.state = mac, "Wireless Controller", "running"

        def go(job=self.job):
            for s in ("Removing the old pairing", "Pairing", "Trusting", "Connecting", "Checking the connection"):
                job.step = s
                self.hub.publish("btpair", job.as_dict())
                time.sleep(0.8)
            job.state, job.message = "paired", "Wireless Controller is paired"
            for d in self.devs:
                if d["mac"] == mac:
                    d.update(paired=True, trusted=True, connected=True)
            self.hub.publish("btpair", job.as_dict())
            self.hub.publish("bt", {"event": "changed"})
        threading.Thread(target=go, daemon=True).start()
        return self.job.as_dict()
