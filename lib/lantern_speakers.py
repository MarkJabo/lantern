"""
Speaker test: a short tone on one speaker at a time, for stereo, 5.1 or 7.1,
played through PipeWire (pw-play) like any other sound from the Pi.

Also reads what the TV (or receiver) says it accepts, from the HDMI ELD the
kernel exposes in /proc/asound: how many channels of plain PCM, and which
compressed surround formats. When the TV takes only stereo PCM, the Pi's
output is stereo and PipeWire mixes a 5.1 or 7.1 sound down to it, so every
speaker in the test (and every channel of a game's surround) comes out of the
left and right.

Dolby Digital: many TVs and sound systems take 5.1 only as Dolby Digital (the
ELD lists it as AC-3 with 6 channels). Then Lantern can encode 5.1 on the Pi
with ALSA's a52 plugin (ffmpeg's AC-3 encoder) and send it over HDMI as a
bitstream, which the sound system decodes speaker by speaker. The encode is
channel for channel: no upmixing, remapping or virtual surround. ALSA needs the
HDMI device to itself for that, so PipeWire's card is turned off meanwhile and
turned back on after (CardHold).
"""

import array
import glob
import json
import math
import os
import re
import subprocess
import tempfile
import threading

RATE = 48000
LAYOUTS = {
    "stereo": ["FL", "FR"],
    "5.1": ["FL", "FR", "FC", "LFE", "RL", "RR"],
    "7.1": ["FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"],
}
NAMES = {"FL": "Front left", "FR": "Front right", "FC": "Center", "LFE": "Subwoofer",
         "RL": "Surround left", "RR": "Surround right", "SL": "Side left", "SR": "Side right"}
NAMES_71 = dict(NAMES, RL="Rear left", RR="Rear right")
PULSE = {"FL": "front-left", "FR": "front-right", "FC": "front-center", "LFE": "lfe",
         "RL": "rear-left", "RR": "rear-right", "SL": "side-left", "SR": "side-right"}
# CEA-861 audio format codes in the ELD's short audio descriptors.
FORMATS = {1: "PCM", 2: "Dolby Digital", 7: "DTS", 10: "Dolby Digital Plus", 11: "DTS-HD",
           12: "Dolby TrueHD"}


def names(layout):
    table = NAMES_71 if layout == "7.1" else NAMES
    return [{"id": c, "name": table[c]} for c in LAYOUTS[layout]]


def parse_eld(text):
    """{"name", "pcm_channels", "formats": [(name, channels)]} from one ELD file, or None."""
    name = (re.search(r"^monitor_name[ \t]*(.*)$", text, re.M) or [None, ""])[1].strip()
    valid = re.search(r"^eld_valid\s+(\d)", text, re.M)
    sad_count = re.search(r"^sad_count\s+(\d+)", text, re.M)
    # Some drivers (the Pi's vc4) print no eld_valid line: an ELD that names
    # the screen or lists audio formats is a real one.
    if valid.group(1) != "1" if valid else not (name or (sad_count and int(sad_count.group(1)))):
        return None
    sads = {}
    for m in re.finditer(r"^sad(\d+)_(coding_type|channels)\s+(.*)$", text, re.M):
        sads.setdefault(m.group(1), {})[m.group(2)] = m.group(3)
    pcm, formats = 2, []  # every HDMI sink takes 2-channel PCM
    for sad in sads.values():
        code = re.search(r"\[0x([0-9a-f]+)\]", sad.get("coding_type", ""), re.I)
        code = int(code.group(1), 16) if code else 0
        ch = int(sad.get("channels", "2").strip() or 2)
        if code == 1:
            pcm = max(pcm, ch)
        elif code in FORMATS:
            formats.append((FORMATS[code], ch))
    return {"name": name, "pcm_channels": pcm, "formats": formats}


def tv_audio(root="/proc/asound"):
    """What the connected TV or receiver accepts, or None (nothing connected)."""
    for path in sorted(glob.glob(f"{root}/card*/eld#*")):
        try:
            info = parse_eld(open(path).read())
        except OSError:
            continue
        if info:
            m = re.search(r"card(\d+)/eld", path)
            info["card"] = int(m.group(1)) if m else None
            return info
    return None


def takes_dolby(tv):
    """The TV or sound system accepts Dolby Digital 5.1."""
    return bool(tv) and any(n == "Dolby Digital" and c >= 6 for n, c in tv.get("formats", []))


# ---------------------------------------------------------------- the Sound setting
# One choice, and only what this TV can play:
#   stereo    two channels, plain PCM
#   surround  5.1. As Dolby Digital where the TV takes it, else as PCM if the
#             Pi's output has 6 channels
#   pcm71     7.1 PCM, only when the Pi's output really has 8 channels
# For Dolby Digital the PC is asked for 7.1 and PipeWire folds it into 5.1 (the
# sides join the rears, 3 dB down). For a 5.1 stream the PC announces a layout
# with back speakers (0x3F), which isn't Windows' usual 5.1 (0x60F), and some
# games then offer only stereo or headphones. 7.1 (0x63F) they all know.
SOUND_OPTIONS = ("stereo", "surround", "pcm71")


def sound_options(tv, out_channels):
    out = out_channels or 2
    opts = ["stereo"]
    if takes_dolby(tv) or out >= 6:
        opts.append("surround")
    if out >= 8:
        opts.append("pcm71")
    return opts


def sound_plan(choice, tv, out_channels):
    """What a choice means here: {"audio": Moonlight's --audio-config, "card":
    the ALSA card for Dolby Digital or None, "sound": the choice really used}."""
    opts = sound_options(tv, out_channels)
    if choice == "pcm71" and "pcm71" not in opts:
        choice = "surround"
    if choice == "surround" and "surround" not in opts:
        choice = "stereo"
    if choice == "pcm71":
        return {"sound": choice, "audio": "7.1-surround", "card": None}
    if choice == "surround":
        if takes_dolby(tv) and tv.get("card") is not None:
            return {"sound": choice, "audio": "7.1-surround", "card": tv["card"]}
        return {"sound": choice, "audio": "5.1-surround", "card": None}
    return {"sound": "stereo", "audio": "stereo", "card": None}


def migrate_sound(saved):
    """The Sound choice for settings saved by versions with two separate ones
    (channels, and how surround goes to the TV). Surround without Dolby Digital
    was mixed down to stereo on the Pi, so that's what it becomes."""
    if saved.get("sound") in SOUND_OPTIONS:
        return saved["sound"]
    return "surround" if saved.get("surround_format") == "dolby" and saved.get("audio") != "stereo" else "stereo"


# ---------------------------------------------------------------- Dolby Digital
DD_PCM = "lantern_dd"
# ALSA's own 5.1 channel order, which the a52 encoder expects. (WAV, ffmpeg and
# PipeWire put center and subwoofer third and fourth; SDL reorders for ALSA
# itself, so Moonlight's game sound arrives in this order.)
ALSA_ORDER_51 = ["FL", "FR", "RL", "RR", "FC", "LFE"]
ALSA_CONF = "/usr/share/alsa/alsa.conf"


def alsa_conf(card):
    """An ALSA device that takes any 5.1 PCM (plug) and sends it to the card's
    HDMI output as a Dolby Digital bitstream (a52 at 640 kbps; AES0 0x06 marks
    the data as not plain audio)."""
    return (f"pcm.{DD_PCM} {{\n\ttype plug\n\tslave.pcm {{\n\t\ttype a52\n\t\tcard {int(card)}\n"
            f"\t\tbitrate 640\n\t\tchannels 6\n\t\tslavepcm \"hdmi:CARD={int(card)},AES0=0x06\"\n\t}}\n}}\n")


def runtime_dir():
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def dd_env(card):
    """Environment for a program to play 5.1 through the Dolby Digital device."""
    conf = os.path.join(runtime_dir(), "lantern-dd.conf")
    with open(conf, "w") as f:
        f.write(alsa_conf(card))
    return dict(os.environ, ALSA_CONFIG_PATH=f"{ALSA_CONF}:{conf}")


def _pw_env():
    return dict(os.environ, XDG_RUNTIME_DIR=runtime_dir())


def pw_card(card):
    """(device id, active profile index, "off" profile index, the profile to
    play with) of PipeWire's device for an ALSA card, or None."""
    try:
        out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=8, env=_pw_env()).stdout
        objs = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    for o in objs:
        info = o.get("info") or {}
        if o.get("type") == "PipeWire:Interface:Device" and \
                str((info.get("props") or {}).get("api.alsa.card")) == str(card):
            params = info.get("params") or {}
            active = (params.get("Profile") or [{}])[0].get("index")
            off = next((x.get("index") for x in params.get("EnumProfile") or [] if x.get("name") == "off"), 0)
            play = next((x.get("index") for x in params.get("EnumProfile") or []
                         if str(x.get("name", "")).startswith("output:")), None)
            return o["id"], active, off, active if active not in (None, off) else play
    return None


def _set_profile(dev, index):
    subprocess.run(["wpctl", "set-profile", str(dev), str(index)], capture_output=True, timeout=8, env=_pw_env())


MARKER = "lantern-hdmi-released"


def output_open(card, root="/proc/asound"):
    """Does any program have the card's playback device open? None if unknown."""
    states = []
    for path in glob.glob(f"{root}/card{card}/pcm*p/sub*/status"):
        try:
            with open(path) as f:
                states.append(f.read().strip() != "closed")
        except OSError:
            pass
    return any(states) if states else None


def wait_output(card, want_open, secs):
    """Wait until the card's playback device is open (or closed). True if it is."""
    import time
    end = time.monotonic() + secs
    while output_open(card) is not want_open:
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)
    return True


class CardHold:
    """Take an ALSA card from PipeWire (profile off) and give it back. A marker
    file records what to restore, so if this process dies, the next one (the
    session, after Moonlight exits) gives the card back (restore_released)."""

    def __init__(self, card):
        self.card = card
        self.held = None

    def acquire(self):
        """True once the card's output is really free. PipeWire can report its
        card as off and still play through it (seen after switching it off and
        on in quick succession), so the device itself decides, not the report."""
        found = pw_card(self.card)
        if not found:
            return False
        dev, active, off, play = found
        if play is None:
            return output_open(self.card) is not True
        with open(os.path.join(runtime_dir(), MARKER), "w") as f:
            f.write(f"{dev} {play}\n")
        self.held = (dev, play)
        for attempt in range(3):
            if attempt or (active == off and output_open(self.card)):
                _set_profile(dev, play)  # bring report and reality together first
                wait_output(self.card, True, 0.5)
            _set_profile(dev, off)
            if wait_output(self.card, False, 2) or output_open(self.card) is None:
                return True
        self.release()
        return False

    def release(self):
        if self.held:
            _set_profile(*self.held)
            self.held = None
            try:
                os.unlink(os.path.join(runtime_dir(), MARKER))
            except OSError:
                pass

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def restore_released():
    """Give PipeWire back a card a Dolby Digital session left turned off."""
    path = os.path.join(runtime_dir(), MARKER)
    try:
        dev, active = open(path).read().split()[:2]
    except (OSError, ValueError):
        return False
    _set_profile(dev, active)
    os.unlink(path)
    return True


def tone(layout, channel, seconds=1.0, lead=0.0, order=None):
    """A WAV (bytes) with a tone on one channel of the layout and silence on
    the others: 440 Hz for speakers, 50 Hz for the subwoofer, with soft edges.
    lead: seconds of silence first (a sound system locking onto Dolby Digital).
    order: the channel order of the samples (default: the layout's, which is
    PipeWire's and WAV's; ALSA devices want ALSA_ORDER)."""
    chans = order or LAYOUTS[layout]
    idx = chans.index(channel)
    freq = 50.0 if channel == "LFE" else 440.0
    n, fade, skip = int(RATE * seconds), int(RATE * 0.05), int(RATE * lead)
    data = array.array("h", bytes(2 * (n + skip) * len(chans)))
    for i in range(n):
        env = min(1.0, i / fade, (n - 1 - i) / fade)
        data[(skip + i) * len(chans) + idx] = int(0.4 * 32767 * env * math.sin(2 * math.pi * freq * i / RATE))
    raw = data.tobytes()  # little-endian on the Pi
    block = 2 * len(chans)
    hdr = b"RIFF" + (36 + len(raw)).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    hdr += (1).to_bytes(2, "little") + len(chans).to_bytes(2, "little") + RATE.to_bytes(4, "little")
    hdr += (RATE * block).to_bytes(4, "little") + block.to_bytes(2, "little") + (16).to_bytes(2, "little")
    return hdr + b"data" + len(raw).to_bytes(4, "little") + raw


class Speakers:
    def __init__(self, log=print, mock=False):
        self.log = log
        self.mock = mock
        self.lock = threading.Lock()

    def play(self, layout, channel, dolby_card=None):
        """Play one speaker's tone; returns when it's done. False if busy.
        dolby_card: send 5.1 to that card as Dolby Digital, the way games go."""
        if layout not in LAYOUTS or channel not in LAYOUTS[layout]:
            raise ValueError("unknown speaker")
        if not self.lock.acquire(blocking=False):
            return False
        try:
            if self.mock:
                import time
                time.sleep(1.0)
                return True
            if dolby_card is not None and layout == "5.1":
                return self._play_dolby(channel, dolby_card)
            fd, path = tempfile.mkstemp(suffix=".wav")
            with os.fdopen(fd, "wb") as f:
                f.write(tone(layout, channel))
            env = dict(os.environ)
            env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
            chans = LAYOUTS[layout]
            try:
                try:
                    subprocess.run(["pw-play", "--channels", str(len(chans)), "--channel-map", ",".join(chans), path],
                                   env=env, capture_output=True, timeout=10)
                except FileNotFoundError:  # PulseAudio instead of PipeWire
                    subprocess.run(["paplay", "--channel-map=" + ",".join(PULSE[c] for c in chans), path],
                                   env=env, capture_output=True, timeout=10)
            finally:
                os.unlink(path)
            return True
        finally:
            self.lock.release()

    def _play_dolby(self, channel, card):
        fd, path = tempfile.mkstemp(suffix=".wav")
        with os.fdopen(fd, "wb") as f:
            f.write(tone("5.1", channel, lead=0.8, order=ALSA_ORDER_51))
        try:
            with CardHold(card):
                r = subprocess.run(["aplay", "-q", "-D", DD_PCM, path], env=dd_env(card),
                                   capture_output=True, text=True, timeout=15)
                if r.returncode:
                    self.log(f"speakers: Dolby Digital: {r.stderr.strip()[-200:]}")
        finally:
            os.unlink(path)
        return True
