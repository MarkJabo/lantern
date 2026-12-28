"""Stream chosen games with another Moonlight build (Pi-only trial, branch haptics-pi).

~/.config/lantern/moonlight-fork.json:
    {"binary": "/opt/moonlight-haptics/bin/moonlight", "games": ["Game name", ...]}
"games": ["*"] streams every game with it. No file, a missing binary or a game
not listed means stock Moonlight. Pairing, listing and the flag list always use
stock Moonlight: the fork shares its pairing, and its `stream --help` hangs
without a display.
"""
import json
import os
from pathlib import Path

FORK_NAME = "moonlight"   # the fork's process name, for stopping it


def stream_binary(conf_dir, app, stock):
    try:
        cfg = json.loads((Path(conf_dir) / "moonlight-fork.json").read_text())
        binary, games = cfg.get("binary"), cfg.get("games") or []
        if isinstance(binary, str) and os.access(binary, os.X_OK) and ("*" in games or app in games):
            return binary
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return stock
