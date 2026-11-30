"""
Game art for the shelf, cached on the Pi (~/.cache/lantern/art).

In order of preference:
  1. The cover the PC itself serves (the box art classic Moonlight shows),
     unless it's one of the host's built-in placeholder images.
  2. Steam's public CDN vertical cover (library_600x900), when Steam's store
     search has this game (see best_match for what counts).
  3. SteamGridDB (600x900 grids), if the user entered an API key.
  4. Nothing: the UI draws its generated art.

Lookups that found nothing are remembered for a week, so nothing repeats on
every boot. Downloads run on one background thread, gently.
"""

import hashlib
import json
import queue
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = "Lantern (+https://github.com/MarkJabo/lantern)"
MISS_RETRY = 7 * 86400

# Built-in images that Sunshine / Apollo-family hosts hand out when an app has
# no cover of its own (sha256). They're public files from those projects.
PLACEHOLDERS = {
    "d9164ebd069b5f735eb8efc557801778498da37f572ef70e3d35604739e6c613",  # box.png
    "477c3fbcd1e9c796a0e23bd201220706c30cd787e5be5753f9e0d385b7577761",  # desktop.png
    "d78b2200827aee21f1d5549e229d8629d711558348737b1dd6456ebf30b1a418",  # desktop-alt.png
    "ed59b134e64597baeb109a3567ad7c29936e77d0074398a5ad23606fb48d3108",  # steam.png
    "05d29b6435e76d757d9e516b7b72532c4af09c574cabc2d3578ecd3908db46b4",  # remote-input.png
    "8fc6be402e1492cbc115c4369f80179b8dab8c38918c3128c2c33a41b4d41c8e",  # remote-monitor.png
    "c8ec969c12824dc05c96f06f47848727347e81ef1484c2f03025789ff2435673",  # input_only.png
    "15997479b611b2d7c7f7f360087500c7d6b889cbde2f86601228c5e91a93d5ec",  # playnite_boxart.png
    "87a2b8faf1875d732f8d2dcd6c330771b032b0077e24eaa0ee4b3267a0180640",  # template.png
    "8ebcf8363453673ba309597980bdbedacc85347376d580cf90c320a47f1a9398",  # virtual_desktop.png
}
# Apps that aren't games: never look them up online.
NOT_GAMES = re.compile(r"^(desktop|steam( big picture)?|big picture|remote (input|monitor)|virtual desktop|"
                       r"playnite.*|terminate|resume|input only|launcher)$", re.I)


def norm(name):
    """Comparable form of a game name: 'Hades II™: Remastered' -> 'hades ii remastered'."""
    s = re.sub(r"[™®©]", "", name or "").lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def best_match(name, candidates):
    """Index of the candidate title that is this game, or None.

    An exact match wins; otherwise a title whose part before or after a colon
    or dash is the name ("Tears of the Kingdom" is "The Legend of Zelda: Tears
    of the Kingdom"; "Avatar" is "Avatar: Frontiers of Pandora"). Candidates
    come in the search's own ranking, so the first such title is taken.
    """
    target = norm(name)
    if not target:
        return None
    titles = [c or "" for c in candidates]
    for i, t in enumerate(titles):
        if norm(t) == target:
            return i
    for i, t in enumerate(titles):
        parts = [norm(x) for x in re.split(r"\s*(?::|\s[-–—]\s)\s*", t)]
        if len(parts) > 1 and target in parts:
            return i
    return None


def is_placeholder(data, seen=None, owner=None):
    """seen: {sha256: owner} shared across lookups; owner: who this image is for."""
    if not data or len(data) < 4096:
        return True  # tiny images are icons or blanks
    h = hashlib.sha256(data).hexdigest()
    if h in PLACEHOLDERS:
        return True
    if seen is not None:
        # The same image for two different apps is a host default. The same
        # app asking again (after a refresh) is just its own cover.
        first = seen.setdefault(h, owner)
        if first != owner:
            return True
    return False


def image_ext(data):
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


class Art:
    def __init__(self, cache_dir, hub, settings, secret, host_fetch, log=print, mock=False):
        """settings(): dict; secret(name): str|None; host_fetch(address, app_id): bytes|None."""
        self.dir = Path(cache_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.hub = hub
        self.settings = settings
        self.secret = secret
        self.host_fetch = host_fetch
        self.log = log
        self.mock = mock
        self.index_file = self.dir / "index.json"
        try:
            self.index = json.loads(self.index_file.read_text())
        except (OSError, ValueError):
            self.index = {}
        self.lock = threading.Lock()
        self.q = queue.Queue()
        self.pending = set()
        threading.Thread(target=self._worker, daemon=True, name="art").start()

    # ------------------------------------------------------------ public
    def key(self, host_key, app):
        return hashlib.sha1(f"{host_key}\0{app}".encode()).hexdigest()[:16]

    def lookup(self, host_key, app):
        """URL path of cached art, or None."""
        with self.lock:
            e = self.index.get(self.key(host_key, app))
        if e and e.get("file") and (self.dir / e["file"]).exists():
            return f"/api/art/{e['file']}?v={int(e.get('t', 0))}"
        return None

    def want(self, host_key, address, apps):
        """apps: [(app_id or None, name)]. Queue lookups for anything not cached or recently missed."""
        if not self.settings().get("art", True):
            return
        now = time.time()
        for app_id, name in apps:
            k = self.key(host_key, name)
            with self.lock:
                e = self.index.get(k)
            if e and (e.get("file") or now - e.get("miss", 0) < MISS_RETRY):
                continue
            if k in self.pending:
                continue
            self.pending.add(k)
            self.q.put((k, host_key, address, app_id, name))

    def refresh(self, host_key=None):
        with self.lock:
            for k, e in list(self.index.items()):
                if host_key is None or e.get("host") == host_key:
                    if e.get("file"):
                        try:
                            (self.dir / e["file"]).unlink()
                        except OSError:
                            pass
                    del self.index[k]
            self._save()

    def file_path(self, name):
        p = (self.dir / name).resolve()
        if p.parent != self.dir.resolve() or not p.is_file():
            return None
        return p

    # ------------------------------------------------------------ internals
    def _save(self):
        tmp = self.index_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.index))
        tmp.replace(self.index_file)

    def _get(self, url, headers=None, timeout=12, limit=8 << 20):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(limit)

    def _steam(self, name):
        q = urllib.parse.quote(name)
        data = json.loads(self._get(f"https://store.steampowered.com/api/storesearch/?term={q}&cc=us&l=en"))
        items = data.get("items", [])
        i = best_match(name, [it.get("name") for it in items])
        if i is None:
            return None
        for host in ("shared.cloudflare.steamstatic.com/store_item_assets", "cdn.cloudflare.steamstatic.com"):
            try:
                img = self._get(f"https://{host}/steam/apps/{items[i]['id']}/library_600x900.jpg")
                if image_ext(img):
                    return img
            except Exception:
                continue
        return None

    def _sgdb(self, name):
        key = self.secret("steamgriddb")
        if not key:
            return None
        auth = {"Authorization": f"Bearer {key}"}
        q = urllib.parse.quote(name)
        found = json.loads(self._get(f"https://www.steamgriddb.com/api/v2/search/autocomplete/{q}", auth))
        games = found.get("data", [])
        i = best_match(name, [g.get("name") for g in games])
        if i is None:
            return None
        grids = json.loads(self._get(
            f"https://www.steamgriddb.com/api/v2/grids/game/{games[i]['id']}?dimensions=600x900&types=static", auth))
        for g in grids.get("data", []):
            if g.get("url"):
                img = self._get(g["url"])
                if image_ext(img):
                    return img
        return None

    def _resolve(self, host_key, address, app_id, name, seen):
        if app_id is not None and self.host_fetch:
            try:
                data = self.host_fetch(address, app_id)
                if data and image_ext(data) and not is_placeholder(data, seen, (host_key, name)):
                    return data, "pc"
            except Exception as e:
                self.log(f"art: {name}: from the PC: {e!r}")
        if NOT_GAMES.match(name.strip()):
            return None, None
        for source, fn in (("steam", self._steam), ("steamgriddb", self._sgdb)):
            try:
                data = fn(name)
                if data:
                    return data, source
            except Exception as e:
                self.log(f"art: {name}: {source}: {e.__class__.__name__}")
            time.sleep(0.5)  # be gentle with public APIs
        return None, None

    def _worker(self):
        seen = {}
        while True:
            k, host_key, address, app_id, name = self.q.get()
            try:
                if self.mock or not self.settings().get("art", True):
                    continue
                data, source = self._resolve(host_key, address, app_id, name, seen)
                with self.lock:
                    if data:
                        fname = f"{k}.{image_ext(data)}"
                        (self.dir / fname).write_bytes(data)
                        self.index[k] = {"host": host_key, "app": name, "file": fname, "source": source,
                                         "t": time.time()}
                    else:
                        self.index[k] = {"host": host_key, "app": name, "miss": time.time()}
                    self._save()
                if data:
                    self.log(f"art: {name}: from {source}")
                    self.hub.publish("art", {"host": host_key, "app": name, "url": self.lookup(host_key, name)})
            except Exception as e:
                self.log(f"art: {name}: {e!r}")
            finally:
                self.pending.discard(k)


# ---------------------------------------------------------------- genres
# Rows of games by genre under the main shelf (like a streaming service's
# home screen). Genres come from Steam's public store data, looked up once per
# game and cached on the Pi by name; games Steam doesn't know (emulated or
# non-Steam games) simply have none and stay in the main row.
GENRE_SKIP = {"free to play", "early access", "massively multiplayer", "utilities", "education",
              "software training", "design & illustration", "animation & modeling", "video production",
              "audio production", "photo editing", "web publishing", "game development", "accounting"}
MOCK_GENRES = {
    "Elden Ring": ["Action", "RPG"], "Hades II": ["Action", "Indie", "RPG"],
    "Balatro": ["Casual", "Indie", "Strategy"], "Cyberpunk 2077": ["RPG"],
    "Hollow Knight: Silksong": ["Action", "Adventure", "Indie"],
    "Forza Horizon 5": ["Action", "Adventure", "Racing", "Simulation", "Sports"],
    "Outer Wilds": ["Action", "Adventure", "Indie"],
}


class Genres:
    def __init__(self, path, hub, settings, log=print, mock=False):
        self.path = Path(path)
        self.hub = hub
        self.settings = settings
        self.log = log
        self.mock = mock
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}
        self.lock = threading.Lock()
        self.q = queue.Queue()
        self.pending = set()
        threading.Thread(target=self._worker, daemon=True, name="genres").start()

    def get(self, apps):
        """{app: [genre, ...]} for the games whose genres are known."""
        if self.mock:
            return {a: MOCK_GENRES[a] for a in apps if a in MOCK_GENRES}
        with self.lock:
            out = {}
            for a in apps:
                e = self.data.get(norm(a))
                if e and e.get("g"):
                    out[a] = e["g"]
            return out

    def want(self, host_key, apps):
        """Queue lookups for games not looked up yet (misses retry weekly)."""
        if self.mock or not self.settings().get("shelf_genres", True):
            return
        now = time.time()
        for a in apps:
            if NOT_GAMES.match(a.strip()):
                continue
            k = norm(a)
            with self.lock:
                e = self.data.get(k)
            if (e and (e.get("g") or now - e.get("t", 0) < MISS_RETRY)) or k in self.pending:
                continue
            self.pending.add(k)
            self.q.put((host_key, a))

    def _get_json(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read(4 << 20))

    def _lookup(self, name):
        q = urllib.parse.quote(name)
        items = self._get_json(f"https://store.steampowered.com/api/storesearch/?term={q}&cc=us&l=en").get("items", [])
        i = best_match(name, [it.get("name") for it in items])
        if i is None:
            return []
        appid = items[i]["id"]
        time.sleep(0.5)  # be gentle with Steam's public API
        d = self._get_json(f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=genres&l=english")
        g = ((d.get(str(appid)) or {}).get("data") or {}).get("genres") or []
        return [x["description"] for x in g
                if x.get("description") and x["description"].lower() not in GENRE_SKIP]

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        tmp.replace(self.path)

    def _worker(self):
        while True:
            host_key, name = self.q.get()
            k = norm(name)
            try:
                try:
                    g = self._lookup(name)
                    entry = {"g": g, "t": time.time()}
                    if g:
                        self.log(f"genres: {name}: {', '.join(g)}")
                except Exception as e:  # offline or rate limited: try again in an hour
                    self.log(f"genres: {name}: {e.__class__.__name__}")
                    entry = {"g": [], "t": time.time() - MISS_RETRY + 3600}
                with self.lock:
                    self.data[k] = entry
                    self._save()
            finally:
                self.pending.discard(k)
                time.sleep(1.0)
            if self.q.empty():
                self.hub.publish("genres", {"host": host_key})
