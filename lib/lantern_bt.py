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


def is_controller(name, icon=None, klass=None):
    if icon == "input-gaming":
        return True
    if klass is not None and (klass >> 8) & 0x1F == 0x05 and (klass >> 2) & 0x0F in (1, 2):
        return True  # peripheral, joystick / gamepad minor class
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

    def as_dict(self):
        return {"mac": self.mac, "name": self.name, "state": self.state, "step": self.step,
                "message": self.message}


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
            adapters = [p for p, ifs in self.objects.items() if ADAPTER in ifs]
            self.adapter = sorted(adapters)[0] if adapters else None
        if not self.adapter:
            self.error = "No Bluetooth adapter found"
            return False
        self.error = None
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
        try:
            ad = self.bus.get_object(BLUEZ, self.adapter)
            if not self.objects[self.adapter][ADAPTER].get("Powered"):
                ad.Set(ADAPTER, "Powered", dbus.Boolean(True), dbus_interface=PROPS, timeout=5)
        except Exception as e:
            self.log(f"bluetooth: power on failed: {friendly(e)}")
        return False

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
        if DEVICE in ifaces:
            self.hub.publish("bt", {"event": "found", "mac": str(ifaces[DEVICE].get("Address", ""))})

    def _on_removed(self, path, ifaces):
        with self.lock:
            entry = self.objects.get(str(path))
            if entry is not None:
                for i in ifaces:
                    entry.pop(str(i), None)
                if not entry:
                    self.objects.pop(str(path), None)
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
        if iface == DEVICE and "Connected" in changed and bool(before.get("Connected")) != bool(changed["Connected"]):
            name = str(dev.get("Alias") or dev.get("Name") or dev.get("Address") or "Device")
            self.hub.publish("bt", {"event": "connected" if changed["Connected"] else "disconnected",
                                    "mac": str(dev.get("Address", "")), "name": name,
                                    "controller": is_controller(name, dev.get("Icon"), dev.get("Class"))})
        elif iface == ADAPTER and "Discovering" in changed:
            self.hub.publish("bt", {"event": "scan", "scanning": bool(changed["Discovering"])})
        elif iface in (DEVICE, "org.bluez.Battery1"):
            self.hub.publish("bt", {"event": "changed"})

    # ------------------------------------------------------------ agent policy
    def agent_allows(self, device_path):
        if device_path == self.pairing_path:
            return True
        with self.lock:
            dev = self.objects.get(device_path, {}).get(DEVICE, {})
        return bool(dev.get("Trusted"))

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

    def devices(self):
        out = []
        with self.lock:
            items = [(p, dict(ifs.get(DEVICE, {})), dict(ifs.get("org.bluez.Battery1", {})))
                     for p, ifs in self.objects.items() if DEVICE in ifs]
        for path, d, bat in items:
            name = d.get("Name")
            if not name:  # unnamed devices are noise on a TV
                continue
            name = str(d.get("Alias") or name)
            mac = str(d.get("Address", ""))
            ctl = is_controller(name, d.get("Icon"), d.get("Class"))
            out.append({"mac": mac, "name": name, "paired": bool(d.get("Paired") or d.get("Bonded")),
                        "trusted": bool(d.get("Trusted")), "connected": bool(d.get("Connected")),
                        "controller": ctl, "battery": int(bat["Percentage"]) if "Percentage" in bat else None,
                        "input": self.input.has_pad(mac) if (self.input and self.input.available and ctl) else None})
        out.sort(key=lambda d: (not d["connected"], not d["paired"], not d["controller"], d["name"].lower()))
        return out

    def start_scan(self, seconds=30):
        if not self.adapter:
            raise RuntimeError(self.error or "No Bluetooth adapter")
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
                return True, "Removed"
        except Exception as e:
            return False, friendly(e)
        return False, "Bad request"

    # ------------------------------------------------------------ pairing
    def pair_status(self):
        return self.job.as_dict()

    def start_pair(self, mac):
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
        threading.Thread(target=self._pair_worker, args=(self.job,), daemon=True).start()
        return self.job.as_dict()

    def _step(self, job, text):
        job.step = text
        self.hub.publish("btpair", job.as_dict())

    def _wait(self, fn, seconds, every=0.25):
        end = time.time() + seconds
        while time.time() < end:
            if fn():
                return True
            time.sleep(every)
        return fn()

    def _pair_worker(self, job):
        mac, path = job.mac, self._dev_path(job.mac)
        try:
            dev = self._dev(mac)
            # 1. A stale bond is the usual reason a controller "won't pair again":
            #    the controller forgot its key, bluez didn't. Start clean.
            if dev and (dev.get("Paired") or dev.get("Bonded") or dev.get("Trusted")):
                self._step(job, "Removing the old pairing")
                try:
                    self._call(self.adapter, ADAPTER, "RemoveDevice", dbus.ObjectPath(path), timeout=10)
                except Exception:
                    pass
                self._wait(lambda: not self._dev(mac), 5)
            # 2. Make sure bluez can see it (it must be in pairing mode).
            if not self._dev(mac):
                self._step(job, f"Looking for {job.name}. Keep it in pairing mode")
                self.start_scan(30)
                if not self._wait(lambda: bool(self._dev(mac)), 25):
                    raise RuntimeError("Couldn't find the controller. Put it in pairing mode, then try again.")
            # Inquiry scanning interferes with paging; stop it before pairing.
            self.stop_scan()
            time.sleep(0.5)
            # 3. Pair. The agent says yes only for this device.
            self._step(job, "Pairing")
            self.pairing_path = path
            try:
                self._call(path, DEVICE, "Pair", timeout=40)
            except dbus.exceptions.DBusException as e:
                if "AlreadyExists" not in (e.get_dbus_name() or ""):
                    raise RuntimeError(friendly(e))
            # 4. Trust, so it can reconnect by itself whenever it's turned on.
            self._step(job, "Trusting")
            self._set(path, DEVICE, "Trusted", dbus.Boolean(True))
            # 5. Connect (controllers often connect on their own right after pairing).
            self._step(job, "Connecting")
            if not self._wait(lambda: self._dev(mac).get("Connected"), 3):
                for attempt in range(2):
                    try:
                        self._call(path, DEVICE, "Connect", timeout=20)
                        break
                    except dbus.exceptions.DBusException as e:
                        n = e.get_dbus_name() or ""
                        if "AlreadyConnected" in n or "InProgress" in n:
                            break
                        if attempt == 1:
                            raise RuntimeError("Paired, but couldn't connect: " + friendly(e))
                        time.sleep(2)
            # 6. Verify the way bluetoothctl info would: Paired, Trusted, Connected.
            self._step(job, "Checking the connection")
            ok = self._wait(lambda: all(self._dev(mac).get(k) for k in ("Paired", "Trusted", "Connected")), 10)
            d = self._dev(mac)
            if not ok:
                missing = [k for k in ("Paired", "Trusted", "Connected") if not d.get(k)]
                raise RuntimeError("Pairing didn't stick (not " + ", ".join(missing).lower() + "). Try again.")
            # 7. For controllers, make sure Linux actually made an input device.
            name = str(d.get("Alias") or job.name)
            if self.input and self.input.available and is_controller(name, d.get("Icon"), d.get("Class")):
                self._step(job, "Waiting for the controller to respond")
                if not self._wait(lambda: self.input.has_pad(mac), 8):
                    raise RuntimeError("Connected, but the controller isn't sending input (the Linux driver "
                                       "didn't start). Turn it off, then pair again.")
            job.name = name
            job.state, job.step, job.message = "paired", "Done", f"{name} is paired"
        except Exception as e:
            job.state, job.message = "failed", friendly(e) if not isinstance(e, RuntimeError) else str(e)
            self.log(f"bluetooth: pairing {mac} failed: {job.message}")
        finally:
            self.pairing_path = None
            self.hub.publish("btpair", job.as_dict())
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
                        "input": self.input.has_pad(mac) if (self.input and self.input.available and ctl) else None})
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

    def start_pair(self, mac):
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

    def start_pair(self, mac):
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
