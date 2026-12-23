"""Real-time priority for game audio (lantern_rt), against a fake /proc.

Run: python3 -m unittest discover tests
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_rt as rt  # noqa: E402


class FakeProc:
    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = self.dir.name

    def add(self, pid, ppid, comm, threads=()):
        base = Path(self.root, str(pid))
        (base / "task").mkdir(parents=True)
        (base / "stat").write_text(f"{pid} ({comm}) S {ppid} {pid} {pid} 0 -1\n")
        for tid, name in [(pid, comm), *threads]:
            (base / "task" / str(tid)).mkdir()
            (base / "task" / str(tid) / "comm").write_text(name + "\n")

    def end_thread(self, pid, tid):
        t = Path(self.root, str(pid), "task", str(tid))
        (t / "comm").unlink()
        t.rmdir()


class AudioThreads(unittest.TestCase):
    def setUp(self):
        self.proc = FakeProc()
        self.addCleanup(self.proc.dir.cleanup)
        p = self.proc
        p.add(100, 1, "lantern-session")
        p.add(200, 100, "python3")                       # lantern-surround
        p.add(300, 200, "moonlight-qt", [(301, "SDLAudioP0"), (302, "PacerRender"),
                                         (303, "PulseMainloop"), (304, "SDLAudioC1")])
        p.add(400, 1, "other game) S 1", [(401, "SDLAudioP0")])  # not ours; odd name

    def test_finds_the_games_audio_threads_anywhere_below_the_session(self):
        self.assertEqual(sorted(rt.audio_threads(100, self.proc.root)),
                         [(301, "SDLAudioP0"), (303, "PulseMainloop")])

    def test_leaves_other_programs_alone(self):
        self.assertNotIn(401, [t for t, _ in rt.audio_threads(100, self.proc.root)])
        self.assertEqual(sorted(rt.descendants(100, self.proc.root)), [100, 200, 300])

    def test_only_playback_threads_count(self):
        self.assertTrue(rt.is_audio_thread("SDLAudioP12"))
        self.assertFalse(rt.is_audio_thread("SDLAudioC0"))      # microphone
        self.assertFalse(rt.is_audio_thread("SDLAudioHotplug"))
        self.assertFalse(rt.is_audio_thread("PulseHotplug"))

    def test_raises_each_thread_once_and_new_ones_as_they_appear(self):
        raised, rounds = [], iter(range(4))

        def alive():
            n = next(rounds, None)
            if n == 1:   # the game restarts its audio: a new thread
                self.proc.end_thread(300, 301)
                Path(self.proc.root, "300", "task", "305").mkdir()
                Path(self.proc.root, "300", "task", "305", "comm").write_text("SDLAudioP1\n")
            return n is not None

        rt.watch(100, self.proc.root, poll=0, raise_=lambda tid: raised.append(tid) or True, alive=alive)
        self.assertEqual(sorted(raised[:2]), [301, 303])  # in either order, once each
        self.assertEqual(raised[2:], [305])

    def test_a_refusal_is_logged_not_fatal(self):
        rounds = iter([True, False])
        rt.watch(100, self.proc.root, poll=0, raise_=lambda tid: False, alive=lambda: next(rounds))

    def test_prioritize_falls_back_to_nice_then_gives_up(self):
        calls = []
        real = os.sched_setscheduler, os.setpriority
        try:
            os.sched_setscheduler = lambda *a: (_ for _ in ()).throw(PermissionError())
            os.setpriority = lambda *a: calls.append(a)
            self.assertTrue(rt.prioritize(301))
            self.assertEqual(calls, [(os.PRIO_PROCESS, 301, -11)])
            os.setpriority = lambda *a: (_ for _ in ()).throw(PermissionError())
            self.assertFalse(rt.prioritize(301))
        finally:
            os.sched_setscheduler, os.setpriority = real

    def test_usage(self):
        self.assertEqual(rt.main([]), 2)
        self.assertEqual(rt.main(["abc"]), 2)


if __name__ == "__main__":
    unittest.main()
