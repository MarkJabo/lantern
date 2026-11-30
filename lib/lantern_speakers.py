"""
Speaker test: a short tone on one speaker at a time, for stereo, 5.1 or 7.1,
played through PipeWire (pw-play) like any other sound from the Pi.

Also reads what the TV (or receiver) says it accepts, from the HDMI ELD the
kernel exposes in /proc/asound: how many channels of plain PCM, and which
compressed surround formats. When the TV takes only stereo PCM, the Pi's
output is stereo and PipeWire mixes a 5.1 or 7.1 sound down to it, so every
speaker in the test (and every channel of a game's surround) comes out of the
left and right.
"""

import array
import glob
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
            return info
    return None


def tone(layout, channel, seconds=1.0):
    """A WAV (bytes) with a tone on one channel of the layout and silence on
    the others: 440 Hz for speakers, 50 Hz for the subwoofer, with soft edges."""
    chans = LAYOUTS[layout]
    idx = chans.index(channel)
    freq = 50.0 if channel == "LFE" else 440.0
    n, fade = int(RATE * seconds), int(RATE * 0.05)
    data = array.array("h", bytes(2 * n * len(chans)))
    for i in range(n):
        env = min(1.0, i / fade, (n - 1 - i) / fade)
        data[i * len(chans) + idx] = int(0.4 * 32767 * env * math.sin(2 * math.pi * freq * i / RATE))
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

    def play(self, layout, channel):
        """Play one speaker's tone; returns when it's done. False if busy."""
        if layout not in LAYOUTS or channel not in LAYOUTS[layout]:
            raise ValueError("unknown speaker")
        if not self.lock.acquire(blocking=False):
            return False
        try:
            if self.mock:
                import time
                time.sleep(1.0)
                return True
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
