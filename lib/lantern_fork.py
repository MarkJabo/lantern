"""DualSense wave haptics: stream chosen games with the haptics build of Moonlight.

`lantern haptics on` (or yes at install time) puts the build in
/opt/moonlight-haptics (see lantern-haptics). Which games use it is a per-game
setting, "Moonlight build" (profile key moonlight_build = "haptics"); every game
defaults to the standard Moonlight. Without the build, the setting isn't
offered and every game uses the standard Moonlight.

~/.config/lantern/moonlight-fork.json, if present, points at another build
instead (for testing one): {"binary": "/path/to/moonlight"}.

Pairing, listing and the flag list always use the standard Moonlight: the
haptics build shares its pairing, and its `stream --help` hangs without a
display.
"""
import json
import os
from pathlib import Path

FORK_NAME = "moonlight"   # the build's process name, for stopping it
DEFAULT_BINARY = "/opt/moonlight-haptics/bin/moonlight"
PROFILE_KEY = "moonlight_build"
HAPTICS = "haptics"
# Its controller log lines (haptics and speaker summaries) are at info level.
ENV = ["SDL_LOGGING=app=info,input=info"]


def binary(conf_dir, default=DEFAULT_BINARY):
    """The haptics build if it is installed and runnable, else None."""
    b = default
    try:
        b = json.loads((Path(conf_dir) / "moonlight-fork.json").read_text()).get("binary")
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    if isinstance(b, str) and os.access(b, os.X_OK):
        return b
    return None


def stream_binary(conf_dir, settings, stock, default=DEFAULT_BINARY):
    """The Moonlight to stream with, from a game's merged settings."""
    if settings.get(PROFILE_KEY) == HAPTICS:
        return binary(conf_dir, default) or stock
    return stock


def clean(conf_dir, value, default=DEFAULT_BINARY):
    """Validate a profile value: (ok, value). Only offered with the build installed."""
    return (value == HAPTICS and binary(conf_dir, default) is not None), value
