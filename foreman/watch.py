"""foreman-watch: an independent check, run every minute by launchd. It trusts results only."""

import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from . import config
from .store import connect

LABEL = "com.kennylhilljr.foremand"
GRACE = 240
MISSING = "the database is missing"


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


def beat_at(home):
    try:
        return int((Path(home) / "state" / "beat").read_text())
    except (OSError, ValueError):
        return 0


def problems(home, now=None, limits=config.DEFAULTS["state_limit"]):
    now = now or time.time()
    path = Path(home) / "state" / "foreman.db"
    if not path.exists():
        return [MISSING]
    db, out = None, []
    try:
        db = connect(path, readonly=True)

        def val(sql, *a):
            r = db.execute(sql, a).fetchone()
            return r[0] if r else None

        # Progress made inside a long transaction shows up only in the beat file.
        tick = max(
            int(val("SELECT v FROM meta WHERE k='last_tick'") or 0), beat_at(home)
        )
        # A daemon that just started has not finished a loop yet. The first boot since the last
        # loop counts, so one that keeps restarting is still reported.
        boot = val("SELECT min(at) FROM event WHERE kind='boot' AND at>?", tick)
        if boot and now - boot < GRACE:
            return []
        if now - tick > 240:
            out.append(f"the main loop last ran {int(now - tick)} s ago")
        if val("SELECT v FROM meta WHERE k='standby'"):
            if val("SELECT v FROM meta WHERE k='marker_other'"):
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
        first = val("SELECT min(at) FROM event WHERE kind='boot'")
        if not sync and first and now - first > 3600:
            out.append("GitHub has never been read")
        old = val(
            "SELECT min(next_try_at) FROM outbox WHERE confirmed_at IS NULL AND target IN ('question','notify') AND tries>=5"
        )
        if old:
            out.append("messages to you are not getting through")
        n = val(
            "SELECT count(*) FROM outbox WHERE confirmed_at IS NULL AND (next_try_at<? "
            "OR tries>=8 AND NOT coalesce(json_extract(payload_json,'$.refused'),0)) "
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
        if late and not val("SELECT 1 FROM meta WHERE k='paused' AND v!=''"):
            out.append(f"{late} jobs are past their time limit and nobody was told")
        return out
    # A damaged database must end in an alert, not a traceback.
    except sqlite3.Error as x:
        if isinstance(x, sqlite3.OperationalError):
            if "no such table" in str(x):
                return [MISSING]
            if "locked" in str(x) and now - beat_at(home) <= 240:
                return []  # busy, and the loop is moving
        return [f"the database cannot be read: {type(x).__name__}: {x}"[:300]]
    except Exception as x:  # a bad setting or a bug, which a restart would not repair
        return out + [f"the watcher's check failed: {type(x).__name__}: {x}"[:300]]
    finally:
        if db:
            db.close()


def main(home=None):
    home = Path(home or config.HOME)
    state_file = home / "state" / "watch.json"
    try:
        state = json.loads(state_file.read_text())
        state["restarts"], state["alerted"]
    except (OSError, ValueError, KeyError, TypeError):
        state = {"restarts": [], "alerted": 0}
    broken = []
    try:
        cfg = config.load(home)
        # Kept so that an alert can still be sent when the file stops being readable.
        state["send_with"] = {
            "slack_channel": cfg["slack_channel"],
            "path": cfg["path"],
            "bin": {"openclaw": cfg["bin"]["openclaw"]},
        }
    except Exception as x:
        broken = [f"config.json cannot be read: {type(x).__name__}: {x}"[:300]]
        cfg = config.merge(config.DEFAULTS, state.get("send_with") or {})
        cfg["home"] = str(home)
    limits = cfg["state_limit"]
    found = problems(home, limits=limits)
    now = time.time()
    if found == [MISSING]:
        state.setdefault("missing_since", now)
        if now - state["missing_since"] < GRACE:
            found = []
    else:
        state.pop("missing_since", None)
    # Just after a wake every time looks old, and the daemon has not had a turn to put that right.
    if any("main loop" in p for p in found) and asleep_since(now - GRACE):
        found = []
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
            state["last_restart_worked"] = not any(
                "main loop" in p or "database" in p for p in left
            )
            found = left
    found = broken + found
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
    db = None
    try:
        db = connect(path, readonly=True)
        r = db.execute("SELECT v FROM meta WHERE k='standby'").fetchone()
        return bool(r and r[0])
    except sqlite3.DatabaseError:
        return True  # it cannot say that it works, so it does not
    finally:
        if db:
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
