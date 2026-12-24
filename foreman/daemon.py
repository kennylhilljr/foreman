"""foremand: one process, one lock, one loop."""

import fcntl
import re
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import config, marker, outbox, rollout
from .engine import Engine
from .git import clear_temps
from .github import GitHub
from .store import Store


def lock(home):
    Path(home).mkdir(parents=True, exist_ok=True, mode=0o700)
    f = open(Path(home) / "foremand.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another foremand is already running") from None
    return f


def backup(e):
    s = e.s
    if not e.due("backup", 3600):
        return
    folder = e.home / "backups"
    lt = time.localtime(e.clock())
    s.backup(folder / time.strftime("hourly-%H.db", lt))
    day = folder / time.strftime("daily-%Y%m%d.db", lt)
    if not day.exists():
        s.backup(day)
    for old in sorted(folder.glob("daily-*.db"))[:-30]:
        old.unlink()
    s.meta("last_backup", s.now())


def once(e):
    e.tick()
    if marker.owns(e):
        outbox.deliver(e)
        outbox.daily(e)
        rollout.run(e)
    backup(e)


def safe_once(e):
    """One turn of the loop. It must outlive any one bug, a full disk and a locked database."""
    try:
        once(e)
    except Exception as x:
        where = traceback.format_exc()[-1500:]
        try:
            e.s.event("loop_error", error=f"{type(x).__name__}: {x}"[:400], where=where)
        except sqlite3.Error:
            print(where, file=sys.stderr, flush=True)


def asleep_since(then):
    """Whether the Mac was off or asleep after then: it booted or woke later than that."""
    for name in ("kern.boottime", "kern.waketime"):
        try:
            out = subprocess.run(
                ["/usr/sbin/sysctl", "-n", name],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        m = re.search(r"sec = (\d+)", out)
        if m and int(m[1]) > then:
            return True
    return False


def boot_gap(store):
    """Time with no foremand running counts against the phase 1 gate."""
    last = int(store.meta("last_tick") or 0)
    seconds = store.now() - last
    if last and seconds > 300:
        store.event("gap", seconds=seconds, asleep=int(asleep_since(last)))


def main(home=None):
    cfg = config.load(home)
    held = lock(cfg["home"])
    clear_temps(cfg["home"])
    store = Store(Path(cfg["home"]) / "state" / "foreman.db")
    e = Engine(store, GitHub(cfg), cfg)
    store.event("boot", version=__import__("foreman").__version__)
    boot_gap(store)
    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.append(1))
    wall, up = time.time(), time.monotonic()
    while not stop:
        safe_once(e)
        for _ in range(25):
            if stop or any((e.home / "inbox").glob("*.json")):
                break
            time.sleep(0.2)
        w, u = time.time(), time.monotonic()
        if w - wall > 300:
            # macOS stops the monotonic clock during sleep, so a difference between the clocks means the Mac slept.
            store.event(
                "gap", seconds=round(w - wall), asleep=int((w - wall) - (u - up) > 60)
            )
        wall, up = w, u
    store.event("shutdown")
    held.close()
