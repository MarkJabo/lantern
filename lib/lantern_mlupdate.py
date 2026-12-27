"""Keeping Moonlight up to date, carefully.

The installer adds Moonlight's own package source; after that nothing used to
update Moonlight. This does, under the same rules as Lantern's own updates:

  Check   once a week, Moonlight's package source only (lantern-priv moonlight check).
  Wait    a new version is installed only after Lantern has known about it for
          HOLD_DAYS: other people find its problems first.
  When    only while nobody uses Lantern (asleep, or long idle with sleep off),
          never during a game, and only while the PC answers, so the checks
          below can run. One attempt per version per day.
  Keep    the version it replaces (lantern-priv keeps its package).
  Check   right after installing: --version, `stream --help` still lists every
          option Lantern passes, and `list <PC>` works. A failed --version or a
          missing option puts the previous version back at once; a failed
          `list` only counts if the PC answered (else it's inconclusive and
          the games below decide).
  Watch   the next games on the new version. Two real failures in a row, an
          error exit or no picture at all, put the previous version back and
          hold Moonlight there (apt-mark hold). Quitting a game yourself never
          counts, however soon, and neither do games started while the PC
          didn't answer. PROBATION_GOOD good games end the watch.

Settings → Updates → "Update Moonlight automatically" turns it off.
"""
import json
import threading
import time
from pathlib import Path

CHECK_EVERY_S = 7 * 86400
HOLD_DAYS = 7
RETRY_S = 86400
QUICK_QUIT_S = 20
PROBATION_GOOD = 3
PROBATION_MAX_S = 21 * 86400
BAD_IN_A_ROW = 2
STOPPED_RCS = (130, 143)   # SIGINT / SIGTERM: Lantern (sleep timer, menu) or a person stopped it


def classify(rec):
    """good | bad | ignore, for one game on Moonlight (a streams.jsonl record)."""
    rc = rec.get("rc")
    dur = (rec.get("t1") or 0) - (rec.get("t0") or 0)
    if rc in STOPPED_RCS:
        return "ignore"
    if rc not in (0, None):
        return "bad"            # an error exit or a crash
    if dur < QUICK_QUIT_S:
        return "ignore"         # quit within 20 s: a person's choice, never a crash
    return "good" if rec.get("video") else "bad"   # no picture at all


class MoonlightUpdater:
    def __init__(self, state_dir, priv, verify, settings, log=print, now=time.time,
                 prepare=lambda: None, changed=lambda: None):
        """priv(args) -> dict of KEY=value lines from lantern-priv moonlight ...
        prepare() -> what verify needs from the version being replaced (taken before installing).
        verify(version, prepared) -> (ok, why); ok None = inconclusive (not Moonlight's fault).
        changed() -> called whenever the installed Moonlight changed.
        settings() -> dict (moonlight_auto_update)."""
        self.file = Path(state_dir) / "moonlight-update.json"
        self.streams = Path(state_dir) / "streams.jsonl"
        self.priv = priv
        self.verify = verify
        self.settings = settings
        self.log = log
        self.now = now
        self.prepare = prepare
        self.changed = changed
        self.launches = []      # (time, PC answered) for games started since Lantern started
        self._lock = threading.Lock()   # one apt job at a time; held = busy
        self.s = self._load()

    # ------------------------------------------------------------ state
    def _load(self):
        try:
            s = json.loads(self.file.read_text())
            if isinstance(s, dict):
                return s
        except (OSError, ValueError):
            pass
        return {}

    def _save(self):
        try:
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.s, indent=1))
            tmp.replace(self.file)
        except OSError:
            pass

    def _note(self, msg):
        self.s["note"] = {"t": self.now(), "msg": msg}
        self.log(f"moonlight update: {msg}")

    def _apply(self, r):
        for k in ("installed", "candidate", "saved"):
            if r.get(k.upper()) is not None:
                self.s[k] = r[k.upper()] or None
        if "HELD" in r:
            self.s["held"] = r["HELD"] == "1"

    @property
    def busy(self):
        return self._lock.locked()

    def try_begin(self):
        """Claim the apt work (before starting a thread for it). False if already running."""
        return self._lock.acquire(blocking=False)

    def end(self):
        if self._lock.locked():
            self._lock.release()

    def auto(self):
        return bool(self.settings().get("moonlight_auto_update", True))

    # ------------------------------------------------------------ checking
    def check(self, force=False):
        if not force and self.now() - self.s.get("checked", 0) < CHECK_EVERY_S:
            return
        r = self.priv(["check"])
        self.s["checked"] = self.now()
        if r.get("ERROR"):
            self.s["error"] = r["ERROR"]
        else:
            self.s["error"] = None
            self._apply(r)
            cand, inst = self.s.get("candidate"), self.s.get("installed")
            seen = self.s.get("seen", {})
            if cand and cand != inst:
                seen = {cand: seen.get(cand, self.now())}   # a newer one restarts the wait
            else:
                seen = {}
            self.s["seen"] = seen
        self._save()

    def waiting_until(self):
        cand = self.s.get("candidate")
        first = self.s.get("seen", {}).get(cand)
        return first + HOLD_DAYS * 86400 if first else None

    def due(self, ignore_busy=False):
        """A new version is ready to go in by itself (the idle rules are the caller's)."""
        cand, inst = self.s.get("candidate"), self.s.get("installed")
        if not self.auto() or (self.busy and not ignore_busy) or self.s.get("held") or self.s.get("probation"):
            return False
        if not cand or cand == inst or cand in self.s.get("bad", []):
            return False
        until = self.waiting_until()
        if not until or self.now() < until:
            return False
        return self.now() - self.s.get("tried", {}).get(cand, 0) >= RETRY_S

    # ------------------------------------------------------------ installing
    def maybe_install(self, pc_answers, claimed=False):
        """Called under the idle rules. pc_answers() -> True when the PC is online.
        claimed: the caller already did try_begin() (before starting this thread)."""
        if not claimed and not self.try_begin():
            return False
        try:
            if not self.due(ignore_busy=True) or not pc_answers():
                return False
            cand, prev = self.s["candidate"], self.s.get("installed")
            self.s.setdefault("tried", {})[cand] = self.now()
            # Watching starts before apt does, so a restart halfway still watches the games.
            self.s["probation"] = {"version": cand, "from": prev, "since": self.now(),
                                   "good": 0, "bad": 0, "upto": self.now()}
            self._save()
            before = self.prepare()
            self.log(f"moonlight update: installing {cand} (was {prev})")
            r = self.priv(["install", cand])
            self._apply(r)
            self.changed()
            if self.s.get("installed") != cand:
                self.s.pop("probation", None)
                self._note(f"couldn't install {cand}: {r.get('ERROR') or 'apt left ' + str(self.s.get('installed'))}")
                self._save()
                return False
            ok, why = self.verify(cand, before)
            if ok is False:
                self._rollback(f"Moonlight {cand} failed its checks ({why})", cand)
                return False
            self._note(f"installed {cand} (was {prev}); watching the next games"
                       + (f" (a check was inconclusive: {why})" if ok is None else ""))
            self._save()
            return True
        finally:
            self.end()

    def _rollback(self, why, version):
        r = self.priv(["rollback"])
        self._apply(r)
        self.changed()
        self.s.setdefault("bad", [])
        if version and version not in self.s["bad"]:
            self.s["bad"].append(version)
        self.s.pop("probation", None)
        if r.get("ERROR"):
            self._note(f"{why}; going back failed too: {r['ERROR']}")
        else:
            self._note(f"{why}, so Lantern went back to {self.s.get('installed')} and holds it there")
        self._save()

    # ------------------------------------------------------------ watching games
    def note_launch(self, pc_answered):
        self.launches = [x for x in self.launches if self.now() - x[0] < 6 * 3600][-20:]
        self.launches.append((self.now(), bool(pc_answered)))

    def _pc_answered_at(self, t0):
        """Whether the PC answered when this game was started; None if Lantern doesn't know."""
        best = None
        for t, ok in self.launches:
            if t - 5 <= t0 and t0 - t < 180:
                best = ok
        return best

    def _records(self, after):
        try:
            lines = self.streams.read_text().splitlines()[-50:]
        except OSError:
            return []
        out = []
        for ln in lines:
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if isinstance(rec, dict) and (rec.get("t1") or 0) > after:
                out.append(rec)
        return out

    def stream_ended(self):
        """Look at games that ended since the last look. Returns "rollback" when it went back."""
        if not self.s.get("probation") or not self.try_begin():
            return None
        try:
            return self._judge()
        finally:
            self.end()

    def _video_marker_works(self):
        """Some game ever logged its first picture: then "no picture" is a real signal."""
        return any(r.get("video") for r in self._records(0))

    def _judge(self):
        p = self.s.get("probation")
        if not p:
            return None
        if self.now() - p["since"] > PROBATION_MAX_S:
            self.s.pop("probation", None)
            self._note(f"keeping {p['version']}")
            self._save()
            return None
        for rec in self._records(p.get("upto", 0)):
            p["upto"] = max(p.get("upto", 0), rec.get("t1") or 0)
            if rec.get("moonlight") and rec["moonlight"] != p["version"]:
                continue
            kind = classify(rec)
            if kind == "bad" and self._pc_answered_at(rec.get("t0") or 0) is not True:
                kind = "ignore"   # the PC may simply have been off or unreachable
            if kind == "bad" and rec.get("rc") in (0, None) and not self._video_marker_works():
                kind = "ignore"   # never seen a picture logged: can't tell "no picture" apart
            if kind == "good":
                p["good"] += 1
                p["bad"] = 0
            elif kind == "bad":
                p["bad"] += 1
                self.log(f"moonlight update: a game on {p['version']} failed "
                         f"(exit {rec.get('rc')}, {'picture' if rec.get('video') else 'no picture'}); "
                         f"{p['bad']} in a row")
            if p["bad"] >= BAD_IN_A_ROW:
                self._rollback(f"Moonlight {p['version']} failed {p['bad']} games in a row", p["version"])
                return "rollback"
            if p["good"] >= PROBATION_GOOD:
                self.s.pop("probation", None)
                self._note(f"keeping {p['version']}: {p['good']} games went fine")
                self._save()
                return None
        self._save()
        return None

    def allow_again(self):
        """The person asked to let Moonlight update again after a rollback, including
        the version that was put back (its failures may not have been Moonlight's)."""
        if not self.try_begin():
            return
        try:
            r = self.priv(["unhold"])
            self._apply(r)
            self.s.pop("note", None)
            self.s["bad"] = []
            self.s["tried"] = {}
            self._save()
        finally:
            self.end()

    def check_now(self):
        if not self.try_begin():
            return
        try:
            self.check(force=True)
        finally:
            self.end()

    # ------------------------------------------------------------ for the UI
    def status(self):
        p = self.s.get("probation")
        cand, inst = self.s.get("candidate"), self.s.get("installed")
        newer = bool(cand and inst and cand != inst and cand not in self.s.get("bad", []))
        return {"installed": inst, "candidate": cand if newer else None, "held": bool(self.s.get("held")),
                "auto": self.auto(), "waiting_until": self.waiting_until() if newer else None,
                "checked": self.s.get("checked"), "error": self.s.get("error"),
                "watching": p["version"] if p else None, "note": (self.s.get("note") or {}).get("msg")}
