"""Everything Foreman sends out. A message counts as delivered only when the other side confirms it."""

import datetime
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from . import policy, workers
from .github import GitHubError


def slack(e, text):
    """Send through OpenClaw. True only when Slack returned a message id."""
    ch = e.cfg["slack_channel"]
    if not ch:
        return False
    try:
        r = subprocess.run(
            [
                e.cfg["bin"]["openclaw"],
                "message",
                "send",
                "--channel",
                "slack",
                "--target",
                f"channel:{ch}",
                "--message",
                text,
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=workers.clean_env(e.cfg),
        )
    except (OSError, subprocess.SubprocessError) as x:
        print(f"Slack: {type(x).__name__}", file=sys.stderr, flush=True)
        # One that hung after Slack answered has still delivered, and must not send again.
        return sent(getattr(x, "output", None))
    if r.returncode:
        return sent(r.stdout)
    return "messageId" in r.stdout


def sent(out):
    """Whether output from a run that then failed already holds Slack's message id."""
    if isinstance(out, bytes):
        out = out.decode(errors="replace")
    return bool(re.search(r'"messageId"\s*:\s*"[^"]+"', out or ""))


def popup(e, did):
    if sys.platform != "darwin" or not e.cfg.get("popups", True):
        return
    d = e.s.one("SELECT * FROM decision WHERE id=?", did)
    data = {
        "id": did,
        "question": d["question"],
        "options": [o["label"] for o in json.loads(d["options_json"])],
        "recommended": d["recommended"],
        "repo": bool(d["repo_id"]),
        "rule": policy.sentence(
            e.s, d["category"], d["repo_id"], "decide", d["facts_json"]
        ),
        "home": str(e.home),
    }
    subprocess.Popen(
        [
            sys.executable,
            "-I",
            str(Path(__file__).parent / "popup.py"),
            json.dumps(data),
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def notice(text):
    """A plain Mac notification, for when Slack is down."""
    if sys.platform == "darwin":
        safe = text[:200].replace("\\", "").replace('"', "'")
        try:
            r = subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    f'display notification "{safe}" with title "Foreman"',
                ],
                capture_output=True,
                timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return r.returncode == 0
    return False


def question_text(e, d):
    opts = json.loads(d["options_json"])
    f = json.loads(d["facts_json"])
    lines = [f"Question {d['id']}: {d['question']}"]
    if "asked_by" in f:
        where = f" about {f['repo']}" if f["repo"] else ""
        lines.append(f"Asked by {f['asked_by']}{where}.")
    lines += [
        f"{i}. {o['label']}{' (recommended)' if o['label'] == d['recommended'] else ''}"
        for i, o in enumerate(opts, 1)
    ]
    lines.append(
        f"Answer on the page: http://127.0.0.1:{e.cfg['web_port']}/#questions or tell me the number. "
        "Add 'and decide these yourself next time' to teach me."
    )
    return "\n".join(lines)


GITHUB = ("claim", "comment", "pickup", "delete_branch")
REFUSED_TOLD, REFUSED_TRIES = 5, 72  # hourly after the first few, so about three days


def forbidden(x):
    """Whether the App lacks a permission. The owner can repair that, and then the message still has to go out."""
    # A 403 that asks for a pause is a rate limit, and clears by itself.
    return isinstance(x, GitHubError) and (
        getattr(x, "permission", False) or (x.status == 403 and not x.retry_at)
    )


def hopeless(x, tries):
    """Whether sending again cannot help: the text holds a secret, or GitHub keeps refusing it."""
    if not isinstance(x, GitHubError) or forbidden(x):
        return False
    return bool(getattr(x, "secret", None)) or (
        x.status in (404, 410, 422) and not x.retry_at and tries >= 5
    )


def deliver(e, limit=6):
    s = e.s
    # While GitHub asks for a pause, its messages must not use up the places in this batch.
    paused = "" if e.gh_ok() else f"AND target NOT IN {GITHUB}"
    for m in s.all(
        f"SELECT * FROM outbox WHERE confirmed_at IS NULL AND next_try_at<=? {paused} ORDER BY id LIMIT ?",
        s.now(),
        limit,
    ):
        if m["target"] in GITHUB and not e.gh_ok():
            continue  # the pause began during this batch
        if not e.owns():
            return  # another Mac took over during this batch
        e.beat()  # a hung Slack send takes a minute
        p = {}
        try:
            p = json.loads(m["payload_json"])
            ok = send(e, m, p)
        except sqlite3.Error:
            raise
        except Exception as x:  # one bad message must not hold back the rest
            if isinstance(x, GitHubError) and x.retry_at:
                e.gh_error("outbox", x)
            s.event("outbox_error", target=m["target"], error=str(x)[:200])
            ok = hopeless(x, m["tries"])
            # Refusals in a row, apart from other failures. The watcher leaves a write out once the owner was told.
            refused = p.get("refused", 0) + 1 if forbidden(x) else 0
            if refused != p.get("refused", 0):
                p["refused"] = refused
                s.update("outbox", m["id"], payload_json=json.dumps(p))
            if refused:
                on = s.val("SELECT enabled FROM repo WHERE full_name=?", p["repo"])
                # A repository that was turned off has no repair to wait for.
                ok = on == 0 or refused > REFUSED_TRIES
                if ok:
                    s.send(
                        f"gave-up-{p['repo']}-{s.now() // 86400}",
                        "notify",
                        text=f"I gave up on a write to {p['repo']} ({m['target'].replace('_', ' ')}), "
                        "because GitHub kept refusing it. Others waiting there end the same way. Once that "
                        "is repaired, enable the repository again and I claim its issues again.",
                    )
            if ok:
                s.event("outbox_dropped", target=m["target"], error=str(x)[:200])
                if m["target"] == "claim" and refused and on == 0:
                    # A sync queues it again once the repository is enabled, but only while no row has its key.
                    s.db.execute("DELETE FROM outbox WHERE id=?", (m["id"],))
            elif refused == REFUSED_TOLD:
                s.send(
                    f"refused-{p['repo']}-{s.now() // 86400}",
                    "notify",
                    text=f"GitHub keeps refusing to let me write to {p['repo']}. Check the App's permissions "
                    f"there, or disable the repository if it is gone. I try again every hour for three days. "
                    f"{str(x)[:200]}",
                )
        if ok:
            s.update("outbox", m["id"], confirmed_at=s.now())
        else:
            s.update(
                "outbox",
                m["id"],
                tries=m["tries"] + 1,
                next_try_at=s.now() + min(3600, 30 * 2 ** m["tries"]),
            )


def send(e, m, p):
    s, t = e.s, m["target"]
    if t == "comment":
        e.gh.comment(p["repo"], p["number"], p["body"], m["idem_key"])
        return True
    if t == "claim":
        e.gh.label(p["repo"], p["number"], add=["foreman", "bot:skip"])
        return True
    if t == "pickup":
        if p["number"]:
            e.gh.label(p["repo"], p["number"], add=["foreman", "bot:skip"])
            e.gh.comment(
                p["repo"], p["number"], "Foreman picked this up.", m["idem_key"]
            )
        return True
    if t == "delete_branch":
        e.gh.delete_branch(p["repo"], p["branch"])
        return True
    # With no Slack set up, a Mac notification is the delivery, not the fallback.
    mac = not e.cfg["slack_channel"]
    if t == "notify":
        return slack(e, p["text"]) or ((mac or m["tries"] >= 2) and notice(p["text"]))
    if t == "question":
        d = s.one("SELECT * FROM decision WHERE id=?", p["decision"])
        if d["answer"] is not None:
            return True
        if m["tries"] == 0:
            popup(e, d["id"])
        text = question_text(e, d)
        if slack(e, text) or (mac and notice(text)) or d["delivered_at"]:
            s.update("decision", d["id"], delivered_at=d["delivered_at"] or s.now())
            return True
        return False
    raise ValueError(f"unknown outbox target {t}")


def daily(e):
    """One summary for each 17:00 local time, sent late when Foreman was not running then."""
    s, lt = e.s, time.localtime(e.clock())
    early = lt.tm_hour < 17  # the last 17:00 was yesterday's
    day = str(datetime.date.fromtimestamp(e.clock()) - datetime.timedelta(days=early))
    last = s.meta("daily")
    if last == day:
        return
    s.meta("daily", day)
    since = int(s.meta("daily_at") or s.now() - 86400)
    if last is None and early:  # a new install: the first one goes out this evening
        s.meta("daily_at", since)
        return
    s.meta("daily_at", s.now())
    n = {
        k: s.val("SELECT count(*) FROM event WHERE kind=? AND at>=?", k, since)
        for k in ("merged", "dependency_merged", "question", "failure")
    }
    parked = s.all(
        "SELECT title, wait_reason, full_name FROM job JOIN repo ON repo.id=repo_id WHERE state='parked' AND state_since>=?",
        since,
    )
    own = s.all(
        "SELECT question, answer, rule_id FROM decision WHERE decided_by='decider' AND answered_at>=? LIMIT 8",
        since,
    )
    use = s.all(
        "SELECT provider, sum(input_tokens+output_tokens) t FROM attempt WHERE provider!='local' AND started_at>=? GROUP BY provider",
        since,
    )
    if not (sum(n.values()) or parked or own):
        return
    head = "Foreman today"
    if s.now() - since > 90000:
        head = f"Foreman since {datetime.date.fromtimestamp(since)}"
    text = [
        f"{head}: {n['merged']} merged, {n['dependency_merged']} dependency updates merged, {n['question']} questions raised."
    ]
    text += [
        f"Parked: {p['full_name'].split('/')[1]}: {p['title'][:80]} ({(p['wait_reason'] or '')[:100]})"
        for p in parked[:8]
    ]
    if len(parked) > 8:
        text.append(f"{len(parked) - 8} more are parked. The page lists them.")
    text += [
        f"I decided: {d['question'][:120]} -> {d['answer']}"
        + (f" (rule {d['rule_id']})" if d["rule_id"] else "")
        for d in own
    ]
    text += [f"{u['provider']} used {u['t'] / 1e6:.1f}M tokens" for u in use]
    s.send(f"daily-{day}", "notify", text="\n".join(text))
