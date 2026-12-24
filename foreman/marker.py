"""The owner marker: one small file in GitHub that says which Mac runs Foreman. Any other Mac only watches."""

import hashlib
import re
import socket
import subprocess
import sys

from . import budgets, outbox, workers
from .github import GitHubError

# Seconds between reads, how long an earlier answer counts while GitHub cannot be reached, and how long a Mac that
# takes the marker waits for the other one to notice.
CHECK, TRUST, HANDOVER = 60, 3600, 150


def machine(cfg):
    """A stable id for this Mac. It is a hash because the marker may sit in a public repository."""
    if cfg.get("machine_id"):
        return cfg["machine_id"]
    try:
        out = subprocess.run(
            ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    m = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
    if not m and sys.platform == "darwin" and cfg.get("marker_repo"):
        # Another id would make this Mac look like a second one. launchd starts Foreman again in a moment.
        raise SystemExit("the hardware id of this Mac could not be read")
    name = m[1] if m else socket.gethostname()
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def note(e, key, value):
    """Save what a check found, in memory too: the check can run inside a transaction that is undone later."""
    e.noted[key] = str(value)
    e.s.meta(key, value)


def noted(e, key):
    return e.noted[key] if key in e.noted else e.s.meta(key)


def owns(e):
    """Whether this Mac may act now. Read again every minute, so a Mac that lost the marker soon stops."""
    if not e.cfg["marker_repo"]:
        return True
    if not e.s.depth:
        for key, value in e.noted.items():
            if e.s.meta(key) != value:
                e.s.meta(key, value)
        leave(e)
    if e.due("marker", CHECK):
        e.owner = False  # until this check says otherwise
        e.owner = check(e)
    return e.owner and e.s.now() >= int(noted(e, "marker_from") or 0)


def check(e):
    """Take a marker nobody holds, and never one another Mac holds or held last. Read during a pause as well: that is when
    another Mac may take over, and the pause is often about a different limit."""
    s, repo, me = e.s, e.cfg["marker_repo"], e.machine
    e.unsure, broken = False, False
    try:
        holder, version = e.gh.marker(repo)
        if holder is None and noted(e, "marker") not in (None, me):
            # Another Mac held it, and may trust its last answer for a while. So the owner decides who works.
            broken = True
            raise ValueError("it is gone, and another Mac held it. To run Foreman here: foreman own")
        if holder is None:
            e.gh.set_marker(repo, me, version)
            holder = me
            note(e, "marker", me)  # it was free, so there is nobody to wait for
            s.event("marker_claimed")
        elif not holder:
            broken = True  # waiting does not repair it, so the owner hears now
            raise ValueError("it holds no valid entry. To write a new one: foreman own")
    except (
        GitHubError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
    ) as x:
        if not isinstance(x, GitHubError):
            x = GitHubError(f"{type(x).__name__}: {x}")
        e.gh_error("marker", x)
        at = int(noted(e, "marker_at") or 0)
        if not broken and noted(e, "marker") == me and s.now() - at < TRUST:
            e.unsure = True  # enough to keep workers alive, not to push, merge or start one
            return True
        if broken:
            note(e, "marker_other", "")  # nobody is known to be at work
        stand_by(e, f"the owner marker could not be checked: {x}")
        return False
    if holder != me:
        note(e, "marker", "")
        note(e, "marker_other", 1)
        stand_by(e, "another Mac holds the owner marker")
        return False
    if noted(e, "marker") != me:
        # This Mac did not hold it at the last check, so another one may still be at work. The wait starts here
        # and not in take(), because GitHub's answer there can be lost after the marker has moved.
        note(e, "marker_from", s.now() + HANDOVER)
    if noted(e, "marker") != me or noted(e, "standby"):
        s.restart_clocks()  # this Mac only watched until now
    note(e, "marker", me)
    note(e, "marker_at", s.now())
    note(e, "standby", "")
    note(e, "marker_other", "")
    e.leaving = ""
    return True


def stand_by(e, why):
    """This Mac may not act any more."""
    e.leaving = why
    leave(e)


def leave(e):
    """Stop this Mac's own workers and say once why nothing runs. Inside a transaction this waits for its end: an
    undone one would forget that Foreman itself stopped them, and their provider would be blamed."""
    s, why = e.s, e.leaving
    if not why or s.depth:
        return
    for a in s.all("SELECT * FROM attempt WHERE state IN ('starting','running')"):
        # A restored database lists the other Mac's workers. Their process numbers mean nothing here.
        rd = e.run_dir(a["id"])
        if rd.exists() and workers.alive(a["pid"], rd):
            workers.kill(a["pid"])
            budgets.estimate_killed(s, e.cfg, a)
        # Ended here, so it does not count later as a failure of its provider.
        s.finish_attempt(a["id"], a["fence"], "killed", "stopped", {"why": why})
    if not noted(e, "standby"):
        s.event("standby", why=why)
        outbox.notice(f"Foreman is only watching: {why}")
    note(e, "standby", why[:300])
    e.leaving = ""


def take(e):
    """The owner moves the write role to this Mac."""
    s, repo = e.s, e.cfg["marker_repo"]
    if not repo:
        return "The owner marker is turned off, so this Mac already runs Foreman."
    holder, version = e.gh.marker(repo)
    if holder == e.machine:
        return "This Mac already holds the owner marker."
    # The next check then starts the wait, even if this Mac is the last holder its own database knows of.
    note(e, "marker", "")
    e.gh.set_marker(repo, e.machine, version)
    s.event("marker_taken")
    e.poll_at.pop("marker", None)
    return (
        "This Mac now holds the owner marker. It starts work in about three minutes, which gives the other Mac "
        "time to notice and stop. If you stopped the other Mac and then copied its database here, nothing more is "
        "needed. Only if that Mac is gone, restore its latest backup now, or work that already has a pull request "
        "is built again. The steps are in the README under Move to a Mac Studio."
    )
