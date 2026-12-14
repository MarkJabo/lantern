"""
Automatic per-game frame rate.

A game that can't hold the stream's 120 fps looks uneven on a fixed-rate TV:
the Pi 5 has no variable refresh rate, so at a 120 Hz output every frame the
PC doesn't deliver in time is held for a second refresh. Measured on a Pi 5
(GTA VI, frame-by-frame display times): uneven frames per second came to
roughly 0.8 x (120 - the game's fps), about 7/s at ~110 fps, 18/s at ~100,
30/s at ~80. At 60 fps (shown for exactly two refreshes each) the same game
had about 1.5-2.7 uneven frames/s. So a game that averages below HOLD_FPS
over a full session gets 60 fps from its next launch, by itself.

Every RETRY_EVERY-th launch at 60 tries 120 again for one session and goes
back to 120 if the game now holds it. Games whose frame rate was set by hand
(per-game settings) are never changed, and nothing happens unless the stream
would otherwise run at 120.

State lives in the game's library entry (lantern_library), on the Pi only:
    auto_fps       60 while the game is on the automatic fallback
    auto_launches  launches at 60 since then (for the retry)
    retry_due      the next launch tries 120 (until one full session decides)
    auto_note      "down" / "up": a one-time note for the next launch screen
    perf           the last few sessions: rate, fps shown, length
"""

import re

RATE = 120          # the stream rate this applies to
FALLBACK = 60       # half of it: every frame shown for exactly two refreshes
HOLD_FPS = 115.0    # average fps a game needs at 120 to stay there
MIN_SECS = 180      # a session must be this long to decide anything
RETRY_EVERY = 10    # launches at 60 between tries at 120

NOTES = {
    "down": "{app} runs smoother at 60. Changed automatically.",
    "up": "{app} now holds 120 fps. Back to 120 automatically.",
    "retry": "Trying {app} at 120 fps again for this session.",
}


def parse_session(text):
    """Moonlight's end-of-stream stats from its log for one session:
    {"rate": stream fps, "fps": average fps shown, "secs": length} or None."""
    rate = re.findall(r"Video stream is \d+x\d+x(\d+)", text)
    shown = re.findall(r"Rendering frame rate: ([\d.]+) FPS", text)
    stamps = re.findall(r"^(\d\d):(\d\d):(\d\d) - ", text, re.M)
    if not rate or not shown:
        return None
    secs = max((int(h) * 3600 + int(m) * 60 + int(s) for h, m, s in stamps), default=0)
    return {"rate": int(rate[-1]), "fps": float(shown[-1]), "secs": secs}


def retry_due(entry):
    return bool(entry.get("retry_due")) or (entry.get("auto_launches", 0) + 1) % RETRY_EVERY == 0


def plan(entry, base_fps, manual):
    """What this launch does: (fps to use instead, or None; mode).
    mode: "fixed" (set by hand), "off" (the stream isn't 120 anyway),
    "120", "60" or "retry" (120 once, to see if the game holds it now)."""
    if manual:
        return None, "fixed"
    if str(base_fps) != str(RATE):
        return None, "off"
    if entry.get("auto_fps") == FALLBACK:
        if retry_due(entry):
            return None, "retry"
        return FALLBACK, "60"
    return None, "120"


def launched(entry, mode):
    """Count a launch (call once per launch, after plan)."""
    if mode in ("60", "retry"):
        entry["auto_launches"] = entry.get("auto_launches", 0) + 1
    if mode == "retry":
        entry["retry_due"] = True  # until a full session decides
    entry.pop("auto_note", None)  # shown on this launch's screen


def note(entry, mode, app):
    """The launch screen's one-line note for this launch, or None."""
    key = entry.get("auto_note") or ("retry" if mode == "retry" else None)
    return NOTES[key].format(app=app) if key in NOTES else None


def evaluate(entry, session, mode, now):
    """After a stream: record it and decide. Returns "down", "up", "stay" or None (no decision)."""
    if mode not in ("120", "60", "retry") or not session:
        return None
    perf = entry.setdefault("perf", [])
    perf.append({"t": round(now), "rate": session["rate"], "fps": round(session["fps"], 1), "secs": session["secs"]})
    del perf[:-5]
    if mode == "60" or session["rate"] != RATE or session["secs"] < MIN_SECS:
        return None  # nothing to decide (a short retry stays due)
    holds = session["fps"] >= HOLD_FPS
    if mode == "120":
        if holds:
            return "stay"
        entry.update(auto_fps=FALLBACK, auto_launches=0, auto_note="down")
        entry.pop("retry_due", None)
        return "down"
    entry.pop("retry_due", None)  # mode == "retry"
    if holds:
        for k in ("auto_fps", "auto_launches"):
            entry.pop(k, None)
        entry["auto_note"] = "up"
        return "up"
    entry["auto_launches"] = 0
    return "stay"
