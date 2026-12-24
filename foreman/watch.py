"""foreman-watch: an independent check, run every minute by launchd. It trusts results only."""

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

from . import config
from .store import connect

LABEL = "com.kennylhilljr.foremand"
GRACE = 240
MISSING = "the database is missing"


def problems(home, now=None, limits=config.DEFAULTS["state_limit"]):
    now = now or time.time()
    path = Path(home) / "state" / "foreman.db"
    if not path.exists():
        return [MISSING]
    db = connect(path, readonly=True)
    try:

        def val(sql, *a):
            r = db.execute(sql, a).fetchone()
            return r[0] if r else None

        tick = int(val("SELECT v FROM meta WHERE k='last_tick'") or 0)
        # Progress made inside a long transaction shows up only here.
        try:
            tick = max(tick, int((Path(home) / "state" / "beat").read_text()))
        except (OSError, ValueError):
            pass
        # A daemon that just started has not finished a loop yet. The first boot since the last
        # loop counts, so one that keeps restarting is still reported.
        boot = val("SELECT min(at) FROM event WHERE kind='boot' AND at>?", tick)
        if boot and now - boot < GRACE:
            return []
        out = []
        if now - tick > 240:
            out.append(f"the main loop last ran {int(now - tick)} s ago")
        if val("SELECT v FROM meta WHERE k='standby'"):
            if val("SELECT v FROM meta WHERE k='marker'") == "":
                return out  # another Mac does the work, so nothing here can be late
            out.append("the owner marker could not be checked, so no work runs")
        n = val(
            "SELECT count(*) FROM attempt WHERE state IN ('starting','running') AND lease_until<?",
            now - 300,
        )
        if n:
            out.append(f"{n} attempts are past their lease")
        sync = int(val("SELECT v FROM meta WHERE k='last_sync'") or 0)
        if sync and now - sync > 3600:
            out.append(f"GitHub was last read {int((now - sync) / 60)} min ago")
        old = val(
            "SELECT min(next_try_at) FROM outbox WHERE confirmed_at IS NULL AND target IN ('question','notify') AND tries>=5"
        )
        if old:
            out.append("messages to you are not getting through")
        n = val(
            "SELECT count(*) FROM outbox WHERE confirmed_at IS NULL AND (tries>=8 OR next_try_at<?) "
            "AND target NOT IN ('question','notify')",
            now - 7200,
        )
        if n:
            out.append(f"{n} writes to GitHub are not getting through")
        # The engine reports a late job itself. One it never reported means that check has stopped.
        late = 0
        for jid, st, since in db.execute(
            "SELECT job.id, state, state_since FROM job JOIN repo ON repo.id=repo_id "
            "WHERE enabled=1 AND paused IS NULL"
        ).fetchall():
            if st in limits and now - since > limits[st] + 900:
                stamp = f"late:{jid}:{st}:{since}"
                late += val("SELECT 1 FROM meta WHERE k=?", stamp) is None
        if late and not val("SELECT 1 FROM meta WHERE k='paused'"):
            out.append(f"{late} jobs are past their time limit and nobody was told")
        return out
    except sqlite3.OperationalError as x:
        if "no such table" not in str(x):
            raise
        return [MISSING]
    finally:
        db.close()


def main(home=None):
    cfg = config.load(home)
    home = Path(cfg["home"])
    state_file = home / "state" / "watch.json"
    state = (
        json.loads(state_file.read_text())
        if state_file.exists()
        else {"restarts": [], "alerted": 0}
    )
    limits = cfg["state_limit"]
    found = problems(home, limits=limits)
    now = time.time()
    if found == [MISSING]:
        state.setdefault("missing_since", now)
        if now - state["missing_since"] < GRACE:
            found = []
    else:
        state.pop("missing_since", None)
    if any("main loop" in p or "database" in p for p in found):
        state["restarts"] = [t for t in state["restarts"] if now - t < 1800]
        if len(state["restarts"]) < 3:
            state["restarts"].append(now)
            subprocess.run(
                ["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"],
                capture_output=True,
                timeout=30,
            )
            time.sleep(25)
            left = problems(home, limits=limits)
            state["last_restart_worked"] = not any("main loop" in p for p in left)
            found = left
    if found and now - state["alerted"] > 3600:
        text = "Foreman needs attention: " + "; ".join(found)
        from . import outbox

        class Box:
            pass

        box = Box()
        box.cfg = cfg
        if outbox.slack(box, text) or outbox.notice(text):
            state["alerted"] = now
    if not found:
        state["alerted"] = 0
    state.update(at=now, problems=found)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(state_file)
    # A Mac that only watches must not hide that the one at work has died.
    heartbeat(cfg, ok=not found and not standing_by(home))
    return found


def standing_by(home):
    path = Path(home) / "state" / "foreman.db"
    if not path.exists():
        return False
    db = connect(path, readonly=True)
    try:
        r = db.execute("SELECT v FROM meta WHERE k='standby'").fetchone()
        return bool(r and r[0])
    except sqlite3.OperationalError:
        return True  # it cannot say that it works, so it does not
    finally:
        db.close()


def heartbeat(cfg, ok):
    """One number a minute to CloudWatch, once AWS is set up. A missing number raises the alarm there."""
    hb = cfg.get("heartbeat") or {}
    if ok and hb.get("aws_profile"):
        subprocess.run(
            [
                hb.get("aws", "/opt/homebrew/bin/aws"),
                "cloudwatch",
                "put-metric-data",
                "--namespace",
                "Foreman",
                "--metric-name",
                "Alive",
                "--value",
                "1",
                "--profile",
                hb["aws_profile"],
                "--region",
                hb.get("region", "us-east-1"),
            ],
            capture_output=True,
            timeout=30,
        )
