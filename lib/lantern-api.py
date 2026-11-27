#!/usr/bin/env python3
"""
Lantern API: a small local server that the TV launcher talks to.

It wraps the stock tools instead of replacing them:
  moonlight-qt   (pair / list / stream)
  bluetoothctl   (controller pairing)
  tailscale      (remote play)
  avahi-browse   (finding Sunshine hosts on the LAN)

Standard library only. Binds to 127.0.0.1 so nothing is exposed to the network.
Set LANTERN_MOCK=1 to run without any of those tools (UI development).
"""

import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("LANTERN_PORT", "8737"))
MOCK = os.environ.get("LANTERN_MOCK") == "1"
HOME = Path.home()
STATE_DIR = Path(os.environ.get("LANTERN_STATE", HOME / ".local/state/lantern"))
CONF_DIR = Path(os.environ.get("LANTERN_CONF", HOME / ".config/lantern"))
UI_DIR = Path(os.environ.get("LANTERN_UI", Path(__file__).resolve().parent.parent / "ui"))
HOSTS_FILE = CONF_DIR / "hosts.json"
SETTINGS_FILE = CONF_DIR / "settings.json"
INTENT_KIND = STATE_DIR / "intent.kind"
INTENT_ARGV = STATE_DIR / "intent.argv"
MOONLIGHT = os.environ.get("LANTERN_MOONLIGHT", "moonlight-qt")

STATE_DIR.mkdir(parents=True, exist_ok=True)
CONF_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- settings
# Each setting maps to a moonlight-qt command line flag. Flags the installed
# Moonlight build doesn't advertise in its --help are silently skipped, so a
# Moonlight update that renames something degrades gracefully instead of
# breaking the stream.
SETTINGS_SCHEMA = [
    # group, key, label, type, options/range, default, flag builder
    {"group": "Video", "key": "resolution", "label": "Resolution", "type": "choice",
     "options": ["1280x720", "1920x1080", "2560x1440", "3840x2160"], "default": "1920x1080",
     "flag": "--resolution", "hint": "Match your TV for the sharpest image. 4K needs a fast host and a wired network."},
    {"group": "Video", "key": "fps", "label": "Frame rate", "type": "choice",
     "options": ["30", "60", "90", "120"], "default": "60", "flag": "--fps",
     "hint": "60 is right for most TVs. Only pick 120 if your TV supports it at this resolution."},
    {"group": "Video", "key": "bitrate", "label": "Bitrate (Mbps)", "type": "range",
     "min": 5, "max": 150, "step": 5, "default": 30, "flag": "--bitrate", "scale": 1000,
     "hint": "Higher is sharper. On Ethernet, 30-50 at 1080p and 60-80 at 4K are good starting points. Lower it over Tailscale."},
    {"group": "Video", "key": "codec", "label": "Video codec", "type": "choice",
     "options": ["auto", "HEVC", "H.264", "AV1"], "default": "HEVC", "flag": "--video-codec",
     "hint": "HEVC is the one the Pi 5 decodes in hardware. Keep it on HEVC unless something breaks."},
    {"group": "Video", "key": "decoder", "label": "Video decoder", "type": "choice",
     "options": ["auto", "hardware", "software"], "default": "auto", "flag": "--video-decoder"},
    {"group": "Video", "key": "vsync", "label": "V-Sync", "type": "bool", "default": True,
     "flag": "--vsync", "noflag": "--no-vsync", "hint": "Prevents tearing. Turning it off can shave a few ms of latency."},
    {"group": "Video", "key": "frame_pacing", "label": "Frame pacing", "type": "bool", "default": False,
     "flag": "--frame-pacing", "noflag": "--no-frame-pacing", "hint": "Smoother motion at the cost of a little latency."},
    {"group": "Video", "key": "hdr", "label": "HDR", "type": "bool", "default": False,
     "flag": "--hdr", "noflag": "--no-hdr"},
    {"group": "Audio", "key": "audio", "label": "Audio channels", "type": "choice",
     "options": ["stereo", "5.1-surround", "7.1-surround"], "default": "stereo", "flag": "--audio-config"},
    {"group": "Audio", "key": "audio_on_host", "label": "Play audio on host PC too", "type": "bool",
     "default": False, "flag": "--audio-on-host", "noflag": "--no-audio-on-host"},
    {"group": "Input", "key": "multi_controller", "label": "Multiple controllers", "type": "bool",
     "default": True, "flag": "--multi-controller", "noflag": "--no-multi-controller",
     "hint": "Each controller becomes its own player on the host."},
    {"group": "Input", "key": "swap_buttons", "label": "Swap A/B and X/Y", "type": "bool",
     "default": False, "flag": "--swap-gamepad-buttons", "noflag": "--no-swap-gamepad-buttons",
     "hint": "For Nintendo-style layouts."},
    {"group": "Input", "key": "background_gamepad", "label": "Controller works in background", "type": "bool",
     "default": False, "flag": "--background-gamepad", "noflag": "--no-background-gamepad"},
    {"group": "Host", "key": "game_optimization", "label": "Optimize game settings on host", "type": "bool",
     "default": True, "flag": "--game-optimization", "noflag": "--no-game-optimization"},
    {"group": "Host", "key": "quit_after", "label": "Quit app on host when stream ends", "type": "bool",
     "default": False, "flag": "--quit-after", "noflag": "--no-quit-after"},
    {"group": "Interface", "key": "overlay", "label": "Performance overlay", "type": "bool",
     "default": False, "flag": "--performance-overlay", "noflag": "--no-performance-overlay",
     "hint": "Shows latency and dropped frames. Toggle mid-stream with Ctrl+Alt+Shift+S."},
]


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def write_json(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def load_settings():
    saved = read_json(SETTINGS_FILE, {})
    return {s["key"]: saved.get(s["key"], s["default"]) for s in SETTINGS_SCHEMA}


def run(cmd, timeout=15, env_extra=None, input_text=None):
    """Run a command and return (returncode, stdout+stderr). Never raises."""
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env=env, input=input_text)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"")
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        return 124, out
    except FileNotFoundError:
        return 127, f"{cmd[0]} not installed"


# moonlight-qt is a Qt app; run its CLI verbs without touching the display.
QT_HEADLESS = {"QT_QPA_PLATFORM": "offscreen"}

_flag_cache = None


def supported_flags():
    """Flags the installed moonlight-qt advertises for `stream`."""
    global _flag_cache
    if _flag_cache is not None:
        return _flag_cache
    if MOCK:
        _flag_cache = {f for s in SETTINGS_SCHEMA for f in (s.get("flag"), s.get("noflag")) if f}
        return _flag_cache
    _, out = run([MOONLIGHT, "stream", "--help"], timeout=10, env_extra=QT_HEADLESS)
    _flag_cache = set(re.findall(r"(--[a-z0-9][a-z0-9-]*)", out))
    return _flag_cache


def stream_flags(settings):
    known = supported_flags()
    # If --help gave us nothing, only pass the flags every version has had.
    safe_core = {"--resolution", "--fps", "--bitrate"}
    flags = []
    for s in SETTINGS_SCHEMA:
        v = settings.get(s["key"], s["default"])
        if s["type"] == "bool":
            f = s["flag"] if v else s.get("noflag")
            if f and (f in known or (not known and f in safe_core)):
                flags.append(f)
        else:
            f = s["flag"]
            if f in known or (not known and f in safe_core):
                if s.get("scale"):
                    v = int(v) * s["scale"]
                flags += [f, str(v)]
    return flags


# ---------------------------------------------------------------- hosts

def load_hosts():
    return read_json(HOSTS_FILE, [])


def save_hosts(hosts):
    write_json(HOSTS_FILE, hosts)


def host_online(address, port=47989, timeout=0.6):
    """Sunshine / GameStream listens on 47989. A quick TCP probe is enough."""
    if MOCK:
        return address != "10.0.0.99"
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return True
    except OSError:
        return False


def list_apps(address):
    if MOCK:
        time.sleep(0.4)
        return ["Desktop", "Steam Big Picture", "Elden Ring", "Hades II", "Balatro",
                "Cyberpunk 2077", "Hollow Knight: Silksong", "Forza Horizon 5", "Outer Wilds"]
    code, out = run([MOONLIGHT, "list", address, "--csv"], timeout=20, env_extra=QT_HEADLESS)
    if code != 0:
        code, out = run([MOONLIGHT, "list", address], timeout=20, env_extra=QT_HEADLESS)
    if code != 0:
        raise RuntimeError(out.strip()[-300:] or "Could not reach host")
    apps = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.lower().startswith(("name,", "qt ", "warning", "error")) or " - " in line[:12]:
            continue
        name = line.split(",")[0].strip().strip('"') if "," in line else line
        if name and name not in apps:
            apps.append(name)
    return apps


# Pairing runs in the background: we pick the PIN, show it on the TV, and the
# user types it into Sunshine's web page. moonlight-qt exits when it's done.
PAIR = {"proc": None, "pin": None, "address": None, "status": "idle", "message": ""}
PAIR_LOCK = threading.Lock()


def start_pair(address, name):
    with PAIR_LOCK:
        if PAIR["proc"] and PAIR["proc"].poll() is None:
            PAIR["proc"].kill()
        pin = f"{random.randint(0, 9999):04d}"
        PAIR.update(pin=pin, address=address, status="waiting", message="", proc=None)
        if MOCK:
            def fake():
                time.sleep(6)
                PAIR["status"] = "paired"
                _remember_host(address, name)
            threading.Thread(target=fake, daemon=True).start()
            return pin
        env = dict(os.environ, **QT_HEADLESS)
        PAIR["proc"] = subprocess.Popen([MOONLIGHT, "pair", address, "--pin", pin],
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, env=env)

        def watch(proc=PAIR["proc"]):
            out, _ = proc.communicate()
            if PAIR["proc"] is not proc:
                return
            low = (out or "").lower()
            if proc.returncode == 0 or "already paired" in low or "successfully" in low:
                PAIR["status"] = "paired"
                _remember_host(address, name)
            else:
                PAIR["status"] = "failed"
                PAIR["message"] = (out or "").strip()[-300:]
        threading.Thread(target=watch, daemon=True).start()
        return pin


def _remember_host(address, name):
    hosts = load_hosts()
    if not any(h["address"] == address for h in hosts):
        hosts.append({"id": re.sub(r"[^a-z0-9]+", "-", (name or address).lower()).strip("-") or address,
                      "name": name or address, "address": address})
        save_hosts(hosts)


# ---------------------------------------------------------------- discovery

def discover():
    """Sunshine hosts on the LAN (mDNS) plus Tailscale peers."""
    found = []
    if MOCK:
        return [{"name": "GAMING-PC", "address": "192.168.1.40", "via": "lan"},
                {"name": "studio-rig", "address": "100.101.4.22", "via": "tailscale", "online": True}]
    code, out = run(["avahi-browse", "-rpt", "_nvstream._tcp"], timeout=6)
    for line in out.splitlines():
        parts = line.split(";")
        if parts[0] == "=" and len(parts) > 7 and parts[2] == "IPv4":
            entry = {"name": parts[3], "address": parts[7], "via": "lan"}
            if entry not in found:
                found.append(entry)
    ts = tailscale_status()
    for p in ts.get("peers", []):
        if p.get("ip"):
            found.append({"name": p["name"], "address": p["ip"], "via": "tailscale",
                          "online": p.get("online", False), "os": p.get("os", "")})
    return found


# ---------------------------------------------------------------- bluetooth
CONTROLLER_HINTS = ("controller", "dualsense", "dualshock", "xbox", "gamepad", "joy-con",
                    "pro controller", "8bitdo", "stadia", "joystick")

BT_SCAN = {"until": 0}


def bt_devices():
    if MOCK:
        return [
            {"mac": "AA:BB:CC:00:11:22", "name": "DualSense Wireless Controller", "paired": True,
             "connected": True, "controller": True, "battery": 80},
            {"mac": "AA:BB:CC:00:11:33", "name": "Xbox Wireless Controller", "paired": True,
             "connected": False, "controller": True},
            {"mac": "AA:BB:CC:00:11:44", "name": "Wireless Controller", "paired": False,
             "connected": False, "controller": True},
        ]
    _, all_out = run(["bluetoothctl", "devices"], timeout=5)
    _, paired_out = run(["bluetoothctl", "devices", "Paired"], timeout=5)
    paired = set(re.findall(r"Device ([0-9A-F:]{17})", paired_out))
    devices = []
    for mac, name in re.findall(r"Device ([0-9A-F:]{17}) (.+)", all_out):
        # Unnamed devices show their MAC as the name; they're noise in a TV UI.
        if name.replace("-", ":") == mac:
            continue
        _, info = run(["bluetoothctl", "info", mac], timeout=5)
        connected = "Connected: yes" in info
        is_pad = any(h in name.lower() for h in CONTROLLER_HINTS) or "Icon: input-gaming" in info
        bat = re.search(r"Battery Percentage: 0x[0-9a-f]+ \((\d+)\)", info)
        devices.append({"mac": mac, "name": name.strip(), "paired": mac in paired or "Paired: yes" in info,
                        "connected": connected, "controller": is_pad,
                        "battery": int(bat.group(1)) if bat else None})
    devices.sort(key=lambda d: (not d["connected"], not d["paired"], not d["controller"], d["name"]))
    return devices


def bt_scan(seconds=20):
    BT_SCAN["until"] = time.time() + seconds
    if MOCK:
        return
    run(["bluetoothctl", "power", "on"], timeout=5)
    subprocess.Popen(["bluetoothctl", "--timeout", str(seconds), "scan", "on"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def bt_pair(mac):
    if MOCK:
        time.sleep(1.5)
        return True, "Paired"
    if not re.fullmatch(r"[0-9A-F:]{17}", mac):
        return False, "Bad address"
    # NoInputNoOutput is what game controllers expect ("just works" pairing).
    script = f"agent NoInputNoOutput\ndefault-agent\npair {mac}\n"
    code, out = run(["bluetoothctl", "--timeout", "20"], timeout=25, input_text=script)
    ok = "Pairing successful" in out or "AlreadyExists" in out
    if not ok:
        return False, (out.strip().splitlines() or ["Pairing failed"])[-1]
    run(["bluetoothctl", "trust", mac], timeout=5)
    run(["bluetoothctl", "connect", mac], timeout=15)
    return True, "Paired"


def bt_simple(verb, mac):
    if MOCK:
        return True, verb
    if not re.fullmatch(r"[0-9A-F:]{17}", mac) or verb not in ("connect", "disconnect", "remove"):
        return False, "Bad request"
    code, out = run(["bluetoothctl", verb, mac], timeout=15)
    return code == 0, out.strip().splitlines()[-1] if out.strip() else verb


# ---------------------------------------------------------------- tailscale
TS_LOGIN = {"proc": None, "url": None}


def tailscale_status():
    if MOCK:
        return {"installed": True, "state": "Running", "ip": "100.88.1.7", "name": "lantern",
                "peers": [{"name": "studio-rig", "ip": "100.101.4.22", "online": True, "os": "windows"},
                          {"name": "pixel-9", "ip": "100.70.2.3", "online": False, "os": "android"}]}
    if not shutil.which("tailscale"):
        return {"installed": False, "state": "NotInstalled", "peers": []}
    code, out = run(["tailscale", "status", "--json"], timeout=6)
    try:
        data = json.loads(out)
    except Exception:
        return {"installed": True, "state": "Stopped", "peers": []}
    self_ = data.get("Self") or {}
    peers = []
    for p in (data.get("Peer") or {}).values():
        ips = [ip for ip in p.get("TailscaleIPs", []) if "." in ip]
        peers.append({"name": p.get("HostName") or p.get("DNSName", "").split(".")[0],
                      "ip": ips[0] if ips else None, "online": bool(p.get("Online")),
                      "os": p.get("OS", "")})
    peers.sort(key=lambda p: (not p["online"], p["name"].lower()))
    ips = [ip for ip in self_.get("TailscaleIPs", []) if "." in ip]
    return {"installed": True, "state": data.get("BackendState", "Unknown"),
            "ip": ips[0] if ips else None, "name": self_.get("HostName"),
            "peers": peers, "login_url": TS_LOGIN["url"]}


def tailscale_login():
    """Start `tailscale up` and capture the auth URL so the TV can show a QR code."""
    if MOCK:
        TS_LOGIN["url"] = "https://login.tailscale.com/a/0123456789ab"
        return TS_LOGIN["url"]
    if TS_LOGIN["proc"] and TS_LOGIN["proc"].poll() is None:
        return TS_LOGIN["url"]
    TS_LOGIN["url"] = None
    # Keep the operator flag, or Tailscale would drop our permission to manage it.
    import getpass
    proc = subprocess.Popen(["tailscale", "up", f"--operator={getpass.getuser()}"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    TS_LOGIN["proc"] = proc

    def reader():
        for line in proc.stdout:
            m = re.search(r"https://login\.tailscale\.com/\S+", line)
            if m:
                TS_LOGIN["url"] = m.group(0)
        TS_LOGIN["url"] = None
    threading.Thread(target=reader, daemon=True).start()
    for _ in range(40):
        if TS_LOGIN["url"] or proc.poll() is not None:
            break
        time.sleep(0.25)
    return TS_LOGIN["url"]


def qr_svg(text):
    if MOCK and not shutil.which("qrencode"):
        return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" fill="#fff"/><rect x="1" y="1" width="3" height="3"/><rect x="6" y="1" width="3" height="3"/><rect x="1" y="6" width="3" height="3"/><rect x="5" y="5" width="1" height="1"/><rect x="7" y="7" width="2" height="1"/></svg>'
    code, out = run(["qrencode", "-t", "SVG", "-m", "1", "-o", "-", text], timeout=5)
    return out if code == 0 else ""


# ---------------------------------------------------------------- session control

def desktop_available():
    if MOCK:
        return True
    return any(Path(p).exists() for p in (
        "/etc/systemd/system/display-manager.service", "/usr/sbin/lightdm", "/usr/sbin/gdm3", "/usr/sbin/sddm"))


def hand_off(kind, argv=None):
    """Tell the session supervisor what to do next, then close the kiosk."""
    INTENT_ARGV.write_bytes(b"\0".join(a.encode() for a in (argv or [])))
    INTENT_KIND.write_text(kind)
    if not MOCK:
        # Small delay so the HTTP response gets back to the UI first.
        threading.Timer(0.3, lambda: run(["pkill", "-x", "cage"], timeout=3)).start()


def system_info():
    hostname = socket.gethostname()
    ip = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    wired = False
    try:
        for iface in Path("/sys/class/net").iterdir():
            if iface.name.startswith(("eth", "en")) and (iface / "operstate").read_text().strip() == "up":
                wired = True
    except Exception:
        pass
    if MOCK:
        wired = True
    return {"hostname": hostname, "ip": ip, "wired": wired, "desktop": desktop_available(),
            "moonlight": MOCK or bool(shutil.which(MOONLIGHT)),
            "pin_pairing": "--pin" in supported_pair_flags()}


_pair_flags = None


def supported_pair_flags():
    global _pair_flags
    if _pair_flags is None:
        if MOCK:
            _pair_flags = {"--pin"}
        else:
            _, out = run([MOONLIGHT, "pair", "--help"], timeout=10, env_extra=QT_HEADLESS)
            _pair_flags = set(re.findall(r"(--[a-z0-9-]+)", out))
    return _pair_flags


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "Lantern/1.0"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?")[0]
        try:
            if path == "/api/state":
                hosts = load_hosts()
                for h in hosts:
                    h["online"] = host_online(h["address"])
                return self.send_json({"hosts": hosts, "system": system_info(),
                                       "settings": load_settings(), "schema": SETTINGS_SCHEMA})
            if path == "/api/apps":
                from urllib.parse import parse_qs, urlparse
                address = parse_qs(urlparse(self.path).query).get("address", [""])[0]
                try:
                    return self.send_json({"apps": list_apps(address)})
                except RuntimeError as e:
                    return self.send_json({"apps": [], "error": str(e)}, 502)
            if path == "/api/pair":
                return self.send_json({k: PAIR[k] for k in ("pin", "address", "status", "message")})
            if path == "/api/discover":
                return self.send_json({"hosts": discover()})
            if path == "/api/bt":
                return self.send_json({"devices": bt_devices(), "scanning": time.time() < BT_SCAN["until"]})
            if path == "/api/tailscale":
                st = tailscale_status()
                if st.get("login_url"):
                    st["qr"] = qr_svg(st["login_url"])
                return self.send_json(st)
            return self.serve_static(path)
        except Exception as e:  # keep the UI alive no matter what
            return self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        path = self.path.split("?")[0]
        b = self.body()
        try:
            if path == "/api/launch":
                hosts = {h["address"]: h for h in load_hosts()}
                if b.get("address") not in hosts:
                    return self.send_json({"error": "Unknown host"}, 400)
                argv = [MOONLIGHT, "stream", *stream_flags(load_settings()), b["address"], b["app"]]
                hand_off("stream", argv)
                return self.send_json({"ok": True})
            if path == "/api/session":
                action = b.get("action")
                if action not in ("moonlight", "desktop", "shell", "reboot", "poweroff", "reload"):
                    return self.send_json({"error": "Unknown action"}, 400)
                if action == "desktop" and not desktop_available():
                    return self.send_json({"error": "No desktop installed"}, 400)
                hand_off(action, [MOONLIGHT] if action == "moonlight" else [])
                return self.send_json({"ok": True})
            if path == "/api/settings":
                current = load_settings()
                for s in SETTINGS_SCHEMA:
                    if s["key"] in b:
                        v = b[s["key"]]
                        if s["type"] == "bool":
                            v = bool(v)
                        elif s["type"] == "range":
                            v = max(s["min"], min(s["max"], int(v)))
                        elif s["type"] == "choice" and str(v) not in s["options"]:
                            continue
                        current[s["key"]] = v
                write_json(SETTINGS_FILE, current)
                return self.send_json({"settings": current})
            if path == "/api/hosts/pair":
                address = str(b.get("address", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,253}", address):
                    return self.send_json({"error": "That doesn't look like an address"}, 400)
                pin = start_pair(address, str(b.get("name") or address)[:40])
                return self.send_json({"pin": pin})
            if path == "/api/hosts/remove":
                save_hosts([h for h in load_hosts() if h["address"] != b.get("address")])
                return self.send_json({"ok": True})
            if path == "/api/hosts/rename":
                hosts = load_hosts()
                for h in hosts:
                    if h["address"] == b.get("address"):
                        h["name"] = str(b.get("name", h["name"]))[:40]
                save_hosts(hosts)
                return self.send_json({"ok": True})
            if path == "/api/bt/scan":
                bt_scan()
                return self.send_json({"ok": True})
            if path == "/api/bt/pair":
                ok, msg = bt_pair(b.get("mac", ""))
                return self.send_json({"ok": ok, "message": msg}, 200 if ok else 500)
            if path in ("/api/bt/connect", "/api/bt/disconnect", "/api/bt/remove"):
                ok, msg = bt_simple(path.rsplit("/", 1)[1], b.get("mac", ""))
                return self.send_json({"ok": ok, "message": msg}, 200 if ok else 500)
            if path == "/api/tailscale/login":
                url = tailscale_login()
                return self.send_json({"url": url, "qr": qr_svg(url) if url else ""})
            if path == "/api/tailscale/logout":
                if not MOCK:
                    run(["tailscale", "logout"], timeout=10)
                return self.send_json({"ok": True})
            return self.send_json({"error": "Not found"}, 404)
        except Exception as e:
            return self.send_json({"error": str(e)}, 500)

    def serve_static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        target = (UI_DIR / path.lstrip("/")).resolve()
        if not str(target).startswith(str(UI_DIR.resolve())) or not target.is_file():
            return self.send_json({"error": "Not found"}, 404)
        types = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css",
                 ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2"}
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", types.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    threading.Thread(target=supported_flags, daemon=True).start()  # warm the cache
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Lantern API on http://127.0.0.1:{PORT} (mock={MOCK})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
