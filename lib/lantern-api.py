#!/usr/bin/env python3
"""
Lantern API: a small local server that the TV launcher talks to.

It wraps the stock tools instead of replacing them:
  moonlight-qt   (pair / list / stream)
  BlueZ          (controller pairing, over D-Bus; see lantern_bt.py)
  evdev          (controller input for the UI; see lantern_input.py)
  tailscale      (remote play)
  avahi-browse   (finding Sunshine hosts on the LAN)

Standard library only, plus python3-dbus and python3-evdev when present.
Binds to 127.0.0.1 so nothing is exposed to the network.
Set LANTERN_MOCK=1 to run without any of those tools (UI development).
"""

import ipaddress
import json
import os
import queue
import random
import re
import selectors
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lantern_events import hub  # noqa: E402
import lantern_art  # noqa: E402
import lantern_bt  # noqa: E402
import lantern_cec  # noqa: E402
import lantern_display  # noqa: E402
import lantern_hci  # noqa: E402
import lantern_input  # noqa: E402
import lantern_power  # noqa: E402
import lantern_library  # noqa: E402
import lantern_fork  # noqa: E402
import lantern_mlupdate  # noqa: E402
import lantern_radio  # noqa: E402
import lantern_release  # noqa: E402
import lantern_speakers  # noqa: E402
import lantern_volume  # noqa: E402

PORT = int(os.environ.get("LANTERN_PORT", "8737"))
MOCK = os.environ.get("LANTERN_MOCK") == "1"
HOME = Path.home()
STATE_DIR = Path(os.environ.get("LANTERN_STATE", HOME / ".local/state/lantern"))
CONF_DIR = Path(os.environ.get("LANTERN_CONF", HOME / ".config/lantern"))
APP_DIR = Path(__file__).resolve().parent.parent
UI_DIR = Path(os.environ.get("LANTERN_UI", APP_DIR / "ui"))
HOSTS_FILE = CONF_DIR / "hosts.json"
FORGOTTEN_FILE = CONF_DIR / "forgotten.json"   # hosts the user removed; don't re-import them
SETTINGS_FILE = CONF_DIR / "settings.json"
PROFILES_FILE = CONF_DIR / "profiles.json"      # per-game stream overrides
STATE_FILE = CONF_DIR / "state.json"            # onboarding progress, selected host
UPDATE_TRIED_FILE = STATE_DIR / "update-tried.json"
SECRETS_FILE = CONF_DIR / "secrets.json"         # API keys, readable only by this user
ART_DIR = Path(os.environ.get("LANTERN_CACHE", HOME / ".cache/lantern")) / "art"
INTENT_KIND = STATE_DIR / "intent.kind"
INTENT_ARGV = STATE_DIR / "intent.argv"
MOONLIGHT = os.environ.get("LANTERN_MOONLIGHT", "moonlight-qt")
MOONLIGHT_CONF = Path(os.environ.get("LANTERN_MOONLIGHT_CONF",
                                     HOME / ".config/Moonlight Game Streaming Project/Moonlight.conf"))
PRIV = "/usr/local/lib/lantern/lantern-priv"
REPO = "MarkJabo/lantern"
UPDATE_LOG = Path("/run/lantern/update.log")

STATE_DIR.mkdir(parents=True, exist_ok=True)
CONF_DIR.mkdir(parents=True, exist_ok=True)
if MOCK:
    UPDATE_LOG = STATE_DIR / "update.log"


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- settings
# Each setting maps to a moonlight-qt command line flag. Flags the installed
# Moonlight build doesn't advertise in its --help are silently skipped, so a
# Moonlight update that renames something degrades gracefully instead of
# breaking the stream.
SETTINGS_SCHEMA = [
    # group, key, label, type, options/range, default, flag builder
    {"group": "Video", "key": "resolution", "label": "Resolution", "type": "choice",
     "options": ["1280x720", "1920x1080", "2560x1440", "3840x2160"], "default": "2560x1440",
     "flag": "--resolution", "hint": "Match your TV for the sharpest picture. 4K needs a fast PC and a network cable."},
    {"group": "Video", "key": "fps", "label": "Frame rate", "type": "choice",
     "options": ["30", "60", "90", "120"], "default": "120", "flag": "--fps",
     "hint": "Higher is smoother and quicker to respond. Lantern checks what your TV can show at this resolution and lowers the frame rate for a game if the TV can't keep up."},
    {"group": "Video", "key": "bitrate", "label": "Bitrate (Mbps)", "type": "range",
     "min": 5, "max": 150, "step": 5, "default": 150, "flag": "--bitrate", "scale": 1000,
     "hint": "Higher is sharper. With a network cable, try 30–50 at 1080p and 60–80 at 4K. Use less over Tailscale."},
    {"group": "Video", "key": "codec", "label": "Video codec", "type": "choice",
     "options": ["auto", "HEVC", "H.264", "AV1"], "default": "HEVC", "flag": "--video-codec",
     "hint": "The Pi 5 decodes HEVC in hardware. Leave it on HEVC unless something goes wrong."},
    {"group": "Video", "key": "decoder", "label": "Video decoder", "type": "choice",
     "options": ["auto", "hardware", "software"], "default": "auto", "flag": "--video-decoder"},
    {"group": "Video", "key": "vsync", "label": "V-Sync", "type": "bool", "default": False,
     "flag": "--vsync", "noflag": "--no-vsync", "hint": "Stops tearing. Turning it off can save a few milliseconds of lag."},
    {"group": "Video", "key": "frame_pacing", "label": "Frame pacing", "type": "bool", "default": False,
     "flag": "--frame-pacing", "noflag": "--no-frame-pacing",
     "hint": "Moonlight's frame pacing needs V-Sync, and on the Pi 5 it makes no measurable difference: Moonlight "
             "has no V-Sync timing source on the Pi's display path, so frames are shown the same way. Best left off."},
    {"group": "Video", "key": "hdr", "label": "HDR", "type": "bool", "default": True,
     "flag": "--hdr", "noflag": "--no-hdr"},
    {"group": "Audio", "key": "sound", "label": "Sound", "type": "choice",
     "options": list(lantern_speakers.SOUND_OPTIONS), "default": "stereo",
     "labels": {"stereo": "Stereo", "surround": "5.1 surround", "pcm71": "7.1 surround (PCM)"},
     "hints": {"stereo": "Two channels, with the least delay.",
               "surround": "Every speaker of your sound system, sent as Dolby Digital. Adds about 0.05 s of audio delay.",
               "pcm71": "Eight channels of uncompressed sound, for receivers that take it."},
     "hint": "Only what your TV can play is offered."},
    # What Moonlight gets: worked out from Sound when a game starts.
    {"group": "Audio", "key": "audio", "label": "", "type": "choice", "hidden": True,
     "options": ["stereo", "5.1-surround", "7.1-surround"], "default": "stereo", "flag": "--audio-config"},
    {"group": "Audio", "key": "audio_on_host", "label": "Also play sound on the PC", "type": "bool",
     "default": False, "flag": "--audio-on-host", "noflag": "--no-audio-on-host"},
    {"group": "Input", "key": "multi_controller", "label": "Separate players", "type": "bool",
     "default": True, "flag": "--multi-controller", "noflag": "--no-multi-controller",
     "hint": "On: when two or more controllers are in use as a game starts (each pressed something in the "
             "last 2 minutes), each one is its own player. Otherwise every controller controls player 1, so the "
             "controller you pick up, even mid-game, works in single-player games. Off: always player 1."},
    {"group": "Input", "key": "swap_buttons", "label": "Swap A/B and X/Y", "type": "bool",
     "default": False, "flag": "--swap-gamepad-buttons", "noflag": "--no-swap-gamepad-buttons",
     "hint": "For Nintendo-style layouts."},
    {"group": "Input", "key": "controller_idle", "label": "Turn off idle controllers", "type": "choice",
     "options": ["off", "5", "10", "15", "30"], "default": "10", "unit": "min",
     "hint": "Turns a Bluetooth controller off when nobody has touched it for this long on the home screen. "
             "Press its PS or Xbox button to turn it back on: that also wakes the TV and switches it to Lantern."},
    {"group": "Input", "key": "controller_idle_game", "label": "Turn off idle controllers in games", "type": "choice",
     "options": ["off", "30", "60"], "default": "off", "unit": "min",
     "hint": "The same during a game. Off by default, so a movie or a long cutscene never ends with a "
             "\"controller disconnected\" message in the game."},
    {"group": "Input", "key": "background_gamepad", "label": "Controller works in the background", "type": "bool",
     "default": False, "flag": "--background-gamepad", "noflag": "--no-background-gamepad"},
    {"group": "PC", "key": "game_optimization", "label": "Let the PC adjust game settings", "type": "bool",
     "default": False, "flag": "--game-optimization", "noflag": "--no-game-optimization"},
    {"group": "PC", "key": "quit_after", "label": "Close the game on the PC when you leave", "type": "bool",
     "default": False, "flag": "--quit-after", "noflag": "--no-quit-after"},
    {"group": "On screen", "key": "overlay", "label": "Performance overlay", "type": "bool",
     "default": False, "flag": "--performance-overlay", "noflag": "--no-performance-overlay",
     "hint": "Shows lag and dropped frames during a game. Turn it on or off mid-game with Ctrl+Alt+Shift+S."},
    # Lantern's own settings (no Moonlight flag)
    {"group": "Screen and power", "key": "screensaver", "label": "Screensaver", "type": "choice",
     "options": ["off", "2", "5", "10"], "default": "5", "unit": "min",
     "hint": "Fades the home screen into soft, slowly moving light when nobody's using it. Never during a game."},
    {"group": "Screen and power", "key": "sleep_after", "label": "Sleep when idle", "type": "choice",
     "options": ["off", "10", "20", "30", "60"], "default": "20", "unit": "min",
     "hint": "Turns the TV off only if Lantern turned it on and nobody has touched the TV since. Otherwise it just shows the screensaver."},
    {"group": "Screen and power", "key": "cec", "label": "Control the TV (HDMI-CEC)", "type": "bool", "default": True,
     "hint": "Turns the TV on and switches to Lantern when you pick up a controller, and turns it off when Lantern sleeps."},
    {"group": "Screen and power", "key": "standby_all", "label": "Turn off all HDMI devices on sleep", "type": "bool",
     "default": True,
     "hint": "When Lantern sleeps, a soundbar or receiver on the TV turns off too, and comes back on when Lantern wakes. Turn this off to only switch off the TV."},
    {"group": "Home screen", "key": "ui_scale", "label": "Interface size", "type": "choice",
     "options": ["standard", "large", "larger"], "default": "large",
     "hint": "How big text and buttons are on the TV."},
    {"group": "Home screen", "key": "sort", "label": "Sort games", "type": "choice",
     "options": ["recent", "most", "added", "az", "za"], "default": "recent",
     "hint": "How the shelf is ordered. Favorites always come first. Also on the Sort chip above the games."},
    {"group": "Home screen", "key": "shelf_genres", "label": "Genre rows", "type": "bool", "default": True,
     "hint": "Rows of games by genre under the main shelf, from Steam's store. Games Steam doesn't know stay in the main row."},
    {"group": "Home screen", "key": "clock", "label": "Clock", "type": "choice",
     "options": ["12-hour", "24-hour"], "default": "12-hour",
     "hint": "12-hour shows 12:27; 24-hour shows 00:27."},
    {"group": "Home screen", "key": "art", "label": "Download game art", "type": "bool", "default": True,
     "hint": "Shows real covers: from your PC first, then Steam, then SteamGridDB if you add a key. Art is saved on the Pi."},
    {"group": "Home screen", "key": "reduce_motion", "label": "Reduce motion", "type": "bool", "default": False,
     "hint": "Stops the background glow from moving and the colours on game tiles from drifting."},
    # Remembered, not shown: the shelf's All / Favorites chips set it.
    {"group": "Home screen", "key": "shelf_view", "label": "Shelf", "type": "choice", "options": ["all", "favorites"],
     "default": "all", "hidden": True},
    {"group": "Sounds", "key": "ui_sounds", "label": "UI sounds", "type": "bool", "default": True,
     "hint": "Soft sounds when you move, select and go back on the home screen. Never during a game or while Lantern sleeps."},
    {"group": "Sounds", "key": "sounds_volume", "label": "Sounds volume", "type": "range", "min": 10, "max": 100,
     "step": 10, "default": 40, "hint": "How loud UI sounds are, compared with everything else."},
    {"group": "Sounds", "key": "sound_style", "label": "Sound style", "type": "choice",
     "options": ["wood", "glass", "synth"], "default": "wood",
     "hint": "Warm wood: soft mallet taps. Soft glass: small, clear chimes. Muted synth: round, low-key tones. Listen to all of them under More → UI sounds."},
    {"group": "Updates", "key": "auto_update", "label": "Automatic updates", "type": "bool", "default": True,
     "hint": "Installs new Lantern releases while it's asleep, or after 2 hours untouched when sleep is off. Never during a game."},
    {"group": "Updates", "key": "moonlight_auto_update", "label": "Update Moonlight automatically", "type": "bool",
     "default": True,
     "hint": "A new Moonlight version goes in a week after it comes out, at the same quiet times. If games then fail on it, Lantern goes back to the version you had."},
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
    out = {s["key"]: saved.get(s["key"], s["default"]) for s in SETTINGS_SCHEMA}
    out["sound"] = lantern_speakers.migrate_sound(saved)
    return out


def clean_setting(s, v):
    """Validate one value against its schema entry. Returns (ok, value)."""
    if s["type"] == "bool":
        return True, bool(v)
    if s["type"] == "range":
        try:
            return True, max(s["min"], min(s["max"], int(v)))
        except (TypeError, ValueError):
            return False, None
    if s["type"] == "choice":
        return (str(v) in s["options"]), str(v)
    return False, None


def load_secret(name):
    return read_json(SECRETS_FILE, {}).get(name) or None


def save_secret(name, value):
    data = read_json(SECRETS_FILE, {})
    if value:
        data[name] = value
    else:
        data.pop(name, None)
    SECRETS_FILE.touch(mode=0o600)
    os.chmod(SECRETS_FILE, 0o600)
    write_json(SECRETS_FILE, data)
    os.chmod(SECRETS_FILE, 0o600)


def load_state():
    return read_json(STATE_FILE, {})


def save_state(**kw):
    st = load_state()
    st.update(kw)
    write_json(STATE_FILE, st)
    return st


# ---------------------------------------------------------------- per-game profiles
# Overrides for resolution / fps / bitrate / HDR, per host and game. They live
# in ~/.config/lantern/profiles.json on the Pi only.
PROFILE_KEYS = ("resolution", "fps", "bitrate", "hdr", "vsync", "frame_pacing")


def _profile_host_key(address):
    for h in load_hosts():
        if h["address"] == address:
            return h.get("uuid") or address
    return address


def get_profiles(address):
    return read_json(PROFILES_FILE, {}).get(_profile_host_key(address), {})


def set_profile(address, app, values):
    schema = {s["key"]: s for s in SETTINGS_SCHEMA}
    clean = {}
    for k in PROFILE_KEYS:
        v = (values or {}).get(k)
        if v is None or v == "default":
            continue
        ok, v = clean_setting(schema[k], v)
        if ok:
            clean[k] = v
    v = (values or {}).get(lantern_fork.PROFILE_KEY)
    if v is not None and lantern_fork.clean(CONF_DIR, v)[0]:
        clean[lantern_fork.PROFILE_KEY] = v
    allp = read_json(PROFILES_FILE, {})
    host = allp.setdefault(_profile_host_key(address), {})
    if clean:
        host[app[:200]] = clean
    else:
        host.pop(app, None)
    if not host:
        allp.pop(_profile_host_key(address), None)
    write_json(PROFILES_FILE, allp)
    return clean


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
    # As in Moonlight: frame pacing only applies with V-Sync on (Moonlight
    # itself uses vsync && framePacing, and its settings grey the option out).
    settings = dict(settings, frame_pacing=bool(settings.get("frame_pacing")) and bool(settings.get("vsync")))
    known = supported_flags()
    # If --help gave us nothing, only pass the flags every version has had.
    safe_core = {"--resolution", "--fps", "--bitrate"}
    flags = []
    for s in SETTINGS_SCHEMA:
        if not s.get("flag"):
            continue  # a Lantern setting, not a Moonlight one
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


# ---------------------------------------------------------------- Moonlight's own config
# Moonlight keeps its client identity and hosts in a QSettings INI file. We
# read it (never write it) to learn which hosts Moonlight knows about and to
# borrow the client certificate for checking pairing status.
_QESC = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def qsettings_value(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        v = v[1:-1]
    m = re.match(r"^@ByteArray\((.*)\)$", v, re.S)
    s = m.group(1) if m else v
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n == "x":
                j = i + 2
                while j < len(s) and j < i + 6 and s[j] in "0123456789abcdefABCDEF":
                    j += 1
                out.append(chr(int(s[i + 2:j] or "0", 16)))
                i = j
                continue
            out.append(_QESC.get(n, n))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


_mlconf = {"mtime": None, "data": None}


def moonlight_conf():
    """{'cert': pem, 'key': pem, 'uniqueid': str, 'hosts': [...]}, cached by mtime."""
    try:
        mtime = MOONLIGHT_CONF.stat().st_mtime
    except OSError:
        return {"cert": None, "key": None, "uniqueid": None, "hosts": []}
    if _mlconf["mtime"] == mtime:
        return _mlconf["data"]
    general, hosts, section = {}, {}, None
    for line in MOONLIGHT_CONF.read_text(errors="replace").splitlines():
        if line.startswith("["):
            section = line.strip("[]")
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if section == "General":
            general[k] = v
        elif section == "hosts":
            m = re.match(r"^(\d+)\\(\w+)$", k)
            if m:
                hosts.setdefault(int(m.group(1)), {})[m.group(2)] = v
    out = []
    for _, h in sorted(hosts.items()):
        srv = qsettings_value(h.get("srvcert", ""))
        raw_mac = qsettings_value(h.get("mac", "")).encode("latin-1", "replace")
        mac = ":".join(f"{b:02x}" for b in raw_mac) if len(raw_mac) == 6 else ""
        out.append({"uuid": qsettings_value(h.get("uuid", "")), "name": qsettings_value(h.get("hostname", "")),
                    "mac": mac if mac and mac != "00:00:00:00:00:00" else "",
                    "manual": qsettings_value(h.get("manualaddress", "")),
                    "local": qsettings_value(h.get("localaddress", "")),
                    "remote": qsettings_value(h.get("remoteaddress", "")),
                    "has_cert": "BEGIN CERTIFICATE" in srv})
    data = {"cert": qsettings_value(general["certificate"]) if "certificate" in general else None,
            "key": qsettings_value(general["key"]) if "key" in general else None,
            "uniqueid": qsettings_value(general.get("uniqueid", "")) or "0123456789ABCDEF",
            "hosts": out}
    _mlconf.update(mtime=mtime, data=data)
    return data


_client_ctx = {"key": None, "ctx": None}


def client_ssl_context():
    """TLS context presenting Moonlight's client certificate, or None before Moonlight made one."""
    conf = moonlight_conf()
    if not conf["cert"] or not conf["key"]:
        return None
    ident = (conf["cert"], conf["key"])
    if _client_ctx["key"] == ident:
        return _client_ctx["ctx"]
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # hosts use self-signed certs; we only want to know if they accept *us*
    with tempfile.TemporaryDirectory() as d:
        cf, kf = Path(d, "c.pem"), Path(d, "k.pem")
        cf.write_text(conf["cert"])
        kf.touch(mode=0o600)
        kf.write_text(conf["key"])
        ctx.load_cert_chain(str(cf), str(kf))
    _client_ctx.update(key=ident, ctx=ctx)
    return ctx


def _http_host(address):
    return f"[{address}]" if ":" in address and not address.startswith("[") else address


def serverinfo(address, timeout=1.5):
    """Unauthenticated GameStream serverinfo over HTTP (Sunshine and Apollo answer it). dict or None."""
    try:
        with urllib.request.urlopen(f"http://{_http_host(address)}:47989/serverinfo", timeout=timeout) as r:
            xml = r.read(65536).decode(errors="replace")
    except Exception:
        return None
    if "<root" not in xml:
        return None

    def tag(t):
        m = re.search(rf"<{t}>([^<]*)</{t}>", xml)
        return m.group(1).strip() if m else ""
    return {"hostname": tag("hostname"), "uuid": tag("uniqueid"), "state": tag("state"),
            "version": tag("appversion"), "mac": tag("mac")}


def is_paired(address, timeout=2.0):
    """Ask the host itself over HTTPS with Moonlight's client cert.

    True: it accepts us. False: it answered but doesn't know us (401). None: can't tell.
    This is the only reliable test: Moonlight stores the server cert early in
    the handshake, so a cert in Moonlight.conf doesn't prove pairing finished.
    """
    ctx = client_ssl_context()
    if ctx is None:
        return False
    uid = moonlight_conf()["uniqueid"]
    try:
        with urllib.request.urlopen(f"https://{_http_host(address)}:47984/serverinfo?uniqueid={uid}",
                                    context=ctx, timeout=timeout) as r:
            xml = r.read(65536).decode(errors="replace")
    except ssl.SSLError:
        return False
    except Exception:
        return None
    m = re.search(r'status_code="(\d+)"', xml)
    if m and m.group(1) == "401":
        return False
    if m and m.group(1) != "200":
        return None
    # The game running on the host right now (0 = none).
    cur = re.search(r"<currentgame>(\d+)</currentgame>", xml)
    if cur:
        HOST_RUNNING[address] = int(cur.group(1))
    # Hosts only reveal their MAC (for Wake-on-LAN) to paired clients, over HTTPS.
    mac = re.search(r"<mac>([0-9A-Fa-f:]{17})</mac>", xml)
    if mac and mac.group(1) != "00:00:00:00:00:00":
        HOST_MACS[address] = mac.group(1).lower()
    ps = re.search(r"<PairStatus>(\d)</PairStatus>", xml)
    return ps.group(1) == "1" if ps else True


HOST_MACS = {}  # address -> MAC learned from the host itself
HOST_RUNNING = {}  # address -> id of the app running on the host (0 = none)
APP_IDS = {}  # address -> {app name: app id}


def host_https(address, path, timeout=4, limit=4 << 20):
    """GET a paired-only GameStream endpoint with Moonlight's client certificate."""
    ctx = client_ssl_context()
    if ctx is None:
        raise RuntimeError("not paired")
    uid = moonlight_conf()["uniqueid"]
    sep = "&" if "?" in path else "?"
    url = f"https://{_http_host(address)}:47984{path}{sep}uniqueid={uid}"
    with urllib.request.urlopen(url, context=ctx, timeout=timeout) as r:
        return r.read(limit)


def host_applist(address):
    """[(id, name)] from the host's paired app list, or None if it can't be read."""
    try:
        xml = host_https(address, "/applist").decode(errors="replace")
    except Exception:
        return None
    apps = []
    for m in re.finditer(r"<App>(.*?)</App>", xml, re.S):
        title = re.search(r"<AppTitle>([^<]*)</AppTitle>", m.group(1))
        ident = re.search(r"<ID>(\d+)</ID>", m.group(1))
        if title and ident:
            name = title.group(1).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">") \
                .replace("&quot;", '"').replace("&apos;", "'")
            apps.append((int(ident.group(1)), name))
    return apps


def host_boxart(address, app_id):
    """The cover the host serves for an app (what classic Moonlight shows)."""
    return host_https(address, f"/appasset?appid={app_id}&AssetType=2&AssetIdx=0", timeout=8)


def running_app(address):
    """{"id", "name"} of the game running on the host, or None."""
    rid = HOST_RUNNING.get(address) or 0
    if not rid:
        return None
    name = next((n for n, i in APP_IDS.get(address, {}).items() if i == rid), None)
    return {"id": rid, "name": name}


def tcp_open(address, port, timeout=1.0):
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- hosts
HOSTS_LOCK = threading.RLock()


def load_hosts():
    return read_json(HOSTS_FILE, [])


def save_hosts(hosts):
    write_json(HOSTS_FILE, hosts)


def host_id(name, address):
    return re.sub(r"[^a-z0-9]+", "-", (name or address).lower()).strip("-") or address


def remember_host(address, name, uuid=None):
    with HOSTS_LOCK:
        hosts = load_hosts()
        for h in hosts:
            if h["address"] == address or (uuid and h.get("uuid") == uuid):
                changed = False
                if uuid and h.get("uuid") != uuid:
                    h["uuid"] = uuid
                    changed = True
                if h["address"] != address:
                    h["address"] = address
                    changed = True
                if changed:
                    save_hosts(hosts)
                break
        else:
            entry = {"id": host_id(name, address), "name": name or address, "address": address}
            if uuid:
                entry["uuid"] = uuid
            hosts.append(entry)
            save_hosts(hosts)
        forgotten = read_json(FORGOTTEN_FILE, [])
        keep = [f for f in forgotten if f not in (address, uuid)]
        if keep != forgotten:
            write_json(FORGOTTEN_FILE, keep)
    STATUS.poke()


def forget_host(address):
    with HOSTS_LOCK:
        hosts = load_hosts()
        gone = [h for h in hosts if h["address"] == address]
        save_hosts([h for h in hosts if h["address"] != address])
        forgotten = read_json(FORGOTTEN_FILE, [])
        for h in gone:
            for v in (h["address"], h.get("uuid")):
                if v and v not in forgotten:
                    forgotten.append(v)
        write_json(FORGOTTEN_FILE, forgotten)


def import_moonlight_hosts():
    """Add hosts Moonlight knows (paired via classic Moonlight, or a pairing we
    missed) to hosts.json, unless the user removed them in Lantern."""
    if MOCK:
        return
    try:
        conf = moonlight_conf()
    except Exception as e:
        log(f"moonlight.conf: {e}")
        return
    with HOSTS_LOCK:
        hosts = load_hosts()
        forgotten = set(read_json(FORGOTTEN_FILE, []))
        known = {h["address"] for h in hosts} | {h.get("uuid") for h in hosts if h.get("uuid")}
        added = False
        for mh in conf["hosts"]:
            if not mh["has_cert"]:
                continue
            addrs = {a for a in (mh["manual"], mh["local"]) if a}
            if not addrs or (addrs | {mh["uuid"]}) & (known | forgotten):
                continue
            address = mh["manual"] or mh["local"]
            entry = {"id": host_id(mh["name"], address), "name": mh["name"] or address, "address": address}
            if mh["uuid"]:
                entry["uuid"] = mh["uuid"]
            hosts.append(entry)
            known |= addrs | {mh["uuid"]}
            added = True
            log(f"imported host {entry['name']} ({address}) from Moonlight")
        if added:
            save_hosts(hosts)
    if added:
        STATUS.poke()


class HostStatus(threading.Thread):
    """Checks every saved host in the background every few seconds, so
    /api/state never waits on the network."""

    INTERVAL = 5

    def __init__(self):
        super().__init__(daemon=True, name="host-status")
        self.cache = {}  # address -> {"online", "paired", "hostname", "checked"}
        self.wake = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=8)

    def poke(self):
        self.wake.set()

    def get(self, address):
        return self.cache.get(address)

    def check(self, address):
        if MOCK:
            online = address != "10.0.0.99"
            return {"online": online, "paired": True if online else None, "hostname": None, "checked": time.time()}
        info = serverinfo(address, 1.5)
        online = info is not None or tcp_open(address, 47984, 1.0)
        paired = is_paired(address) if online else None
        if not online or not paired:
            HOST_RUNNING.pop(address, None)
        rid = HOST_RUNNING.get(address)
        if rid and rid not in APP_IDS.get(address, {}).values():
            listed = host_applist(address)  # learn the running game's name
            if listed:
                APP_IDS[address] = {name: i for i, name in listed}
        return {"online": online, "paired": paired, "hostname": (info or {}).get("hostname"),
                "uuid": (info or {}).get("uuid"), "running": HOST_RUNNING.get(address, 0) if paired else 0,
                "checked": time.time()}

    def run(self):
        while True:
            try:
                import_moonlight_hosts()
                hosts = load_hosts()
                addrs = [h["address"] for h in hosts]
                results = dict(zip(addrs, self.pool.map(self.check, addrs)))
                changed = any((self.cache.get(a) or {}).get(k) != r.get(k)
                              for a, r in results.items() for k in ("online", "paired", "running"))
                # Hosts added by typing an IP get their real name once we hear from them.
                with HOSTS_LOCK:
                    fresh = load_hosts()
                    renamed = False
                    for h in fresh:
                        r = results.get(h["address"]) or {}
                        if h.get("name") == h["address"] and r.get("hostname"):
                            h["name"] = r["hostname"]
                            renamed = True
                        if r.get("uuid") and not h.get("uuid"):
                            h["uuid"] = r["uuid"]
                            renamed = True
                        mac = HOST_MACS.get(h["address"])
                        if mac and h.get("mac") != mac:
                            h["mac"] = mac  # for Wake-on-LAN later
                            renamed = True
                    if renamed:
                        save_hosts(fresh)
                        changed = True
                self.cache = results
                if changed:
                    hub.publish("hosts", {"hosts": hosts_with_status()})
            except Exception as e:
                log(f"host status: {e}")
            # Asleep: check rarely. Nobody's looking, and it keeps the network quiet.
            self.wake.wait(60 if POWER.state == "asleep" else self.INTERVAL)
            self.wake.clear()


STATUS = HostStatus()


def hosts_with_status():
    out = []
    for h in load_hosts():
        st = STATUS.get(h["address"])
        out.append(dict(h, online=st["online"] if st else None, paired=st["paired"] if st else None,
                        running=running_app(h["address"]) if st else None, checked=bool(st)))
    return out


def list_apps(address):
    if MOCK:
        time.sleep(0.4)
        apps = ["Desktop", "Steam Big Picture", "Elden Ring", "Hades II", "Balatro",
                "Cyberpunk 2077", "Hollow Knight: Silksong", "Forza Horizon 5", "Outer Wilds"]
        APP_IDS[address] = {a: 1000 + i for i, a in enumerate(apps)}
        return apps
    # The paired HTTPS app list gives ids too (for the running game and box art).
    listed = host_applist(address)
    if listed is not None:
        APP_IDS[address] = {name: i for i, name in listed}
        return [name for _, name in listed]
    # Plain `list`, one app per line. (`list --csv` in Moonlight 6.2 hangs after
    # printing and ignores SIGTERM, which made every game list take 20 s.)
    code, out = run([MOONLIGHT, "list", address], timeout=15, env_extra=QT_HEADLESS)
    lines = [ln.strip() for ln in out.splitlines()
             if ln.strip() and not re.match(r"^\d\d:\d\d:\d\d - ", ln) and not ln.lower().startswith(("qt.", "qt "))]
    if code != 0:
        raise RuntimeError((lines[-1] if lines else "Could not reach host")[-300:])
    apps = []
    for name in lines:
        if name not in apps:
            apps.append(name)
    return apps


# ---------------------------------------------------------------- host pairing
# `moonlight-qt pair` reports its result only through a Qt dialog that waits
# for a click, so under QT_QPA_PLATFORM=offscreen it never prints a result and
# never exits. Instead we watch from outside: while it runs we ask the host
# (HTTPS + Moonlight's client cert) whether it accepts us yet. The moment it
# does, pairing is done; we stop the process and save the host.
PAIR = {"proc": None, "pin": None, "address": None, "name": None, "status": "idle", "message": "", "log": []}
PAIR_LOCK = threading.Lock()
PAIR_TIMEOUT = 180


def _pair_finish(proc, status, message=""):
    if PAIR["proc"] is not proc and proc is not None:
        return
    PAIR["status"], PAIR["message"] = status, message
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            proc.kill()
    hub.publish("pair", {k: PAIR[k] for k in ("address", "status", "message")})


def start_pair(address, name):
    with PAIR_LOCK:
        old = PAIR["proc"]
        if old and old.poll() is None:
            PAIR["proc"] = None
            try:
                os.killpg(old.pid, signal.SIGTERM)
            except Exception:
                old.kill()
        PAIR.update(pin=None, address=address, name=name, status="checking", message="", proc=None, log=[])
        if MOCK:
            pin = f"{random.randint(0, 9999):04d}"
            PAIR.update(pin=pin, status="waiting")

            def fake():
                time.sleep(6)
                PAIR["status"] = "paired"
                remember_host(address, name)
            threading.Thread(target=fake, daemon=True).start()
            return {"pin": pin}
        # Already paired (e.g. via classic Moonlight)? Then there's nothing to do.
        info = serverinfo(address, 2.0)
        if info and is_paired(address) is True:
            if info.get("hostname") and (not name or name == address):
                name = info["hostname"]
            remember_host(address, name, info.get("uuid"))
            PAIR.update(status="paired", message="Already paired", name=name)
            return {"pin": None, "already": True, "name": name}
        if info and info.get("hostname") and (not name or name == address):
            name = info["hostname"]
            PAIR["name"] = name
        pin = f"{random.randint(0, 9999):04d}"
        env = dict(os.environ, **QT_HEADLESS)
        proc = subprocess.Popen([MOONLIGHT, "pair", address, "--pin", pin],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                                env=env, start_new_session=True)
        PAIR.update(pin=pin, status="waiting", proc=proc)
        uuid = (info or {}).get("uuid")
        threading.Thread(target=_pair_reader, args=(proc,), daemon=True).start()
        threading.Thread(target=_pair_watch, args=(proc, address, name, uuid), daemon=True).start()
        return {"pin": pin, "name": name}


def _pair_reader(proc):
    """Stream moonlight-qt's log line by line; it's the only clue to failures."""
    with open(STATE_DIR / "pair.log", "w") as f:
        for line in proc.stdout:
            line = line.rstrip()
            if "Sent WoL packet" in line:
                continue
            f.write(line + "\n")
            f.flush()
            if PAIR["proc"] is not proc:
                continue
            PAIR["log"] = (PAIR["log"] + [line])[-40:]
            low = line.lower()
            if "pairing with server generation" in low:
                PAIR["reached"] = True
            # On a wrong PIN (or a cancel in Sunshine) Moonlight unpairs to clean up.
            if "/unpair?" in low:
                _pair_finish(proc, "failed", "The PIN didn't match, or pairing was cancelled on the PC. Try again.")
            elif "failed to" in low and "pair" in low and "operationcancelederror" not in low:
                PAIR["last_error"] = line.split(" - ", 1)[-1][:200]


def _pair_watch(proc, address, name, uuid):
    PAIR["reached"] = False
    PAIR["last_error"] = None
    started = time.time()
    while PAIR["proc"] is proc and PAIR["status"] == "waiting":
        time.sleep(1.0)
        if PAIR["proc"] is not proc or PAIR["status"] != "waiting":
            return
        if is_paired(address, timeout=1.5) is True:
            remember_host(address, name, uuid)
            log(f"paired with {name} ({address})")
            _pair_finish(proc, "paired")
            return
        if proc.poll() is not None:
            time.sleep(0.5)
            if is_paired(address, timeout=2) is True:
                remember_host(address, name, uuid)
                _pair_finish(proc, "paired")
            else:
                _pair_finish(proc, "failed", PAIR.get("last_error") or "Moonlight stopped before pairing finished.")
            return
        waited = time.time() - started
        if waited > 15 and not PAIR.get("reached"):
            _pair_finish(proc, "failed", f"Couldn't reach {address}. Check that the PC is on and Sunshine is running.")
            return
        if waited > PAIR_TIMEOUT:
            _pair_finish(proc, "failed", "Timed out waiting for the PIN. Try again when you're at your PC.")
            return


def cancel_pair():
    with PAIR_LOCK:
        proc = PAIR["proc"]
        if proc:
            _pair_finish(proc, "idle")
        PAIR["proc"] = None


# ---------------------------------------------------------------- discovery

def local_networks():
    """The IPv4 networks this machine is on (not loopback / Tailscale)."""
    nets = []
    code, out = run(["ip", "-4", "-o", "addr", "show", "scope", "global"], timeout=3)
    for m in re.finditer(r"\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", out):
        iface, ip, prefix = m.group(1), m.group(2), int(m.group(3))
        if iface.startswith(("tailscale", "docker", "veth", "br-", "virbr")):
            continue
        try:
            net = ipaddress.ip_network(f"{ip}/{max(prefix, 22)}", strict=False)
        except ValueError:
            continue
        if net.is_private and net not in [n for n, _ in nets]:
            nets.append((net, ip))
    return nets


def scan_subnet(budget=2.2):
    """Find GameStream hosts by trying TCP 47989 on every address of our own
    /24 (up to /22). Non-blocking connects, so the whole sweep takes ~1s."""
    candidates = []
    mine = set()
    for net, ip in local_networks():
        mine.add(ip)
        candidates += [str(h) for h in net.hosts()]
    candidates = [c for c in dict.fromkeys(candidates) if c not in mine]
    if not candidates:
        return []
    start = time.monotonic()
    deadline = start + budget * 0.55
    open_hosts = []
    batch = 256  # stay under the default 1024 file-descriptor limit
    for i in range(0, len(candidates), batch):
        if time.monotonic() >= deadline:
            break
        sel = selectors.DefaultSelector()
        socks = []
        for addr in candidates[i:i + batch]:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setblocking(False)
            try:
                s.connect_ex((addr, 47989))
            except OSError:
                s.close()
                continue
            sel.register(s, selectors.EVENT_WRITE, addr)
            socks.append(s)
        chunk_end = min(deadline, time.monotonic() + 0.45)
        while sel.get_map() and time.monotonic() < chunk_end:
            for key, _ in sel.select(timeout=max(0.01, chunk_end - time.monotonic())):
                s = key.fileobj
                if s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
                    open_hosts.append(key.data)
                sel.unregister(s)
        for s in socks:
            s.close()
        sel.close()
    found = []
    remaining = max(0.6, budget - (time.monotonic() - start))
    with ThreadPoolExecutor(max_workers=16) as pool:
        for addr, info in zip(open_hosts, pool.map(lambda a: serverinfo(a, min(1.2, remaining)), open_hosts)):
            if info:
                found.append({"name": info["hostname"] or addr, "address": addr, "via": "lan",
                              "uuid": info["uuid"]})
    return found


def mdns_hosts():
    code, out = run(["avahi-browse", "-rpt", "_nvstream._tcp"], timeout=3)
    found = []
    for line in out.splitlines():
        parts = line.split(";")
        if parts[0] == "=" and len(parts) > 7 and parts[2] == "IPv4":
            entry = {"name": parts[3], "address": parts[7], "via": "lan"}
            if entry not in found:
                found.append(entry)
    return found


def discover():
    """Sunshine hosts on the LAN (mDNS + a quick subnet sweep) plus Tailscale peers. ~3s max."""
    if MOCK:
        time.sleep(0.8)
        return [{"name": "GAMING-PC", "address": "192.168.1.40", "via": "lan"},
                {"name": "studio-rig", "address": "100.101.4.22", "via": "tailscale", "online": True}]
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_mdns = pool.submit(mdns_hosts)
        f_scan = pool.submit(scan_subnet)
        f_ts = pool.submit(tailscale_status)
        results = {}
        for name, f in (("mdns", f_mdns), ("scan", f_scan), ("ts", f_ts)):
            try:
                results[name] = f.result(timeout=4)
            except Exception as e:
                log(f"discover/{name}: {e}")
                results[name] = [] if name != "ts" else {}
    found, seen = [], set()
    # The sweep has the real hostname and uuid; mDNS fills in anything the sweep missed.
    for e in results["scan"] + results["mdns"]:
        if e["address"] in seen:
            continue
        seen.add(e["address"])
        found.append(e)
    for p in results["ts"].get("peers", []):
        if p.get("ip") and p["ip"] not in seen:
            found.append({"name": p["name"], "address": p["ip"], "via": "tailscale",
                          "online": p.get("online", False), "os": p.get("os", "")})
    return found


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
        return {"installed": True, "state": "Stopped", "peers": [], "login_url": TS_LOGIN["url"]}
    # Signed out, Tailscale reports `null` for most lists; treat every one as optional.
    self_ = data.get("Self") or {}
    peers = []
    for p in (data.get("Peer") or {}).values():
        ips = [ip for ip in (p.get("TailscaleIPs") or []) if "." in ip]
        peers.append({"name": p.get("HostName") or (p.get("DNSName") or "").split(".")[0] or "?",
                      "ip": ips[0] if ips else None, "online": bool(p.get("Online")),
                      "os": p.get("OS") or ""})
    peers.sort(key=lambda p: (not p["online"], p["name"].lower()))
    ips = [ip for ip in (self_.get("TailscaleIPs") or []) if "." in ip]
    return {"installed": True, "state": data.get("BackendState") or "Unknown",
            "ip": ips[0] if ips else None, "name": self_.get("HostName"),
            "peers": peers, "login_url": TS_LOGIN["url"] or data.get("AuthURL") or None}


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


# ---------------------------------------------------------------- updates

def installed_version():
    ver = (APP_DIR / "VERSION").read_text().strip() if (APP_DIR / "VERSION").exists() else "dev"
    commit = (APP_DIR / "COMMIT").read_text().strip() if (APP_DIR / "COMMIT").exists() else ""
    if not commit and (APP_DIR / ".git").exists():
        _, out = run(["git", "-C", str(APP_DIR), "rev-parse", "HEAD"], timeout=3)
        commit = out.strip() if re.fullmatch(r"[0-9a-f]{40}", out.strip()) else ""
    return ver, commit


_latest = {"at": 0, "data": None}


def latest_version(force=False):
    if not force and _latest["data"] and time.time() - _latest["at"] < 600:
        return _latest["data"]
    if MOCK:
        data = {"channel": "stable", "ref": "v0.9.0", "version": "0.9.0",
                "commit": "f00dfacecafe0000000000000000000000000000", "error": None}
    else:
        # The channel decides: the newest release (stable) or a branch's newest commit.
        data = lantern_release.resolve()
    _latest.update(at=time.time(), data=data)
    return data


def update_state():
    lines = []
    try:
        lines = UPDATE_LOG.read_text(errors="replace").splitlines()[-30:]
    except OSError:
        pass
    state = "idle"
    for ln in lines:
        if ln.startswith("STEP "):
            state = "running"
        elif ln.startswith("DONE"):
            state = "done"
        elif ln.startswith("FAIL"):
            state = "failed"
    steps = [ln[5:] for ln in lines if ln.startswith("STEP ")]
    fail = next((ln[5:] for ln in reversed(lines) if ln.startswith("FAIL ")), "")
    return {"state": state, "step": steps[-1] if steps else "", "message": fail, "log": lines[-8:]}


def start_update(auto=False):
    """auto: Lantern's own automatic update; lantern-priv then installs only something newer."""
    if MLUPDATE.busy:
        return False, "Moonlight is being updated. Try again in a few minutes."
    if MOCK:
        def fake():
            UPDATE_LOG.parent.mkdir(parents=True, exist_ok=True)
            with open(UPDATE_LOG, "w") as f:
                for s in ("Checking for the latest version", "Downloading", "Installing files", "Restarting"):
                    f.write(f"STEP {s}\n")
                    f.flush()
                    time.sleep(1.2)
                f.write("DONE mock\n")
        threading.Thread(target=fake, daemon=True).start()
        return True, "started"
    code, out = run(["sudo", "-n", PRIV, "update", *(["--auto"] if auto else [])], timeout=20)
    if code != 0:
        return False, out.strip().splitlines()[-1] if out.strip() else "Update couldn't start"
    return True, "started"


# ---------------------------------------------------------------- Wake-on-LAN

def is_tailscale_ip(address):
    try:
        return ipaddress.ip_address(address) in ipaddress.ip_network("100.64.0.0/10")
    except ValueError:
        return False


def host_mac(address):
    for h in load_hosts():
        if h["address"] == address and h.get("mac"):
            return h["mac"]
    if address in HOST_MACS:
        return HOST_MACS[address]
    try:
        for mh in moonlight_conf()["hosts"]:
            if address in (mh["manual"], mh["local"]) and mh.get("mac"):
                return mh["mac"]
    except Exception:
        pass
    return None


def wake_on_lan(address):
    """Send a magic packet for a host. Returns (ok, message)."""
    if is_tailscale_ip(address):
        return False, "Wake-on-LAN only works when the PC is on the same home network as Lantern."
    mac = host_mac(address)
    if not mac:
        return False, ("Lantern doesn't know this PC's network card yet. Turn the PC on once while Lantern "
                       "is running, and it will remember.")
    if MOCK:
        return True, "Wake-up signal sent"
    packet = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
    targets = {"255.255.255.255"}
    for net, _ in local_networks():
        targets.add(str(net.broadcast_address))
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for t in targets:
            try:
                sock.sendto(packet, (t, 9))
                sent += 1
            except OSError:
                pass
    log(f"wake-on-lan: {address} ({mac}) via {', '.join(sorted(targets))}")
    return sent > 0, "Wake-up signal sent" if sent else "Couldn't send the wake-up signal"


def selected_host():
    hosts = load_hosts()
    sel = load_state().get("selected_host")
    return next((h for h in hosts if h["address"] == sel), hosts[0] if hosts else None)


def wake_selected_host():
    h = selected_host()
    if not h:
        return
    st = STATUS.get(h["address"])
    if st and not st.get("online") and not is_tailscale_ip(h["address"]):
        wake_on_lan(h["address"])


# ---------------------------------------------------------------- update checks
UPDATE = {"available": False, "latest": None, "checked": 0}


def check_updates(force=False):
    ver, commit = installed_version()
    latest = latest_version(force=force)
    avail = lantern_release.update_available(ver, commit, latest)
    changed = avail != UPDATE["available"] or (latest.get("commit") != (UPDATE["latest"] or {}).get("commit"))
    UPDATE.update(available=avail, latest=latest, checked=time.time())
    if changed:
        hub.publish("update", update_summary())
    return UPDATE


def update_summary():
    ver, commit = installed_version()
    latest = UPDATE["latest"] or {}
    return {"available": UPDATE["available"], "version": ver, "commit": commit[:7],
            "latest_version": latest.get("version"), "latest_commit": (latest.get("commit") or "")[:7],
            "channel": lantern_release.read_channel(), "moonlight": MLUPDATE.status()}


def update_check_loop():
    time.sleep(60)  # let boot finish first
    while True:
        try:
            check_updates(force=True)
        except Exception as e:
            log(f"update check: {e!r}")
        try:
            if not MOCK and MLUPDATE.try_begin():
                try:
                    MLUPDATE.check()  # weekly; it keeps its own time
                finally:
                    MLUPDATE.end()
        except Exception as e:
            log(f"moonlight update check: {e!r}")
        time.sleep(6 * 3600)


def lantern_update_due():
    """The latest version to install automatically, or None. One attempt per version per day."""
    if not UPDATE["available"] or not load_settings().get("auto_update", True):
        return None
    latest = UPDATE["latest"] or {}
    key = latest.get("commit") or latest.get("ref")
    tried = read_json(UPDATE_TRIED_FILE, {})
    if not key or (tried.get("commit") == key and time.time() - tried.get("t", 0) < 86400):
        return None  # a failing update can't loop
    if update_state()["state"] == "running":
        return None
    return key


def maybe_auto_update(why="asleep"):
    """Called by the power manager when nobody is using Lantern: asleep ("asleep"),
    idle past the sleep time with the TV left alone ("dormant"), or untouched for
    a long time with sleep off ("idle"). Installs a pending update once."""
    if MLUPDATE.busy:
        return
    key = lantern_update_due()
    if key:
        check_updates(force=True)  # the channel may have changed since the last check
        key = lantern_update_due()
    if not key:
        # Nothing for Lantern (or not today): Moonlight's turn.
        if not MOCK and MLUPDATE.due() and MLUPDATE.try_begin():
            threading.Thread(target=MLUPDATE.maybe_install, args=(selected_host_online,),
                             kwargs={"claimed": True}, daemon=True, name="moonlight-update").start()
        return
    write_json(UPDATE_TRIED_FILE, {"commit": key, "t": time.time()})
    log(f"automatic update to {(UPDATE['latest'] or {}).get('version') or ''} {key[:7]} ("
        + {"asleep": "Lantern is asleep", "dormant": "idle, TV left alone",
           "idle": "untouched for a long time, sleep is off"}.get(why, why) + ")")
    if why in ("idle", "dormant"):
        POWER.prepare_restart()  # come back to the screensaver, not an awake, unconfirmed launcher
    start_update(auto=True)


# ---------------------------------------------------------------- Moonlight updates

def moonlight_priv(args):
    """lantern-priv moonlight ...: KEY=value lines as a dict (ERROR on failure)."""
    code, out = run(["sudo", "-n", PRIV, "moonlight", *args], timeout=900)
    r = {}
    for line in out.splitlines():
        k, sep, v = line.partition("=")
        if sep and k.isupper():
            r[k] = v.strip()
    if code != 0 and not r.get("ERROR"):
        r["ERROR"] = (out.strip().splitlines() or ["lantern-priv failed"])[-1][:200]
    return r


def selected_host_online():
    h = selected_host()
    return bool(h and (STATUS.get(h["address"]) or {}).get("online"))


def moonlight_flags_now():
    """The installed Moonlight's stream options, freshly asked (taken before an update)."""
    global _flag_cache
    _flag_cache = None
    return set(supported_flags())


def moonlight_changed():
    global _flag_cache
    _flag_cache = None  # the next launch asks the Moonlight that's installed now


def verify_moonlight(version, before):
    """Right after installing a new Moonlight: does it still do what Lantern needs?
    (ok, why); ok None = inconclusive, the PC didn't answer."""
    code, out = run([MOONLIGHT, "--version"], timeout=20, env_extra=QT_HEADLESS)
    m = re.match(r"(?:\d+:)?(\d+(?:\.\d+)+)", version)
    if not m or m.group(1) not in out:
        return False, f"--version said {(out.strip().splitlines() or ['nothing'])[-1][:80]}"
    after = moonlight_flags_now()
    used = {f for s in SETTINGS_SCHEMA for f in (s.get("flag"), s.get("noflag")) if f}
    missing = sorted((before & used) - after) if before else sorted({"--resolution", "--fps", "--bitrate"} - after)
    if missing:
        return False, f"stream no longer accepts {', '.join(missing)}"
    h = selected_host()
    if h:
        code, out = run([MOONLIGHT, "list", h["address"]], timeout=45, env_extra=QT_HEADLESS)
        if code != 0:
            if serverinfo(h["address"], timeout=3) is None:
                return None, f"the PC didn't answer for list (exit {code})"
            return False, f"list failed while the PC answered (exit {code})"
    return True, ""


MLUPDATE = lantern_mlupdate.MoonlightUpdater(STATE_DIR, moonlight_priv, verify_moonlight, load_settings, log=log,
                                             prepare=moonlight_flags_now, changed=moonlight_changed)


def after_stream():
    """A game ended: judge it if Moonlight was just updated."""
    try:
        if MLUPDATE.stream_ended() == "rollback":
            hub.publish("toast", {"message": MLUPDATE.status()["note"] or "Moonlight went back to the earlier version",
                                  "bad": True})
        hub.publish("update", update_summary())
    except Exception as e:
        log(f"moonlight update: {e!r}")


# ---------------------------------------------------------------- running games

def quit_app(address):
    """Quit whatever game runs on the host (unsaved progress there is lost)."""
    if MOCK:
        HOST_RUNNING.pop(address, None)
        return True, "Quit"
    code, out = run([MOONLIGHT, "quit", address], timeout=30, env_extra=QT_HEADLESS)
    ok = code == 0
    if ok:
        HOST_RUNNING[address] = 0
    lines = [ln for ln in out.splitlines() if ln.strip() and not re.match(r"^\d\d:\d\d:\d\d - ", ln)]
    STATUS.poke()
    return ok, (lines[-1] if lines else ("Quit" if ok else "Couldn't quit the game"))


AUDIO_INFO = {"stereo": (0x3, 2), "5.1-surround": (0x3F, 6), "7.1-surround": (0x63F, 8)}


def prelaunch(address, app, settings):
    """Start the game on the host ourselves, the way Moonlight would, while
    Lantern's own launch screen is still showing. Moonlight then finds it
    running and only resumes, so its own "Starting..." screen is much shorter.
    Returns True if the host started it. Any failure just leaves the launch
    to Moonlight, exactly as before."""
    if MOCK:
        time.sleep(1.5)
        return True
    app_id = APP_IDS.get(address, {}).get(app)
    if not app_id or HOST_RUNNING.get(address):
        return False
    try:
        w, h = str(settings["resolution"]).split("x")
        mask, channels = AUDIO_INFO.get(settings.get("audio"), AUDIO_INFO["stereo"])
        params = {
            "appid": app_id, "mode": f"{w}x{h}x{settings['fps']}", "additionalStates": 1,
            "sops": 1 if settings.get("game_optimization", True) else 0,
            "rikey": os.urandom(16).hex(), "rikeyid": random.randint(1, 2 ** 31 - 1)}
        if settings.get("hdr"):
            # The same fixed values Moonlight sends when HDR is on.
            params.update({"hdrMode": 1, "clientHdrCapVersion": 0, "clientHdrCapSupportedFlagsInUint32": 0,
                           "clientHdrCapMetaDataId": "NV_STATIC_METADATA_TYPE_1",
                           "clientHdrCapDisplayData": "0x0x0x0x0x0x0x0x0x0x0"})
        params.update({
            "localAudioPlayMode": 1 if settings.get("audio_on_host") else 0,
            "surroundAudioInfo": (mask << 16) | channels, "remoteControllersBitmap": 1,
            "gcmap": 1, "gcpersist": 0, "corever": 1})
        q = urllib.parse.urlencode(params)
        xml = host_https(address, f"/launch?{q}", timeout=40).decode(errors="replace")
    except Exception as e:
        log(f"prelaunch {app}: {e!r}")
        return False
    ok = "<gamesession>" in xml and "<gamesession>0</gamesession>" not in xml
    if ok:
        HOST_RUNNING[address] = app_id
    log(f"prelaunch {app}: {'started on the PC' if ok else 'host declined'}")
    return ok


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
    wired = wifi = False
    try:
        for iface in Path("/sys/class/net").iterdir():
            up = (iface / "operstate").read_text().strip() == "up"
            if iface.name.startswith(("eth", "en")) and up:
                wired = True
            if iface.name.startswith("wl") and up:
                wifi = True
    except Exception:
        pass
    if MOCK:
        wired = True
    ver, commit = installed_version()
    wifi_radio = True if MOCK else lantern_radio.wifi_enabled()
    return {"hostname": hostname, "ip": ip, "wired": wired, "wifi": wifi, "wifi_radio": wifi_radio,
            "desktop": desktop_available(),
            "moonlight": MOCK or bool(shutil.which(MOONLIGHT)),
            "pin_pairing": "--pin" in supported_pair_flags(),
            "version": ver, "commit": commit[:7]}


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


# ---------------------------------------------------------------- bluetooth + input
INPUT = lantern_input.InputBridge(hub, mock=MOCK)
if MOCK:
    BT = lantern_bt.MockBT(hub)
else:
    BT = lantern_bt.BlueZ(hub, INPUT, log=log)


def unblock_adapter(name):
    """Before Lantern powers an adapter on: clear a leftover rfkill soft block
    (systemd-rfkill restores one on every plug-in), directly or through root."""
    try:
        r = lantern_hci.unblock(name)
    except OSError:
        code, out = run(["sudo", "-n", PRIV, "bt-unblock", name], timeout=10)
        r = out.strip().splitlines()[-1] if code == 0 and out.strip() else f"couldn't unblock ({code})"
    if r != "not blocked":
        log(f"bluetooth: {name} was blocked by rfkill: {r}")
    return r


def start_bluetooth():
    global BT
    if MOCK:
        return
    BT.prefer = load_state().get("bt_adapter", "builtin")
    BT.unblock = unblock_adapter
    if not BT.start():
        log(f"bluetooth: {BT.error}; falling back to bluetoothctl")
        BT = lantern_bt.BluetoothCtl(hub, INPUT, log=log)
    BT.policy = bt_policy
    BT.radio_hint = lantern_radio.pairing_hint


def radio_status():
    if MOCK:
        return {"wifi": True, "ethernet": True, "warnings": []}
    return {"wifi": lantern_radio.wifi_enabled(), "ethernet": lantern_radio.ethernet_up(),
            "warnings": lantern_radio.warnings()}


# ---------------------------------------------------------------- signal + adapters
BOOT_CONFIG = Path("/boot/firmware/config.txt")
BT_SWITCH_MARK = "# >>> lantern: built-in Bluetooth off"


def bt_adapter_index():
    m = re.search(r"hci(\d+)$", str(getattr(BT, "adapter", "") or ""))
    return int(m.group(1)) if m else 0


def bt_signal():
    """{MAC: {dbm, approx, bars, weak}} for connected Bluetooth devices."""
    if MOCK:
        return {d["mac"]: lantern_hci.strength(random.randint(-86, -52), 0x80)
                for d in BT.devices() if d["connected"]}
    idx = bt_adapter_index()
    if idx not in _CHIP:
        _CHIP[idx] = lantern_hci.manufacturer(idx)
    absolute = _CHIP[idx] in lantern_hci.ABSOLUTE_RSSI
    return {mac: lantern_hci.strength(raw, ltype, absolute)
            for mac, (raw, ltype) in lantern_hci.rssi_all(idx).items()}


SPEAKERS = lantern_speakers.Speakers(log=log, mock=MOCK)


PLAYER_WINDOW_S = 120


def players_in_use():
    """Controllers someone pressed something on in the last 2 minutes. With
    fewer than two, a game gets one player that every controller drives
    (Moonlight's single-controller mode): single-player games only listen to
    player 1, and a controller connected mid-game would otherwise become
    player 2 and do nothing."""
    if MOCK or not INPUT.available:
        return 2  # can't tell: keep separate players, as before
    return sum(1 for p in INPUT.status().get("pads", []) if p.get("idle_s", 1e9) < PLAYER_WINDOW_S)


AUDIO_SEEN = STATE_DIR / "audio-output.json"


def audio_output():
    """(what the TV accepts, channels of the Pi's output). The TV's answer is
    remembered, so the choices don't change while it's off."""
    if MOCK:
        return {"name": "TV", "pcm_channels": 2, "formats": [["Dolby Digital", 6], ["DTS", 6]], "card": 1}, 2
    if POWER.mode == "stream":  # the output belongs to the game (Dolby Digital has its own sink)
        seen = read_json(AUDIO_SEEN, {})
        return seen.get("tv"), seen.get("out")
    tv = lantern_speakers.tv_audio()
    m = re.search(r'audio\.channels = "(\d+)"', VOLUME._wpctl("inspect", "@DEFAULT_AUDIO_SINK@")[1])
    out = int(m.group(1)) if m else None
    seen = read_json(AUDIO_SEEN, {})
    if tv and (tv != seen.get("tv") or (out and out != seen.get("out"))):
        seen = {"tv": json.loads(json.dumps(tv)), "out": out or seen.get("out")}
        write_json(AUDIO_SEEN, seen)
    return tv or seen.get("tv"), out or seen.get("out")


_SCHEMA = {"at": 0, "options": None}


def settings_schema():
    """The settings as the screen shows them: Sound offers only what this TV can play."""
    if time.time() - _SCHEMA["at"] > 10:
        try:
            _SCHEMA.update(at=time.time(), options=lantern_speakers.sound_options(*audio_output()))
        except Exception as e:
            log(f"audio: {e!r}")
    return [dict(s, options=_SCHEMA["options"]) if s["key"] == "sound" and _SCHEMA["options"] else s
            for s in SETTINGS_SCHEMA]


def speaker_info():
    """For the speaker test: the layouts this Sound choice can play, what the
    TV accepts, and how many channels the Pi's output has."""
    tv, out = audio_output()
    plan = lantern_speakers.sound_plan(load_settings()["sound"], tv, out)
    layouts = {"stereo": ["stereo"], "surround": ["stereo", "5.1"], "pcm71": ["stereo", "5.1", "7.1"]}[plan["sound"]]
    return {"layouts": {k: lantern_speakers.names(k) for k in layouts}, "default": layouts[-1],
            "tv": tv, "output_channels": out, "takes_dolby": lantern_speakers.takes_dolby(tv),
            "dolby": plan["card"] is not None}


_CHIP = {}  # adapter index -> chip manufacturer (Bluetooth SIG company ID)
_EXTRAS = {"at": 0, "data": {}}


def pad_extras():
    """{MAC: {"signal": {...} | None, "battery": {"level", "charging"} | None}} for the
    top bar: each connected Bluetooth controller's signal, and its battery from
    BlueZ for controllers whose kernel driver doesn't report one (an Xbox
    controller over Bluetooth LE reports it through the GATT Battery Service).
    Read at most every 10 s; never during a game."""
    now = time.time()
    if now - _EXTRAS["at"] < 10 or POWER.mode == "stream":
        return _EXTRAS["data"]
    try:
        sig = bt_signal()
        out = {}
        for d in BT.devices():
            if d.get("connected") and d.get("controller"):
                b = d.get("battery")
                out[d["mac"]] = {"signal": sig.get(d["mac"]),
                                 "battery": {"level": int(b), "charging": False} if isinstance(b, (int, float)) else None}
        _EXTRAS.update(at=now, data=out)
    except Exception as e:
        log(f"pad extras: {e!r}")
        _EXTRAS["at"] = now
    return _EXTRAS["data"]


def bt_links():
    """{MAC: dropout stats} for connected controllers whose link can be watched."""
    if MOCK:
        return {d["mac"]: {"rate": 250, "dropouts_1m": random.choice([0, 0, 1, 3]), "longest_1m_ms": 640,
                           "dropouts_10m": 4, "since": 300} for d in BT.devices() if d["connected"]}
    out = {}
    for d in BT.devices():
        if d["connected"]:
            st = INPUT.link_stats(d["mac"])
            if st:
                out[d["mac"]] = st
    return out


def builtin_bt_off():
    try:
        return BT_SWITCH_MARK in BOOT_CONFIG.read_text()
    except OSError:
        return False


def adapter_status():
    """Bluetooth adapters, the preferred one, the one in use and why."""
    st = load_state()
    prefer = st.get("bt_adapter", "builtin")
    if MOCK:
        ads = [{"name": "hci0", "bus": "uart", "usb": None},
               {"name": "hci1", "bus": "usb", "usb": {"product": "USB Bluetooth adapter", "vendor": "0b05",
                                                     "product_id": "190e", "manufacturer": "", "path": "1-1"}}]
        in_use = ads[1] if prefer == "usb" else ads[0]
        why = "the USB adapter" if prefer == "usb" else "built-in Bluetooth"
        legacy_off = False
    else:
        ads, legacy_off = lantern_hci.adapters(), builtin_bt_off()
        in_use = next((a for a in ads if a["name"] == f"hci{bt_adapter_index()}"), None) if BT.adapter else None
        why = getattr(BT, "adapter_why", "")
    usb = next((a for a in ads if a["bus"] == "usb"), None)
    return {"adapters": ads, "usb": usb, "prefer": prefer, "in_use": in_use, "why": why,
            "fallback": prefer == "usb" and not (in_use and in_use["bus"] == "usb"),
            "builtin_present": any(a["bus"] == "uart" for a in ads), "builtin_off": legacy_off,
            "switch": st.get("bt_switch"), "restart_needed": False}


def switch_adapter(use):
    """Use the USB adapter or the built-in radio, right away. Lantern only
    moves to the USB adapter once it's working, and falls back to the
    built-in radio by itself if the adapter is missing or fails."""
    st = adapter_status()
    if use == "usb" and not st["usb"]:
        return False, "Plug the USB Bluetooth adapter in first (a black USB 2 port)."
    names = sorted({d["name"] for d in BT.devices() if d["paired"] and d["controller"]})
    save_state(bt_adapter=use, bt_switch={"to": use, "controllers": names, "at": time.time()})
    if hasattr(BT, "set_preference"):
        BT.set_preference(use)
    log(f"bluetooth: preference set to the {'USB adapter' if use == 'usb' else 'built-in Bluetooth'}")
    return True, "ok"


def cleanup_legacy_adapter_switch():
    """Earlier versions turned the built-in radio off in config.txt. With a
    broken adapter that left no Bluetooth at all; remove that block."""
    if MOCK or not builtin_bt_off():
        return
    r = subprocess.run(["sudo", "-n", PRIV, "bt-onboard", "on"], capture_output=True, text=True, timeout=20)
    log("bluetooth: removed the old 'built-in Bluetooth off' boot setting; it's back after the next restart"
        if r.returncode == 0 else f"bluetooth: couldn't remove the old boot setting: {r.stderr.strip()}")


def set_wifi(on):
    if MOCK:
        return True, "ok"
    if not on and not lantern_radio.ethernet_up():
        return False, "Connect a network cable first: without Wi-Fi the Pi would have no network."
    try:
        r = subprocess.run(["sudo", "-n", PRIV, "wifi", "on" if on else "off"], capture_output=True, text=True,
                           timeout=20)
    except Exception as e:
        return False, f"Couldn't change Wi-Fi: {e}"
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip() or "Couldn't change Wi-Fi"
    log(f"radio: Wi-Fi turned {'on' if on else 'off'} from the TV")
    return True, "ok"


ART = lantern_art.Art(ART_DIR, hub, load_settings, load_secret, host_boxart, log=log, mock=MOCK)
GENRES = lantern_art.Genres(ART_DIR / "genres.json", hub, load_settings, log=log, mock=MOCK)
LIBRARY = lantern_library.Library(CONF_DIR / "library.json")  # play history + favorites, Pi only


def host_key(address):
    for h in load_hosts():
        if h["address"] == address:
            return h.get("uuid") or address
    return address


CEC = lantern_cec.CEC(log=log, mock=MOCK)
CEC.bus_log = None if MOCK else str(STATE_DIR / "cec.log")  # every message heard and sent, timestamped
DISPLAY = lantern_display.Display(mock=MOCK)
VOLUME = lantern_volume.Volume(CEC, hub, load_settings, log=log, mock=MOCK,
                               memory=str(STATE_DIR / "audio-system.json"))


def _on_volume_key(key, repeat):
    if key == "mute":
        VOLUME.mute("toggle", "key")
    else:
        VOLUME.step(1 if key == "up" else -1, "key", repeat)


def init_pi_volume():
    """New installs: the Pi's HDMI output starts at 100% (a soundbar or the TV
    sets the real volume). Once only; after that it's yours."""
    if MOCK or load_state().get("pi_volume_init"):
        return
    for _ in range(90):  # PipeWire starts with the user's session, maybe after us
        if VOLUME.pi_get():
            VOLUME.pi_set(100)
            save_state(pi_volume_init=True)
            log("volume: Pi output set to 100% (first start)")
            return
        time.sleep(2)


def stream_settings(address, app):
    """Main settings with the game's own on top, and the frame rate capped to
    what the TV can show at that resolution. Returns (settings, display check)."""
    settings = load_settings()
    if address and app:
        settings.update(get_profiles(address).get(app, {}))  # per-game overrides win
    try:
        chk = DISPLAY.check(settings["resolution"], settings["fps"])
    except Exception as e:
        log(f"display: {e!r}")
        chk = {"ok": True, "capped_from": None, "message": None}
    if chk.get("capped_from"):
        settings["fps"] = str(chk["fps"])
    return settings, chk


def display_status():
    settings = load_settings()
    try:
        return {"summary": DISPLAY.summary(), "check": DISPLAY.check(settings["resolution"], settings["fps"])}
    except Exception as e:
        return {"summary": None, "check": None, "error": str(e)}
POWER = lantern_power.Power(hub, CEC, STATE_DIR, load_settings, log=log)
INPUT.log = log
INPUT.on_volume = _on_volume_key
INPUT.on_stream_press = POWER.stream_press
# With the input bridge running it sees every real press; the browser's own
# gamepad view must not be able to wake Lantern (or the TV) from sleep.
POWER.ui_wake = not INPUT.available
INPUT.gate = POWER.gate
INPUT.on_activity = POWER.on_activity
INPUT.family_hint = lambda: lantern_input.family_from_names(
    [d["name"] for d in BT.devices() if d["paired"] and d["controller"]])


BT_WATCH = {"until": 0}  # the Controllers page or setup is open (the UI renews this)


def bt_policy():
    """When background Bluetooth discovery may run (see lantern_bt.scan_schedule)."""
    if INPUT.available:
        pads, someone = INPUT.pad_count(), INPUT.someone_connected()
    else:
        pads = sum(1 for d in BT.devices() if d["connected"] and d["controller"])
        someone = pads > 0
    return lantern_bt.scan_schedule(POWER.mode, POWER.state == "asleep", BT.has_paired_controller(),
                                    pads, someone, time.time() < BT_WATCH["until"])


def end_stream():
    """Stop Moonlight. The game keeps running on the PC unless "quit app on host" is on."""
    run(["pkill", "-TERM", "-x", "moonlight-qt"], timeout=3)
    run(["pkill", "-TERM", "-x", lantern_fork.FORK_NAME], timeout=3)


POWER.end_stream = end_stream
def on_mode(mode):
    INPUT.set_paused(mode == "stream")
    if mode == "launcher":
        threading.Thread(target=after_stream, daemon=True, name="after-stream").start()


POWER.on_mode = on_mode
POWER.wake_host = wake_selected_host
POWER.maybe_update = maybe_auto_update

CTRL_GONE = {}   # Bluetooth controller MAC -> when it disconnected
IDLE_OFF = {}    # Bluetooth controller MAC -> when Lantern turned it off for being idle


def _on_pads(data):
    # USB controllers: plugging one in is deliberate. Bluetooth ones come
    # through _on_bt, which knows how long they were away.
    POWER.usb_pads({(p.get("name"), p.get("mac")) for p in data.get("pads", []) if not p.get("bluetooth")})


def _on_bt(data):
    if not data.get("controller"):
        return
    mac = data.get("mac", "")
    if data.get("event") == "disconnected":
        CTRL_GONE[mac] = time.monotonic()
    elif data.get("event") == "connected":
        gone = CTRL_GONE.pop(mac, None)
        idle_off = IDLE_OFF.pop(mac, None) is not None
        POWER.controller_connected(data.get("name", ""), away_s=None if gone is None else time.monotonic() - gone,
                                   idle_off=idle_off)


def controller_idle_loop():
    """Turn Bluetooth controllers off when nobody has touched them for a while
    (a host-side disconnect powers them down). Their next button press turns
    them on again, which wakes the TV and switches it to Lantern."""
    ticks = 0
    while True:
        time.sleep(15)
        ticks += 1
        if ticks % 8 == 0 and hasattr(BT, "prune_stale") and not BT.scanning():
            try:
                BT.prune_stale()  # leftovers of an LE controller's rotating private addresses
            except Exception as e:
                log(f"bluetooth: prune: {e!r}")
        try:
            settings = load_settings()
            key = "controller_idle_game" if POWER.mode == "stream" else "controller_idle"
            v = str(settings.get(key, "off"))
            if not v.isdigit():
                continue
            for mac, name, idle in INPUT.idle_pads(int(v) * 60):
                log(f"bluetooth: turning {name} off (untouched for {idle / 60:.0f} min"
                    f"{' during a game' if POWER.mode == 'stream' else ''})")
                IDLE_OFF[mac] = time.monotonic()
                ok, msg = BT.simple("disconnect", mac)
                if not ok:
                    IDLE_OFF.pop(mac, None)
                    log(f"bluetooth: couldn't turn {name} off: {msg}")
        except Exception as e:
            log(f"controller idle: {e!r}")


hub.on("pads", _on_pads)
hub.on("bt", _on_bt)


def first_run():
    st = load_state()
    if st.get("onboarding") in ("done", "skipped"):
        return False
    return not load_hosts() and not BT.has_paired_controller()


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "Lantern/2"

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

    def events(self):
        """Server-Sent Events: controller input, Bluetooth changes, host status."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = hub.subscribe()
        try:
            hello = {"input": INPUT.status(), "hosts": hosts_with_status()}
            self.wfile.write(f"event: hello\ndata: {json.dumps(hello)}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    msg = b": keepalive\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            hub.unsubscribe(q)

    def do_GET(self):
        url = urlparse(self.path)
        path, qs = url.path, parse_qs(url.query)
        try:
            if path == "/api/events":
                return self.events()
            if path == "/api/state":
                st = load_state()
                return self.send_json({"hosts": hosts_with_status(), "system": system_info(),
                                       "settings": load_settings(), "schema": settings_schema(),
                                       "input": INPUT.status(), "pad_extras": pad_extras(),
                                       "power": POWER.status(),
                                       "cec": CEC.status(), "update": update_summary(),
                                       "display": display_status(),
                                       "first_run": first_run(), "onboarding": st.get("onboarding"),
                                       "sgdb_key_set": bool(load_secret("steamgriddb")),
                                       "selected_host": st.get("selected_host")})
            if path == "/api/health":
                return self.send_json({"ok": True, "commit": installed_version()[1][:7],
                                       "ui_connected": hub.listeners() > 0, "mode": POWER.mode})
            if path == "/api/power":
                return self.send_json(POWER.status())
            if path == "/api/cec":
                if qs.get("refresh", ["0"])[0] == "1" and load_settings().get("cec", True):
                    CEC.detect()
                    CEC.query_power()
                return self.send_json(CEC.status())
            if path.startswith("/api/art/"):
                f = ART.file_path(path.rsplit("/", 1)[1])
                if not f:
                    return self.send_json({"error": "Not found"}, 404)
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", {".jpg": "image/jpeg", ".png": "image/png",
                                                  ".webp": "image/webp"}.get(f.suffix, "application/octet-stream"))
                self.send_header("Cache-Control", "max-age=31536000, immutable")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return None
            if path == "/api/profiles":
                return self.send_json({"profiles": get_profiles(qs.get("address", [""])[0]),
                                       "fork": lantern_fork.binary(CONF_DIR) is not None})
            if path == "/api/apps":
                address = qs.get("address", [""])[0]
                try:
                    apps = list_apps(address)
                except RuntimeError as e:
                    return self.send_json({"apps": [], "error": str(e)}, 502)
                hk = host_key(address)
                ids = APP_IDS.get(address, {})
                ART.want(hk, address, [(ids.get(a), a) for a in apps])
                art = {a: ART.lookup(hk, a) for a in apps} if load_settings().get("art", True) else {}
                lib = LIBRARY.note_apps(hk, apps)  # also remembers when each game first appeared
                genres_on = load_settings().get("shelf_genres", True)
                if genres_on:
                    GENRES.want(hk, apps)
                return self.send_json({"apps": apps, "art": {k: v for k, v in art.items() if v},
                                       "host_key": hk, "running": running_app(address),
                                       "library": {a: lib[a] for a in apps if a in lib},
                                       "genres": GENRES.get(apps) if genres_on else {}})
            if path == "/api/pair":
                return self.send_json({k: PAIR[k] for k in ("pin", "address", "name", "status", "message")})
            if path == "/api/discover":
                return self.send_json({"hosts": discover()})
            if path == "/api/bt":
                return self.send_json({"devices": BT.devices(), "scanning": BT.scanning(),
                                       "error": getattr(BT, "error", None), "pair": BT.pair_status(),
                                       "radio": radio_status(), "adapter": adapter_status(),
                                       "signal": bt_signal(), "links": bt_links()})
            if path == "/api/bt/pair":
                return self.send_json(BT.pair_status())
            if path == "/api/volume":
                return self.send_json(VOLUME.status())
            if path == "/api/audio/speakers":
                return self.send_json(speaker_info())
            if path == "/api/bt/signal":
                return self.send_json({"signal": bt_signal(), "links": bt_links()})
            if path == "/api/bt/adapter":
                return self.send_json(adapter_status())
            if path == "/api/display":
                address, app = qs.get("address", [""])[0], qs.get("app", [""])[0]
                if app:
                    _, chk = stream_settings(address, app)
                    return self.send_json({"check": chk})
                return self.send_json(display_status())
            if path == "/api/tailscale":
                st = tailscale_status()
                if st.get("login_url"):
                    st["qr"] = qr_svg(st["login_url"])
                return self.send_json(st)
            if path == "/api/moonlight-update":
                return self.send_json(MLUPDATE.status())
            if path == "/api/update":
                ver, commit = installed_version()
                check_updates(force=qs.get("refresh", ["0"])[0] == "1")
                return self.send_json({"version": ver, "commit": commit, "latest": UPDATE["latest"] or {},
                                       "available": UPDATE["available"], "channel": lantern_release.read_channel(),
                                       "moonlight": MLUPDATE.status(), **update_state()})
            return self.serve_static(path)
        except Exception as e:  # keep the UI alive no matter what
            log(f"GET {path}: {e!r}")
            return self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        path = self.path.split("?")[0]
        b = self.body()
        try:
            if path == "/api/launch":
                hosts = {h["address"]: h for h in load_hosts()}
                if b.get("address") not in hosts:
                    return self.send_json({"error": "Unknown host"}, 400)
                if MLUPDATE.busy:
                    return self.send_json({"error": "Moonlight is being updated. Try again in a minute."}, 409)
                settings, chk = stream_settings(b["address"], b["app"])
                if chk.get("capped_from"):
                    log(f"launch {b['app']}: {chk['capped_from']} fps capped to {chk['fps']} "
                        f"(TV mode {chk.get('mode')})")
                running = running_app(b["address"])
                if running and running["name"] != b["app"]:
                    if not b.get("quit_running"):
                        return self.send_json({"error": f"{running['name'] or 'Another game'} is still running",
                                               "running": running}, 409)
                    ok, msg = quit_app(b["address"])
                    if not ok:
                        return self.send_json({"error": msg}, 502)
                if settings.get("multi_controller", True):
                    n = players_in_use()
                    if n < 2:
                        settings["multi_controller"] = False
                    log(f"launch {b['app']}: {n} controller(s) in use: "
                        f"{'each one is its own player' if n >= 2 else 'every controller is player 1'}")
                plan = lantern_speakers.sound_plan(settings["sound"], *audio_output())
                settings["audio"], dd_card = plan["audio"], plan["card"]
                log(f"launch {b['app']}: sound {settings['sound']}"
                    f"{'' if plan['sound'] == settings['sound'] else ' (not possible on this TV: ' + plan['sound'] + ')'}: "
                    f"the PC sends {plan['audio']}, the TV gets {'Dolby Digital 5.1' if dd_card is not None else 'PCM'}")
                if not running or running["name"] != b["app"]:
                    prelaunch(b["address"], b["app"], settings)
                binary = lantern_fork.stream_binary(CONF_DIR, settings, MOONLIGHT)
                if binary != MOONLIGHT:
                    log(f"launch {b['app']}: Moonlight build {binary}")
                argv = [binary, "stream", *stream_flags(settings), b["address"], b["app"]]
                if binary != MOONLIGHT:
                    argv = ["env", *lantern_fork.ENV, *argv]
                if settings["audio"] == "7.1-surround":
                    # SDL labels 7.1's side speakers "front left/right of center" on
                    # its PulseAudio output (they'd play in front); its PipeWire
                    # output labels them right.
                    argv = ["env", "SDL_AUDIODRIVER=pipewire,pulseaudio", *argv]
                if dd_card is not None:
                    argv = ["python3", str(Path(__file__).resolve().parent / "lantern-surround"),
                            "--card", str(dd_card), "--", *argv]
                MLUPDATE.note_launch((STATUS.get(b["address"]) or {}).get("online"))
                hand_off("stream", argv)
                try:
                    LIBRARY.record_play(host_key(b["address"]), str(b["app"]))
                except Exception as e:
                    log(f"library: {e!r}")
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
                cec_before = current.get("cec")
                for s in SETTINGS_SCHEMA:
                    if s["key"] in b:
                        ok, v = clean_setting(s, b[s["key"]])
                        if ok:
                            current[s["key"]] = v
                write_json(SETTINGS_FILE, current)
                if current.get("cec") and not cec_before:
                    threading.Thread(target=CEC.register, kwargs={"reason": "HDMI-CEC turned on in Settings"},
                                     daemon=True).start()
                    CEC.start_listener()  # not running if CEC was off when Lantern started
                if current.get("cec") != cec_before:
                    VOLUME.refresh()  # CEC volume needs CEC
                hub.publish("power", POWER.status())
                return self.send_json({"settings": current})
            if path == "/api/profile":
                address, app = str(b.get("address", "")), str(b.get("app", ""))
                if not address or not app:
                    return self.send_json({"error": "Missing game"}, 400)
                return self.send_json({"profile": set_profile(address, app, b.get("values"))})
            if path == "/api/power":
                action = b.get("action")
                if action == "sleep":
                    if not POWER.sleep("menu"):
                        return self.send_json({"error": "Lantern can't sleep during a game"}, 409)
                elif action == "wake":
                    POWER.wake("chosen in the UI", switch_input=bool(b.get("switch_input")), trigger="user")
                elif action == "screensaver":
                    if POWER.mode != "launcher":
                        return self.send_json({"error": "Not during a game"}, 409)
                    POWER._set_state("screensaver", "chosen")
                else:
                    return self.send_json({"error": "Unknown action"}, 400)
                return self.send_json(POWER.status())
            if path == "/api/activity":
                POWER.activity(str(b.get("kind", "ui"))[:20])
                return self.send_json({"state": POWER.state})
            if path == "/api/sleeptimer":
                minutes = int(b.get("minutes") or 0)  # the UI offers 30/60/90/120
                if not 0 <= minutes <= 240:
                    return self.send_json({"error": "Pick up to 4 hours"}, 400)
                POWER.set_timer(minutes)
                return self.send_json(POWER.status())
            if path == "/api/onboarding":
                action = b.get("action")
                if action not in ("done", "skipped", "reset"):
                    return self.send_json({"error": "Unknown action"}, 400)
                save_state(onboarding=None if action == "reset" else action)
                return self.send_json({"ok": True})
            if path == "/api/quit":
                ok, msg = quit_app(str(b.get("address", "")))
                return self.send_json({"ok": ok, "message": msg}, 200 if ok else 502)
            if path == "/api/favorite":
                address, app = str(b.get("address", "")), str(b.get("app", ""))
                if not address or not app:
                    return self.send_json({"error": "Missing game"}, 400)
                return self.send_json({"entry": LIBRARY.set_favorite(host_key(address), app, bool(b.get("fav")))})
            if path == "/api/secret":
                name = str(b.get("name", ""))
                if name != "steamgriddb":
                    return self.send_json({"error": "Unknown key"}, 400)
                value = re.sub(r"\s+", "", str(b.get("value") or ""))
                if value and not re.fullmatch(r"[A-Za-z0-9]{16,128}", value):
                    return self.send_json({"error": "That doesn't look like a SteamGridDB key"}, 400)
                save_secret(name, value)
                if value:
                    ART.refresh()  # try again for games that had no art
                return self.send_json({"ok": True, "set": bool(value)})
            if path == "/api/art/refresh":
                ART.refresh()
                return self.send_json({"ok": True})
            if path == "/api/hosts/select":
                save_state(selected_host=str(b.get("address", ""))[:253])
                return self.send_json({"ok": True})
            if path == "/api/hosts/wake":
                ok, msg = wake_on_lan(str(b.get("address", "")))
                if ok:
                    STATUS.poke()
                return self.send_json({"ok": ok, "message": msg}, 200 if ok else 400)
            if path == "/api/bt/watch":
                # The Controllers page or setup is on screen: scan more often for a while.
                BT_WATCH["until"] = time.time() + 20 if b.get("on", True) else 0
                return self.send_json({"ok": True})
            if path == "/api/bt/offer/dismiss":
                BT.decline_offer(str(b.get("mac", "")))
                return self.send_json({"ok": True})
            if path == "/api/cec":
                action = b.get("action")
                if action in ("on", "off") and not load_settings().get("cec", True):
                    return self.send_json({"error": "HDMI-CEC control is off in Settings"}, 400)
                if action == "on":
                    ok = CEC.tv_on(reason="TV connection check in Settings", trigger="user",
                                   audio=bool(load_settings().get("standby_all", True)))
                    if ok:
                        POWER.tv_owned = POWER.claimed = True  # Lantern turned it on, so it may turn it off
                elif action == "off":
                    ok = CEC.tv_off(everything=bool(load_settings().get("standby_all", True)),
                                    reason="TV connection check in Settings")
                else:
                    ok = CEC.register(reason="TV connection check in Settings")
                return self.send_json({"ok": ok, **CEC.status()}, 200 if ok else 502)
            if MOCK and path.startswith("/api/mock/"):
                what = path.rsplit("/", 1)[1]
                if what in ("autopair", "offer", "fail"):
                    BT.simulate(what)
                elif what == "screensaver":
                    POWER._set_state("screensaver", "mock")
                elif what == "sleep":
                    POWER.sleep("menu")
                elif what == "running":
                    for addr, ids in APP_IDS.items():
                        HOST_RUNNING[addr] = ids.get("Elden Ring", 0)
                    hub.publish("hosts", {"hosts": hosts_with_status()})
                elif what == "update":
                    UPDATE.update(available=True, latest={"version": "0.3.1", "commit": "f00dfacecafe"})
                    hub.publish("update", update_summary())
                return self.send_json({"ok": True})
            if path == "/api/hosts/pair":
                address = str(b.get("address", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,253}", address):
                    return self.send_json({"error": "That doesn't look like an address"}, 400)
                return self.send_json(start_pair(address, str(b.get("name") or address)[:40]))
            if path == "/api/hosts/pair/cancel":
                cancel_pair()
                return self.send_json({"ok": True})
            if path == "/api/hosts/remove":
                forget_host(b.get("address"))
                return self.send_json({"ok": True})
            if path == "/api/hosts/rename":
                with HOSTS_LOCK:
                    hosts = load_hosts()
                    for h in hosts:
                        if h["address"] == b.get("address"):
                            h["name"] = str(b.get("name", h["name"]))[:40]
                    save_hosts(hosts)
                return self.send_json({"ok": True})
            if path == "/api/bt/scan":
                if getattr(BT, "settling", lambda: False)():
                    return self.send_json({"error": "A controller is still starting up, and scanning would "
                                           "disturb it. Try again in a few seconds."}, 409)
                BT.start_scan(30)
                return self.send_json({"ok": True})
            if path == "/api/volume":
                if "level" in b:
                    VOLUME.set_level(int(b["level"]))
                elif "step" in b:
                    VOLUME.step(max(-10, min(10, int(b["step"]))))
                elif "mute" in b:
                    VOLUME.mute(b["mute"] if b["mute"] in (True, False) else "toggle")
                elif b.get("refresh"):
                    VOLUME.refresh()
                return self.send_json(VOLUME.status())
            if path == "/api/bt/adapter":
                use = b.get("use")
                if use == "done":  # the re-pairing walkthrough was dismissed
                    save_state(bt_switch=None)
                    return self.send_json(adapter_status())
                if use not in ("usb", "builtin"):
                    return self.send_json({"error": "Unknown adapter"}, 400)
                ok, msg = switch_adapter(use)
                if not ok:
                    return self.send_json({"error": msg}, 400)
                return self.send_json(adapter_status())
            if path == "/api/wifi":
                ok, msg = set_wifi(bool(b.get("on")))
                if not ok:
                    return self.send_json({"error": msg}, 409)
                return self.send_json({"ok": True, "radio": radio_status()})
            if path == "/api/audio/tone":
                if POWER.mode == "stream":
                    return self.send_json({"error": "Not during a game"}, 409)
                plan = lantern_speakers.sound_plan(load_settings()["sound"], *audio_output())
                card = plan["card"] if b.get("layout") == "5.1" else None
                try:
                    played =SPEAKERS.play(b.get("layout", ""), b.get("channel", ""), dolby_card=card)
                except ValueError as e:
                    return self.send_json({"error": str(e)}, 400)
                return self.send_json({"ok": played, "busy": not played})
            if path == "/api/bt/pair":
                try:
                    return self.send_json(BT.start_pair(b.get("mac", "")))
                except (ValueError, RuntimeError) as e:
                    return self.send_json({"error": str(e)}, 400)
            if path in ("/api/bt/connect", "/api/bt/disconnect", "/api/bt/remove"):
                ok, msg = BT.simple(path.rsplit("/", 1)[1], b.get("mac", ""))
                return self.send_json({"ok": ok, "message": msg}, 200 if ok else 500)
            if path == "/api/tailscale/login":
                url = tailscale_login()
                return self.send_json({"url": url, "qr": qr_svg(url) if url else ""})
            if path == "/api/tailscale/logout":
                if not MOCK:
                    run(["tailscale", "logout"], timeout=10)
                return self.send_json({"ok": True})
            if path == "/api/moonlight-update":
                act = b.get("action")
                if act == "check":
                    if not MOCK:
                        MLUPDATE.check_now()
                elif act == "allow":
                    if not MOCK:
                        MLUPDATE.allow_again()
                else:
                    return self.send_json({"error": "action: check or allow"}, 400)
                hub.publish("update", update_summary())
                return self.send_json(MLUPDATE.status())
            if path == "/api/update":
                ok, msg = start_update()
                return self.send_json({"ok": ok, "message": msg}, 200 if ok else 500)
            return self.send_json({"error": "Not found"}, 404)
        except Exception as e:
            log(f"POST {path}: {e!r}")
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
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


# ---------------------------------------------------------------- memory guard
# This service needs 25-60 MB. If something ever leaks again (a library, a
# driver binding), it must not take the Pi's memory from Moonlight: above
# MEM_SOFT_MB it restarts itself while the launcher is showing, above MEM_HARD_MB
# at any time, also during a game. systemd starts it again (Restart=always);
# Moonlight runs in another service and doesn't notice. The unit also sets
# MemoryHigh/MemoryMax, but those do nothing where the kernel's memory
# controller is off, as it is by default on Raspberry Pi OS.
MEM_SOFT_MB, MEM_HARD_MB = 200, 400


def memory_mb(status="/proc/self/status"):
    """This process's memory, including what was swapped out, in MB (None if unknown)."""
    try:
        with open(status) as f:
            kb = {ln.split(":")[0]: int(ln.split()[1]) for ln in f if ln.startswith(("VmRSS:", "VmSwap:"))}
        return sum(kb.values()) / 1024 if kb else None
    except (OSError, ValueError, IndexError):
        return None


def memory_verdict(mb, mode):
    """Why to restart now, or None."""
    if mb is None:
        return None
    if mb >= MEM_HARD_MB:
        return f"over the hard limit of {MEM_HARD_MB} MB"
    if mb >= MEM_SOFT_MB and mode == "launcher":
        return f"over {MEM_SOFT_MB} MB with no game running"
    return None


def memory_guard_loop():
    while True:
        time.sleep(5)
        mb = memory_mb()
        why = memory_verdict(mb, POWER.mode)
        if why:
            log(f"memory: {mb:.0f} MB, {why}: restarting Lantern's service (the game, if any, isn't touched)")
            sys.stdout.flush()
            os._exit(3)


def start_in_current_mode():
    """Started while a game is streaming (after a crash, or the memory guard):
    begin in game mode, so controllers are never taken from Moonlight, nothing
    scans for Bluetooth devices and no CEC registration goes out."""
    if not MOCK and POWER._read_mode() == "stream":
        POWER.mode = "stream"
        INPUT.paused = True
        log("started during a game: only watching controllers, nothing is sent to the TV")
        return True
    return False


def main():
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    in_game = start_in_current_mode()
    LIBRARY.forget_keys(("auto_fps", "auto_launches", "retry_due", "auto_note", "perf"))  # a removed feature's data
    (STATE_DIR / "stream-record.json").unlink(missing_ok=True)
    threading.Thread(target=supported_flags, daemon=True).start()  # warm the caches
    threading.Thread(target=supported_pair_flags, daemon=True).start()
    cleanup_legacy_adapter_switch()
    start_bluetooth()
    INPUT.start()
    STATUS.start()
    POWER.start()
    VOLUME.start()
    threading.Thread(target=controller_idle_loop, daemon=True, name="controller-idle").start()
    threading.Thread(target=init_pi_volume, daemon=True, name="pi-volume").start()
    threading.Thread(target=update_check_loop, daemon=True, name="update-check").start()
    if not MOCK:
        threading.Thread(target=memory_guard_loop, daemon=True, name="memory-guard").start()
    if load_settings().get("cec", True):
        # Announce ourselves on HDMI-CEC as a playback device (like any streaming box).
        # During a game the adapter still holds the address it got before.
        if in_game and CEC.detect():
            CEC.registered = True
        else:
            threading.Thread(target=CEC.register, kwargs={"reason": "Lantern started"}, daemon=True,
                             name="cec-register").start()
        CEC.start_listener()  # follows which input the TV shows
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    log(f"Lantern API on http://127.0.0.1:{PORT} (mock={MOCK}, bt={BT.__class__.__name__}, "
        f"input={'evdev' if INPUT.available else INPUT.error})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
