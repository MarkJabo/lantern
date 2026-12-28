"""Stream chosen games with another Moonlight build (Pi-only trial, branch haptics-pi).

~/.config/lantern/moonlight-fork.json:
    {"binary": "/opt/moonlight-haptics/bin/moonlight"}
Which games use it is a per-game setting, "Moonlight build" (profile key
moonlight_build = "haptics"); every game defaults to stock Moonlight. No
file or a missing binary means stock Moonlight for every game, and the
setting isn't offered. Pairing, listing and the flag list always use stock
Moonlight: the fork shares its pairing, and its `stream --help` hangs
without a display.
"""
import json
import os
from pathlib import Path

FORK_NAME = "moonlight"   # the fork's process name, for stopping it
PROFILE_KEY = "moonlight_build"
HAPTICS = "haptics"


def binary(conf_dir):
    """The fork's binary if it is set up and runnable, else None."""
    try:
        b = json.loads((Path(conf_dir) / "moonlight-fork.json").read_text()).get("binary")
        if isinstance(b, str) and os.access(b, os.X_OK):
            return b
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None


def stream_binary(conf_dir, settings, stock):
    """The Moonlight to stream with, from a game's merged settings."""
    if settings.get(PROFILE_KEY) == HAPTICS:
        return binary(conf_dir) or stock
    return stock


def clean(conf_dir, value):
    """Validate a profile value: (ok, value). Only offered with the fork installed."""
    return (value == HAPTICS and binary(conf_dir) is not None), value
