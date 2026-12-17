"""
Play history and favorites, per PC and game, kept on the Pi only
(~/.config/lantern/library.json):

    {host_key: {app: {"plays": 3, "last": 1764300000.0, "fav": true, "added": 1764000000.0}}}

The home screen sorts by these (recently played, most played, recently added,
A-Z, Z-A, with favorites first). "added" is when Lantern first saw the game
in the PC's list; games already there the first time count as 0 (older than
any game added later). Nothing here leaves the Pi.
"""

import json
import os
import threading
import time
from pathlib import Path


class Library:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _read(self):
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.path)

    def for_host(self, host_key):
        with self.lock:
            return self._read().get(host_key, {})

    def note_apps(self, host_key, apps, now=None):
        """Remember when each game first appeared in a PC's list; returns the
        PC's entries. The first list Lantern sees for a PC is its baseline."""
        with self.lock:
            data = self._read()
            h = data.setdefault(host_key, {})
            baseline = not any("added" in e for e in h.values() if isinstance(e, dict))
            t = float(now if now is not None else time.time())
            changed = False
            for a in apps:
                e = h.setdefault(a, {})
                if "added" not in e:
                    e["added"] = 0.0 if baseline else t
                    changed = True
            if changed:
                self._write(data)
            return h

    def forget_keys(self, keys):
        """Drop these keys from every entry (data of features that are gone)."""
        with self.lock:
            data, changed = self._read(), False
            for host in data.values():
                for e in host.values() if isinstance(host, dict) else ():
                    for k in keys:
                        if isinstance(e, dict) and e.pop(k, None) is not None:
                            changed = True
            if changed:
                self._write(data)
            return changed

    def record_play(self, host_key, app, now=None):
        with self.lock:
            data = self._read()
            e = data.setdefault(host_key, {}).setdefault(app, {})
            e["plays"] = int(e.get("plays", 0)) + 1
            e["last"] = float(now if now is not None else time.time())
            self._write(data)
            return e

    def set_favorite(self, host_key, app, fav):
        with self.lock:
            data = self._read()
            e = data.setdefault(host_key, {}).setdefault(app, {})
            if fav:
                e["fav"] = True
            else:
                e.pop("fav", None)
                if not e:
                    data[host_key].pop(app, None)
            self._write(data)
            return e
