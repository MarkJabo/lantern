"""
Play history and favorites, per PC and game, kept on the Pi only
(~/.config/lantern/library.json):

    {host_key: {app: {"plays": 3, "last": 1764300000.0, "fav": true}}}

The home screen sorts by these (recently played, most played, A-Z, Z-A, with
favorites first). Nothing here leaves the Pi.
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
