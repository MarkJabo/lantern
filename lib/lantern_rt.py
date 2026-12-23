#!/usr/bin/env python3
"""Real-time priority for game audio.

usage: lantern_rt.py PID

Watches PID's process tree (the session runs it with its own PID while a game
plays) and gives the game's audio threads real-time priority as they appear:
SDL's audio thread (SDLAudioP0, ...; with PipeWire it is also the thread that
hands PipeWire each block) and libpulse's PulseMainloop (SDL's PulseAudio
driver talks to the sound server from there). At ordinary priority a busy Pi
sometimes made those threads miss their turn of a few milliseconds, and each
miss left a tiny gap in the sound: a faint crackle, plainest in quiet music and
speech. Priority changes nothing else, so it costs no latency.

Run it from inside the session: Linux only lets a process change the
scheduling of one with no more privileges than its own.
"""

import os
import sys
import time

RT_PRIORITY = 15  # low among real-time priorities, above every ordinary program
POLL_S = 2


def prioritize(pid):
    """Run an audio process or thread ahead of ordinary programs. Children don't inherit it."""
    try:
        os.sched_setscheduler(pid, os.SCHED_RR | os.SCHED_RESET_ON_FORK, os.sched_param(RT_PRIORITY))
        return True
    except (OSError, AttributeError):
        pass
    try:
        os.setpriority(os.PRIO_PROCESS, pid, -11)
        return True
    except OSError:
        return False


def is_audio_thread(name):
    return name.startswith("SDLAudioP") or name == "PulseMainloop"


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def descendants(root, proc="/proc"):
    """root and every process below it."""
    children = {}
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        stat = _read(f"{proc}/{entry}/stat")
        if not stat:
            continue
        # "pid (comm) state ppid ...": comm may hold spaces or parentheses.
        fields = stat.rsplit(")", 1)[-1].split()
        if len(fields) > 1:
            children.setdefault(int(fields[1]), []).append(int(entry))
    found, todo = [], [root]
    while todo:
        pid = todo.pop()
        found.append(pid)
        todo.extend(children.get(pid, []))
    return found


def audio_threads(root, proc="/proc"):
    """[(tid, name)] of the audio threads in root's process tree."""
    out = []
    for pid in descendants(root, proc):
        try:
            tids = os.listdir(f"{proc}/{pid}/task")
        except OSError:
            continue
        for tid in tids:
            name = (_read(f"{proc}/{pid}/task/{tid}/comm") or "").strip()
            if is_audio_thread(name):
                out.append((int(tid), name))
    return out


def say(msg):
    print(f"lantern-rt: {msg}", file=sys.stderr, flush=True)


def watch(root, proc="/proc", poll=POLL_S, raise_=prioritize, alive=None):
    alive = alive or (lambda: os.path.exists(f"{proc}/{root}"))
    done = set()
    while alive():
        now = audio_threads(root, proc)
        for tid, name in now:
            if tid not in done:
                if raise_(tid):
                    say(f"{name} runs at real-time priority {RT_PRIORITY}")
                else:
                    say(f"couldn't raise {name}'s priority: sound may crackle when the Pi is busy")
                done.add(tid)
        done &= {tid for tid, _ in now}  # forget threads that ended (their ids get reused)
        time.sleep(poll)


def main(argv):
    if len(argv) != 1 or not argv[0].isdigit():
        print(__doc__, file=sys.stderr)
        return 2
    try:
        watch(int(argv[0]))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
