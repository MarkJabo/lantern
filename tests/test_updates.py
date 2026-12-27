"""Updates: release channels, idle updates with sleep off, and Moonlight updates
with a waiting period, checks and automatic rollback.

Run: python3 -m unittest discover tests
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lantern_mlupdate as mlu  # noqa: E402
import lantern_release as rel  # noqa: E402
from test_tv_rules import Rig  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


# ------------------------------------------------------------------ channels
class Channels(unittest.TestCase):
    def test_names(self):
        for ok in ("stable", "main", "release-channels", "fix/cec", "v1.2"):
            self.assertTrue(rel.valid_channel(ok), ok)
        for bad in ("", "-rf", "../etc", "a..b", "a b", "x;rm", "main/", "$(id)", "a" * 101):
            self.assertFalse(rel.valid_channel(bad), bad)

    def test_no_file_means_stable(self):
        self.assertEqual(rel.read_channel("/nonexistent/channel"), "stable")

    def test_file_and_garbage(self):
        d = tempfile.mkdtemp()
        f = Path(d, "channel")
        f.write_text("main\n")
        self.assertEqual(rel.read_channel(str(f)), "main")
        f.write_text("$(reboot)\n")
        self.assertEqual(rel.read_channel(str(f)), "stable")

    def test_versions(self):
        self.assertTrue(rel.is_newer("v0.4.0", "0.3.0"))
        self.assertTrue(rel.is_newer("0.10.0", "0.9.9"))
        self.assertFalse(rel.is_newer("0.3.0", "0.3.0"))
        self.assertFalse(rel.is_newer("0.3.0", "0.4.0"))
        self.assertFalse(rel.is_newer("0.4.0", "dev"))
        self.assertFalse(rel.is_newer(None, "0.3.0"))
        self.assertTrue(rel.is_newer("0.5.0", "0.4.0-dev"))   # a dev build still gets releases
        self.assertTrue(rel.is_newer("0.4.1", "0.4.1-dev"))
        self.assertFalse(rel.is_newer("0.4.1-dev", "0.4.1"))

    def test_main_version_is_a_plain_release_number(self):
        # main must always be releasable as is: VERSION is X.Y.Z, the tag is vX.Y.Z.
        v = (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
        self.assertRegex(v, r"^\d+\.\d+\.\d+$")


class Availability(unittest.TestCase):
    def test_stable_only_moves_forward(self):
        latest = {"channel": "stable", "version": "0.4.0", "commit": SHA_B}
        self.assertTrue(rel.update_available("0.3.0", SHA_A, latest))
        self.assertFalse(rel.update_available("0.4.0", SHA_A, latest))  # same release, other build
        self.assertFalse(rel.update_available("0.5.0", SHA_A, latest))  # ahead (was on main): never back

    def test_branch_follows_commits(self):
        latest = {"channel": "main", "version": "0.4.0", "commit": SHA_B}
        self.assertTrue(rel.update_available("0.4.0", SHA_A, latest))
        self.assertFalse(rel.update_available("0.4.0", SHA_B, latest))

    def test_same_commit_is_never_an_update(self):
        # A release whose VERSION file disagrees with its tag mustn't reinstall daily.
        latest = {"channel": "stable", "version": "0.4.1", "commit": SHA_A}
        self.assertFalse(rel.update_available("0.4.0", SHA_A, latest))

    def test_resolve_cli_says_whether_its_an_update(self):
        out = []
        r = {"channel": "stable", "ref": "v0.4.0", "commit": SHA_B, "version": "0.4.0", "error": None}
        with mock.patch.object(rel, "resolve", lambda channel=None: dict(r)), \
                mock.patch("builtins.print", lambda *a, **k: out.append(a[0])):
            rel.main(["x", "resolve", "0.4.0", SHA_A])
            rel.main(["x", "resolve", "0.3.0", SHA_A])
        self.assertEqual([line for line in out if line.startswith("AVAILABLE=")], ["AVAILABLE=0", "AVAILABLE=1"])

    def test_error_is_never_an_update(self):
        self.assertFalse(rel.update_available("0.3.0", SHA_A, {"channel": "stable", "error": "offline"}))


class Resolve(unittest.TestCase):
    def fake_get(self, routes):
        def get(url, accept=None, timeout=10):
            for prefix, answer in routes.items():
                if url.startswith(prefix):
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
            raise OSError(f"no route for {url}")
        return get

    def test_stable_from_the_api(self):
        routes = {
            f"https://api.github.com/repos/{rel.REPO}/releases/latest": (json.dumps({"tag_name": "v0.4.0"}), ""),
            f"https://api.github.com/repos/{rel.REPO}/commits/v0.4.0": (SHA_B, ""),
        }
        with mock.patch.object(rel, "_get", self.fake_get(routes)):
            r = rel.resolve("stable")
        self.assertEqual((r["version"], r["commit"], r["ref"], r["error"]), ("0.4.0", SHA_B, SHA_B, None))

    def test_stable_falls_back_to_the_redirect(self):
        routes = {
            f"https://api.github.com/repos/{rel.REPO}/releases/latest": OSError("rate limited"),
            f"https://github.com/{rel.REPO}/releases/latest": ("", f"https://github.com/{rel.REPO}/releases/tag/v0.4.1"),
            f"https://api.github.com/repos/{rel.REPO}/commits/": OSError("rate limited"),
        }
        with mock.patch.object(rel, "_get", self.fake_get(routes)), \
                mock.patch.object(rel, "_ls_remote", lambda ref: SHA_A if ref == "refs/tags/v0.4.1" else None):
            r = rel.resolve("stable")
        self.assertEqual((r["version"], r["commit"], r["ref"]), ("0.4.1", SHA_A, SHA_A))

    def test_no_release_is_an_error_not_main(self):
        routes = {
            f"https://api.github.com/repos/{rel.REPO}/releases/latest": OSError("404"),
            f"https://github.com/{rel.REPO}/releases/latest": ("", f"https://github.com/{rel.REPO}/releases"),
        }
        with mock.patch.object(rel, "_get", self.fake_get(routes)):
            r = rel.resolve("stable")
        self.assertIsNone(r["ref"])
        self.assertTrue(r["error"])

    def test_offline_says_so(self):
        with mock.patch.object(rel, "_get", self.fake_get({})), mock.patch.object(rel, "_ls_remote", lambda ref: None):
            self.assertEqual(rel.resolve("stable")["error"], rel.OFFLINE)
            self.assertEqual(rel.resolve("main")["error"], rel.OFFLINE)

    def test_branch(self):
        routes = {
            f"https://api.github.com/repos/{rel.REPO}/commits/main": (SHA_A, ""),
            f"https://raw.githubusercontent.com/{rel.REPO}/{SHA_A}/VERSION": ("0.4.0-dev\n", ""),
        }
        with mock.patch.object(rel, "_get", self.fake_get(routes)):
            r = rel.resolve("main")
        self.assertEqual((r["channel"], r["commit"], r["ref"], r["version"]), ("main", SHA_A, SHA_A, "0.4.0-dev"))

    def test_shell_output_is_safe(self):
        evil = {"channel": "stable", "ref": "v1.0.0", "commit": None, "version": "1.0.0", "error": "a'b\"$(x)`y`;z"}
        out = []
        with mock.patch.object(rel, "resolve", lambda channel=None: evil), \
                mock.patch("builtins.print", lambda *a, **k: out.append(a[0])):
            rel.main(["x", "resolve"])
        err = next(line for line in out if line.startswith("ERROR="))
        for ch in "\"$`;":
            self.assertNotIn(ch, err)


# ------------------------------------------------------------------ idle updates
class IdleUpdates(unittest.TestCase):
    def rig(self, sleep="off", mode="launcher", idle_h=3):
        r = Rig(mode=mode)
        r.conf["sleep_after"] = sleep
        r.conf["screensaver"] = "5"
        r.calls = []
        r.p.maybe_update = lambda why="asleep": r.calls.append(why)
        r.p.confirmed = True
        r.p.last_input = time.time() - idle_h * 3600
        return r

    def test_sleep_off_after_two_hours(self):
        r = self.rig()
        r.p._tick()
        self.assertIn("idle", r.calls)

    def test_not_before_two_hours(self):
        r = self.rig(idle_h=1.5)
        r.p._tick()
        self.assertEqual(r.calls, [])

    def test_never_during_a_game(self):
        r = self.rig(mode="stream")
        r.p._tick()
        self.assertEqual(r.calls, [])

    def test_never_in_classic_moonlight_or_off(self):
        for mode in ("moonlight", "off"):
            r = self.rig(mode=mode)
            r.p._tick()
            self.assertEqual(r.calls, [], mode)

    def test_sleep_on_waits_for_sleep(self):
        r = self.rig(sleep="20", idle_h=0.1)
        r.p._tick()
        self.assertEqual(r.calls, [])

    def test_a_press_restarts_the_clock(self):
        r = self.rig()
        r.p.last_input = time.time() - 9 * 60   # pressed 9 minutes ago
        r.p._tick()
        self.assertEqual(r.calls, [])

    def test_comes_back_to_the_screensaver(self):
        r = self.rig()
        r.p._tick()     # screensaver after 5 min idle
        self.assertEqual(r.p.state, "screensaver")
        r.p.prepare_restart()
        r2 = r.restart()
        r2.conf["sleep_after"] = "off"
        self.assertEqual(r2.p.state, "screensaver")
        self.assertTrue(r2.p.confirmed)                   # no safety-net sleep
        self.assertGreater(time.time() - r2.p.last_input, 2 * 3600)
        r2.p._tick()
        r2.settle()
        self.assertEqual((r2.cec.ons, r2.cec.offs), ([], []))   # no CEC either way

    def test_the_marker_survives_a_press_before_the_restart(self):
        r = self.rig()
        r.p._tick()
        r.p.prepare_restart()
        r.p.on_activity("press") if hasattr(r.p, "on_activity") else r.p._set_state("awake", "press")
        self.assertTrue(json.loads(Path(r.dir, "power.json").read_text()).get("resume"))

    def test_dormant_says_so(self):
        r = self.rig(sleep="20")
        r.p.dormant = True
        r.p.state = "screensaver"
        r.p._tick()
        self.assertIn("dormant", r.calls)

    def test_an_old_marker_is_ignored(self):
        r = self.rig()
        r.p.prepare_restart()
        data = json.loads(Path(r.dir, "power.json").read_text())
        data["t"] -= 3600
        Path(r.dir, "power.json").write_text(json.dumps(data))
        self.assertEqual(r.restart().p.state, "awake")

    def test_asleep_still_updates_as_before(self):
        r = self.rig(sleep="20")
        r.p.sleep("menu")
        r.settle()
        r.p._tick()
        self.assertIn("asleep", r.calls)


# ------------------------------------------------------------------ Moonlight updates
class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class FakeApt:
    """lantern-priv moonlight ... as a little state machine."""

    def __init__(self, installed="6.2.0-1", candidate="6.2.0-1"):
        self.installed, self.candidate, self.held, self.saved = installed, candidate, False, ""
        self.calls = []
        self.fail = None

    def __call__(self, args):
        self.calls.append(args)
        if self.fail and args[0] == self.fail:
            return {"ERROR": f"{self.fail} failed"}
        if args[0] == "install":
            self.saved, self.installed = self.installed, args[1]
        elif args[0] == "rollback":
            self.installed, self.held = self.saved, True
        elif args[0] == "unhold":
            self.held = False
        return {"INSTALLED": self.installed, "CANDIDATE": self.candidate,
                "HELD": "1" if self.held else "0", "SAVED": self.saved}


class MlRig:
    def __init__(self, verify=(True, ""), auto=True):
        self.dir = tempfile.mkdtemp()
        self.clock = Clock()
        self.apt = FakeApt()
        self.conf = {"moonlight_auto_update": auto}
        self.logs = []
        self.verify_result = verify
        self.changes = 0
        self.u = mlu.MoonlightUpdater(self.dir, self.apt, lambda v, before: self.verify_result,
                                      lambda: self.conf, log=self.logs.append, now=self.clock,
                                      prepare=lambda: {"--fps"}, changed=self.changed)

    def changed(self):
        self.changes += 1

    def new_version(self, v="6.3.0-1"):
        self.apt.candidate = v
        self.u.check(force=True)

    def days(self, n):
        self.clock.t += n * 86400

    def installed(self):
        self.new_version()
        self.days(7.1)
        return self.u.maybe_install(lambda: True)

    def game(self, rc=0, secs=600, video=True, pc=True, version=None):
        self.clock.t += 60
        self.u.note_launch(pc)
        t0 = self.clock.t
        self.clock.t += secs
        rec = {"t0": t0, "t1": self.clock.t, "rc": rc, "video": video,
               "moonlight": version or self.apt.installed}
        with open(Path(self.dir, "streams.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")
        return self.u.stream_ended()


class Classify(unittest.TestCase):
    def test_kinds(self):
        c = mlu.classify
        self.assertEqual(c({"t0": 0, "t1": 600, "rc": 0, "video": True}), "good")
        self.assertEqual(c({"t0": 0, "t1": 5, "rc": 0, "video": False}), "ignore")     # quit at once
        self.assertEqual(c({"t0": 0, "t1": 19, "rc": 0, "video": True}), "ignore")
        self.assertEqual(c({"t0": 0, "t1": 600, "rc": 143, "video": True}), "ignore")  # Lantern stopped it
        self.assertEqual(c({"t0": 0, "t1": 3, "rc": 1, "video": False}), "bad")        # error exit
        self.assertEqual(c({"t0": 0, "t1": 900, "rc": 139, "video": True}), "bad")     # crashed mid-game
        self.assertEqual(c({"t0": 0, "t1": 60, "rc": 0, "video": False}), "bad")       # never a picture


class Waiting(unittest.TestCase):
    def test_waits_seven_days(self):
        r = MlRig()
        r.new_version()
        self.assertFalse(r.u.due())
        r.days(6.9)
        self.assertFalse(r.u.due())
        r.days(0.2)
        self.assertTrue(r.u.due())

    def test_a_newer_version_restarts_the_wait(self):
        r = MlRig()
        r.new_version("6.3.0-1")
        r.days(5)
        r.new_version("6.3.1-1")
        r.days(3)
        self.assertFalse(r.u.due())
        r.days(4.1)
        self.assertTrue(r.u.due())

    def test_weekly_check_only(self):
        r = MlRig()
        r.u.check()
        r.days(3)
        r.u.check()
        self.assertEqual(len(r.apt.calls), 1)
        r.days(4.1)
        r.u.check()
        self.assertEqual(len(r.apt.calls), 2)

    def test_off_means_off(self):
        r = MlRig(auto=False)
        r.new_version()
        r.days(30)
        self.assertFalse(r.u.due())

    def test_needs_the_pc(self):
        r = MlRig()
        r.new_version()
        r.days(8)
        self.assertFalse(r.u.maybe_install(lambda: False))
        self.assertNotIn(["install", "6.3.0-1"], r.apt.calls)

    def test_one_attempt_per_day(self):
        r = MlRig()
        r.apt.fail = "install"
        r.new_version()
        r.days(8)
        r.u.maybe_install(lambda: True)
        self.assertFalse(r.u.due())
        r.days(1.01)
        self.assertTrue(r.u.due())


class Installing(unittest.TestCase):
    def test_installs_and_watches(self):
        r = MlRig()
        self.assertTrue(r.installed())
        self.assertEqual(r.apt.installed, "6.3.0-1")
        self.assertEqual(r.u.status()["watching"], "6.3.0-1")

    def test_failed_checks_roll_back_at_once(self):
        r = MlRig(verify=(False, "stream no longer accepts --fps"))
        self.assertFalse(r.installed())
        self.assertEqual((r.apt.installed, r.apt.held), ("6.2.0-1", True))
        st = r.u.status()
        self.assertTrue(st["held"])
        self.assertIn("--fps", st["note"])
        self.assertIsNone(st["candidate"])     # the bad version isn't offered again

    def test_put_back_version_waits_for_the_person(self):
        r = MlRig(verify=(False, "x"))
        r.installed()
        r.days(30)
        r.u.check(force=True)
        self.assertFalse(r.u.due())          # held, and never tried again by itself
        r.u.allow_again()
        self.assertFalse(r.apt.held)
        r.u.check(force=True)
        r.days(7.1)
        self.assertTrue(r.u.due())           # "let Moonlight update again" includes it

    def test_a_newer_fixed_version_goes_in_without_asking_once_allowed(self):
        r = MlRig(verify=(False, "x"))
        r.installed()
        r.u.allow_again()
        r.verify_result = (True, "")
        r.new_version("6.3.1-1")
        r.days(7.1)
        self.assertTrue(r.u.maybe_install(lambda: True))

    def test_inconclusive_check_keeps_it_and_watches(self):
        r = MlRig(verify=(None, "the PC didn't answer"))
        self.assertTrue(r.installed())
        self.assertEqual((r.apt.installed, r.apt.held), ("6.3.0-1", False))
        self.assertEqual(r.u.status()["watching"], "6.3.0-1")

    def test_flags_reread_after_every_change(self):
        r = MlRig(verify=(False, "x"))
        r.installed()
        self.assertEqual(r.changes, 2)        # the install, then the rollback

    def test_apt_error_but_installed_is_still_checked(self):
        r = MlRig()
        real = r.apt
        def flaky(args):
            out = real(args)
            if args[0] == "install":
                out["ERROR"] = "dpkg: warning"
            return out
        r.u.priv = flaky
        self.assertTrue(r.installed())
        self.assertEqual(r.u.status()["watching"], "6.3.0-1")

    def test_apt_failed_leaves_nothing_to_watch(self):
        r = MlRig()
        r.apt.fail = "install"
        self.assertFalse(r.installed())
        self.assertIsNone(r.u.status()["watching"])

    def test_one_apt_job_at_a_time(self):
        r = MlRig()
        r.new_version()
        r.days(8)
        self.assertTrue(r.u.try_begin())
        self.assertFalse(r.u.due())
        self.assertFalse(r.u.maybe_install(lambda: True))   # someone else holds it
        self.assertTrue(r.u.maybe_install(lambda: True, claimed=True))
        self.assertFalse(r.u.busy)


class Watching(unittest.TestCase):
    def rig(self):
        r = MlRig()
        r.installed()
        return r

    def test_two_crashes_in_a_row_roll_back(self):
        r = self.rig()
        self.assertIsNone(r.game(rc=1, secs=3))
        self.assertEqual(r.game(rc=139, secs=900), "rollback")
        self.assertEqual((r.apt.installed, r.apt.held), ("6.2.0-1", True))

    def test_quitting_quickly_never_counts(self):
        r = self.rig()
        for _ in range(5):
            self.assertIsNone(r.game(rc=0, secs=8, video=False))
        self.assertEqual(r.apt.installed, "6.3.0-1")

    def test_stopped_by_lantern_never_counts(self):
        r = self.rig()
        for _ in range(3):
            r.game(rc=143, secs=60, video=False)
        self.assertEqual(r.apt.installed, "6.3.0-1")

    def test_pc_off_never_counts(self):
        r = self.rig()
        r.game(rc=1, secs=5, pc=False)
        r.game(rc=1, secs=5, pc=False)
        self.assertEqual(r.apt.installed, "6.3.0-1")

    def test_unknown_launch_never_counts(self):
        r = self.rig()
        r.u.launches = []
        for _ in range(2):
            r.clock.t += 600
            with open(Path(r.dir, "streams.jsonl"), "a") as f:
                f.write(json.dumps({"t0": r.clock.t - 60, "t1": r.clock.t, "rc": 1, "video": False,
                                    "moonlight": "6.3.0-1"}) + "\n")
            r.u.stream_ended()
        self.assertEqual(r.apt.installed, "6.3.0-1")

    def test_a_good_game_resets_the_count(self):
        r = self.rig()
        r.game(rc=1, secs=5)
        r.game()
        r.game(rc=1, secs=5)
        self.assertEqual(r.apt.installed, "6.3.0-1")

    def test_three_good_games_end_the_watch(self):
        r = self.rig()
        for _ in range(3):
            r.game()
        self.assertIsNone(r.u.status()["watching"])
        r.game(rc=1, secs=5)
        r.game(rc=1, secs=5)
        self.assertEqual(r.apt.installed, "6.3.0-1")

    def test_games_before_the_update_dont_count(self):
        r = MlRig()
        r.game(rc=1, secs=5, version="6.2.0-1")
        r.game(rc=1, secs=5, version="6.2.0-1")
        r.installed()
        self.assertIsNone(r.game())
        self.assertEqual(r.apt.installed, "6.3.0-1")

    def test_no_picture_only_counts_once_pictures_were_ever_logged(self):
        r = self.rig()
        r.game(rc=0, secs=90, video=False)
        r.game(rc=0, secs=90, video=False)
        self.assertEqual(r.apt.installed, "6.3.0-1")   # no record has ever shown a picture
        r.game()
        r.game(rc=0, secs=90, video=False)
        self.assertEqual(r.game(rc=0, secs=90, video=False), "rollback")

    def test_survives_a_restart(self):
        r = self.rig()
        r.game(rc=1, secs=5)
        u2 = mlu.MoonlightUpdater(r.dir, r.apt, lambda v, b: (True, ""), lambda: r.conf, log=r.logs.append,
                                  now=r.clock)
        u2.launches = list(r.u.launches)
        r.u = u2
        self.assertEqual(r.game(rc=1, secs=5), "rollback")


if __name__ == "__main__":
    unittest.main()
