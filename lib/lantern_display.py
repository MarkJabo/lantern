"""
The TV's display modes, and what a stream's frame rate will look like on them.

A 120 fps stream on an HDMI output running at 60 Hz shows only every other
frame: Moonlight reports half the frames as "dropped due to network jitter"
and adds a frame of latency. Moonlight avoids that on its own by switching
the TV to a mode that matches the stream, but only if the TV offers one. This
module reads the modes the TV offers (kmsprint, from kms++-utils), predicts
the mode Moonlight will pick, and caps the stream's frame rate when no mode
can show it.

Moonlight's rule (app/streaming/session.cpp, updateOptimalWindowDisplayMode,
on KMSDRM where it matches the display to the video): among modes at least
as large as the video whose refresh rate the stream's fps divides evenly,
take the highest refresh rate, preferring the closest aspect ratio. With no
such mode it keeps the desktop mode (the TV's preferred mode, e.g. 4K60).
"""

import hashlib
import re
import subprocess
from pathlib import Path

FPS_OPTIONS = (120, 90, 60, 30)


def parse_kmsprint(text):
    """{connector: {"connected": bool, "modes": [(w, h, hz)], "preferred": (w, h, hz)|None}}
    from `kmsprint -m`. Interlaced modes are skipped (Moonlight can't use them well)."""
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^Connector \d+ \(\d+\) (\S+) \((\w+)\)", line)
        if m:
            cur = out.setdefault(m.group(1), {"connected": m.group(2) == "connected", "modes": [], "preferred": None})
            continue
        if cur is None:
            continue
        # "   0 3840x2160@60.00  594.000 3840/176/88/296/+  2160/8/10/72/+  60 (60.00) P|D  16:9"
        m = re.match(r"^\s*\d+\s+(\d+)x(\d+)(i?)@([\d.]+)\s.*?\)\s*(\S*)", line)
        if not m or m.group(3):
            continue
        mode = (int(m.group(1)), int(m.group(2)), int(round(float(m.group(4)))))
        cur["modes"].append(mode)
        if cur["preferred"] is None and "P" in m.group(5).split("|"):
            cur["preferred"] = mode
    for c in out.values():
        if c["preferred"] is None and c["modes"]:
            c["preferred"] = c["modes"][0]
        # SDL lists each size/refresh once, largest first.
        c["modes"] = sorted(set(c["modes"]), key=lambda m: (-m[0], -m[1], -m[2]))
    return out


def moonlight_mode(modes, desktop, w, h, fps):
    """The display mode Moonlight will switch to for a w x h stream at fps."""
    best, best_ar = None, 0.0
    video_ar = w / h
    for mw, mh, hz in modes:
        if mw >= w and mh >= h and hz % fps == 0:
            ar = mw / mh
            if (best is None or hz >= best[2]) and (best_ar == 0 or abs(video_ar - ar) <= abs(video_ar - best_ar)):
                best, best_ar = (mw, mh, hz), ar
    return best or desktop


def plays_smoothly(mode, fps):
    return mode is not None and mode[2] >= fps and mode[2] % fps == 0


def check(modes, desktop, resolution, fps):
    """What happens to a stream on this TV. Returns
    {ok, mode: [w, h, hz], fps, capped_from, message, suggest}."""
    w, h = (int(x) for x in str(resolution).split("x"))
    fps = int(fps)
    res = {"ok": True, "mode": None, "fps": fps, "capped_from": None, "message": None, "suggest": None}
    if not modes or not desktop:
        res["message"] = None  # unknown TV: leave the stream alone
        return res
    mode = moonlight_mode(modes, desktop, w, h, fps)
    res["mode"] = list(mode)
    if plays_smoothly(mode, fps):
        return res
    # The TV can't show this frame rate at this resolution: cap to the highest
    # one it can, so frames aren't thrown away and no latency is added.
    for f in FPS_OPTIONS:
        if f < fps:
            m = moonlight_mode(modes, desktop, w, h, f)
            if plays_smoothly(m, f):
                res.update(ok=False, fps=f, capped_from=fps, mode=list(m))
                break
    else:
        res.update(ok=False)
    higher = sorted({(mw, mh) for mw, mh, hz in modes if hz >= fps and hz % fps == 0}, reverse=True)
    if higher:
        res["suggest"] = f"{higher[0][0]}x{higher[0][1]}"
    label = res_label(resolution)
    if res["capped_from"]:
        res["message"] = (f"Your TV can't show {fps} Hz at {label}, so streams play at {res['fps']} fps "
                          f"(the TV runs at {res['mode'][2]} Hz).")
    else:
        res["message"] = f"Your TV can't show {fps} fps at {label}."
    if res["suggest"]:
        res["message"] += f" For {fps} fps, choose {res_label(res['suggest'])}."
    return res


RES_LABELS = {"1280x720": "720p", "1920x1080": "1080p", "2560x1440": "1440p", "3840x2160": "4K"}


def res_label(r):
    return RES_LABELS.get(str(r), str(r))


class Display:
    """Reads the connected HDMI TV's modes, cached until its EDID changes."""

    def __init__(self, mock=False, sys_root="/sys"):
        self.mock = mock
        self.sys_root = sys_root
        self._key = None
        self._info = None

    def _edid_key(self):
        parts = []
        for c in sorted(Path(self.sys_root, "class/drm").glob("card*-HDMI-A-*")):
            try:
                status = (c / "status").read_text().strip()
                edid = (c / "edid").read_bytes() if status == "connected" else b""
            except OSError:
                continue
            parts.append(c.name + status + hashlib.md5(edid).hexdigest())
        return "|".join(parts)

    def info(self):
        """{"connector", "modes", "desktop"} for the connected TV, or None."""
        if self.mock:
            modes = [(3840, 2160, 60), (3840, 2160, 30), (2560, 1440, 120), (1920, 1080, 120), (1920, 1080, 60)]
            return {"connector": "HDMI-A-1", "modes": modes, "desktop": (3840, 2160, 60)}
        key = self._edid_key()
        if key and key == self._key:
            return self._info
        try:
            text = subprocess.run(["kmsprint", "-m"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):
            text = ""
        info = None
        for name, c in parse_kmsprint(text).items():
            if c["connected"] and c["modes"] and name.startswith("HDMI"):
                info = {"connector": name, "modes": c["modes"], "desktop": c["preferred"]}
                break
        self._key, self._info = key, info
        return info

    def check(self, resolution, fps):
        i = self.info()
        if not i:
            return {"ok": True, "mode": None, "fps": int(fps), "capped_from": None, "message": None,
                    "suggest": None, "known": False}
        r = check(i["modes"], i["desktop"], resolution, fps)
        r["known"] = True
        return r

    def summary(self):
        """Highest refresh rate per resolution, for Settings."""
        i = self.info()
        if not i:
            return None
        best = {}
        for w, h, hz in i["modes"]:
            best[(w, h)] = max(best.get((w, h), 0), hz)
        return {"desktop": list(i["desktop"]) if i["desktop"] else None,
                "modes": [[w, h, hz] for (w, h), hz in sorted(best.items(), reverse=True)]}
