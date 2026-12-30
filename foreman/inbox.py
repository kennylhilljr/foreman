"""Commands from the CLI, web page, popups and chat. Each is one JSON file; only foremand acts on it."""

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path

from . import asked, budgets, goals, marker, policy, rebuild
from .engine import ASKED, BUSY
from .github import GitHubError


def put(home, cmd, by, via, **args):
    box = Path(home) / "inbox"
    box.mkdir(parents=True, exist_ok=True)
    cid = f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"
    tmp = box / f".{cid}"
    tmp.write_text(
        json.dumps({"id": cid, "cmd": cmd, "by": by, "via": via, "args": args})
    )
    os.replace(tmp, box / f"{cid}.json")
    return cid


def reply(home, cid, wait=20):
    path = Path(home) / "replies" / f"{cid}.json"
    end = time.time() + wait
    while time.time() < end:
        if path.exists():
            out = json.loads(path.read_text())
            path.unlink()
            return out
        time.sleep(0.2)
    return {
        "ok": False,
        "late": True,
        "text": "Foreman has not answered yet. The command is saved, and it runs or goes on when Foreman does.",
    }


def drain(e):
    box = e.home / "inbox"
    for path in sorted(box.glob("*.json")) if box.exists() else ():
        if not path.is_file():
            continue
        try:
            run(e, json.loads(path.read_text()))
        except sqlite3.OperationalError:
            raise  # the database is the problem, so the file stays for the next tick
        except Exception as x:  # one bad file must not block every later command
            e.s.event("bad_command", file=path.name, error=str(x)[:200])
        path.unlink(missing_ok=True)


def run(e, m):
    """Run one command once. The mark that it ran commits with its effects."""
    s, cid = e.s, Path(str(m["id"])).name
    if s.meta(f"cmd:{cid}"):
        return
    if m["cmd"] == "own":
        e.poll_at.pop("marker", None)  # who holds it now, not a minute ago
    mine = marker.owns(
        e
    )  # before the transaction, so a refused command undoes none of it
    try:
        with s.tx():
            if not is_owner(e, m):
                raise ValueError("only the owner can do that")
            if m["cmd"] != "own" and not mine:
                why = s.meta("standby")
                if not why:
                    raise ValueError(
                        "this Mac just took over and gives the other one time to stop. Try again in three minutes"
                    )
                raise ValueError(
                    f"this Mac is only watching: {why}. To run Foreman here: foreman own"
                )
            text = HANDLERS[m["cmd"]](e, m, **m["args"])
            s.meta(f"cmd:{cid}", s.now())
        out = {"ok": True, "text": text or "Done."}
    except policy.NeedsConfirm as x:
        out = {"ok": False, "confirm": True, "text": str(x)}
    except GitHubError as x:
        e.gh_error("command", x)
        out = {
            "ok": False,
            "text": f"GitHub returned an error, so this was not recorded. Try again. {x}",
        }
    except sqlite3.OperationalError:
        raise  # the command stays and runs again
    except (
        Exception
    ) as x:  # anything else drops the file, so the sender has to hear of it
        out = {
            "ok": False,
            "text": f"{type(x).__name__}: {x}"
            if not isinstance(x, ValueError)
            else str(x),
        }
    s.event("command", cmd=m["cmd"], by=m["by"], via=m["via"], ok=out["ok"])
    rep = e.home / "replies"
    rep.mkdir(exist_ok=True)
    (rep / f"{cid}.json").write_text(json.dumps(out))


def is_owner(e, m):
    ids = e.cfg["owner_ids"]
    if m["via"] in ("cli", "popup", "local"):
        return True
    return m["by"] in ids.get(m["via"], [])


def find(s, table, name, row_id):
    row = s.one(f"SELECT * FROM {table} WHERE id=?", int(row_id))
    if not row:
        raise ValueError(f"there is no {name} {row_id}")
    return row


def do_answer(e, m, decision, label, next_time=None, confirmed=False, note=""):
    s = e.s
    d = find(s, "decision", "question", decision)
    text = ""
    if next_time in ("repo", "all"):
        # Check the rule before answering, so a needed confirmation loses nothing.
        text = teach_from(e, d, next_time, m["by"], note or label, confirmed)
    if not e.answer(d["id"], label, "owner", note):
        return "That question was already answered. " + text
    s.update("decision", d["id"], delivered_at=d["delivered_at"] or s.now())
    return f"Answered: {label}. {text}".strip()


def teach_from(e, d, scope, by, guidance, confirmed=False, action="decide"):
    s = e.s
    paths = json.loads(d["facts_json"]).get("paths") or []
    shown = d["category"] in policy.categories(paths)
    if action == "decide" and not shown and d["category"] in policy.ASK:
        if not confirmed:
            only = f" that only touch {', '.join(paths)}" if paths else ""
            raise policy.NeedsConfirm(
                f"Only the worker says this is about {policy.CATEGORIES[d['category']]}. Please confirm: "
                f"let me decide such questions myself{only}?"
            )
    rule, text = policy.teach(
        s,
        d["category"],
        action,
        by,
        d["question"][:300],
        repo_id=d["repo_id"] if scope == "repo" else None,
        match=policy.narrow(d["category"], paths),
        guidance=f"For a question like this the owner chose: {guidance}"
        if guidance
        else "",
        confirmed=confirmed,
    )
    if action == "decide":
        for o in s.all(
            "SELECT * FROM decision WHERE answer IS NULL AND id!=? AND job_id IS NOT NULL",
            d["id"],
        ):
            job = s.job(o["job_id"])
            facts = json.loads(o["facts_json"])
            if facts.get("strict") and not policy.all_decide(
                s, facts.get("categories", []), facts, o["repo_id"]
            ):
                continue
            # Questions that routing kept for the owner stay with the owner.
            cats = policy.deciding(s, o["category"], facts, o["repo_id"])
            if (
                facts.get("owner_only")
                or policy.route(s, cats, facts, o["repo_id"])[0] != "decide"
            ):
                continue
            if job["state"] == "needs_decision" and policy.matches(
                rule, o["category"], facts, o["repo_id"]
            ):
                s.update("decision", o["id"], rule_id=rule["id"])
                s.move(
                    job["id"],
                    job["ctx"].get("resume_state", "building"),
                    "a new rule covers this question",
                )
                s.set_ctx(job["id"], pending="decider")
                text += f" It also covers question {o['id']}, which I am deciding now."
    return text + f" To undo: foreman rule remove {rule['id']}"


def do_teach(
    e,
    m,
    decision=None,
    category=None,
    action="decide",
    repo=None,
    guidance="",
    confirmed=False,
):
    s = e.s
    if decision:
        d = find(s, "decision", "question", decision)
        return teach_from(
            e, d, "repo" if repo else "all", m["by"], guidance, confirmed, action
        )
    rid = repo_id(s, repo) if repo else None
    rule, text = policy.teach(
        s,
        category,
        action,
        m["by"],
        guidance or f"{action} {category}",
        repo_id=rid,
        guidance=guidance,
        confirmed=confirmed,
    )
    return text + f" To undo: foreman rule remove {rule['id']}"


def do_rule(e, m, rule, state):
    if state not in ("active", "suspended", "removed"):
        raise ValueError("a rule can be active, suspended or removed")
    r = find(e.s, "policy_rule", "rule", rule)
    e.s.update("policy_rule", r["id"], state=state)
    e.s.event("rule_state", rule=r["id"], state=state, by=m["by"])
    return f"Rule {r['id']} is {state}: {policy.describe(e.s, r)}"


def do_goal(e, m, repo, text):
    gid = goals.create(e, repo, text, m["via"], m["by"])
    g = goals.goal_row(e.s, gid)
    if not g["enabled"]:
        when = (
            "Foreman does not own that repository yet, so planning waits until it does."
        )
    elif g["paused"]:
        when = "That repository is paused, so planning waits until it is resumed."
    else:
        when = "Planning starts now."
    return f"Goal {gid} saved. {when}"


def do_stop_goal(e, m, goal):
    goals.stop(e, find(e.s, "goal", "goal", goal)["id"])
    return f"Goal {goal} stopped."


def do_pause(e, m, repo=None):
    if repo:
        e.s.update("repo", repo_id(e.s, repo), paused=f"paused by {m['by']}")
        return f"{repo} is paused."
    e.s.meta("paused", f"by {m['by']}")
    return "Foreman will start nothing new. Running work finishes."


def do_resume(e, m, repo=None):
    if repo:
        e.s.update("repo", repo_id(e.s, repo), paused=None)
        return f"{repo} is running again."
    if e.s.meta("paused"):
        e.s.restart_clocks()
    e.s.meta("paused", "")
    # Counted now: what the last tick found is gone after a restart and may be a day old after a pause.
    if budgets.spike(e.s, e.cfg):
        e.s.meta("spike_ok", e.s.now() // budgets.DAY)
        e.spike = None
        return "Foreman is running again, and token use will not pause it for the rest of today."
    return "Foreman is running again."


def do_own(e, m):
    return marker.take(e)


def do_rebuild(e, m):
    return rebuild.run(e)


def do_enable(e, m, repo, on=True):
    from . import rollout

    rid = repo_id(e.s, repo)
    name = e.s.val("SELECT full_name FROM repo WHERE id=?", rid)
    if on and not e.s.val("SELECT enabled FROM repo WHERE id=?", rid):
        e.s.restart_clocks(rid)
    e.s.update("repo", rid, enabled=1 if on else 0)
    # A claim that was refused or given up is queued again by the next sync that finds the repository enabled.
    e.s.db.execute(
        "DELETE FROM outbox WHERE target='claim' AND json_extract(payload_json,'$.repo')=? "
        "AND json_extract(payload_json,'$.refused')>0",
        (name,),
    )
    # An owner's "disable" holds against the rollout until they enable it again.
    if on:
        e.s.db.execute("DELETE FROM meta WHERE k=?", (f"off:{name}",))
    else:
        e.s.meta(f"off:{name}", e.s.now())
        e.s.db.execute("DELETE FROM meta WHERE k=?", (f"owned_at:{name}",))
    rollout.write_owned(e)
    return f"{repo} is {'now run by Foreman' if on else 'back to watching only'}."


def do_retry(e, m, job, switch=False):
    s = e.s
    j = s.job(find(s, "job", "job", job)["id"])
    if j["state"] == "done":
        raise ValueError("that job is finished")
    if m["by"] != "foreman" and j["state"] == "parked":
        try:
            merged = e.merged_by_hand(j)
        except GitHubError:
            merged = False  # the job itself will find out
        if merged:
            return f"Job {j['id']} is finished: its pull request was already merged."
    # A worker or result that belongs to what is being replaced must not act after this.
    if (
        switch
        or j["state"] == "parked"
        or j["ctx"].get("pending") in ("doctor", "decider")
    ):
        goals.kill_attempts(e, "job_id", j["id"], f"retried by {m['by']}")
    # An open question the decider never got to would be sent in place of the next one.
    if j["state"] != "needs_decision":
        e.withdraw(j["id"])
    s.update("job", j["id"], fix_rounds=0)
    # A part whose plan is still being filed must not start before its dependencies are recorded.
    held = goals.filing(s, j)
    s.set_ctx(
        j["id"],
        held=1 if held else None,
        dropped=None,
        fresh_used=None,
        doctored=None,
        tries=None,
        pending=None,
        shadowed=None,
        merge_tries=None,
        conflicts=None,
        again_at=None,
        revisits=None,
    )
    said = f"Job {j['id']} will run again."
    if held:
        said = f"Job {j['id']} will run again once the rest of its plan is filed."
    keep = False
    if j["state"] == "waiting":
        why = j["wait_reason"] or ""
        if why in (ASKED, BUSY) or "already covers this" in why:
            return f"Job {j['id']} is still waiting: {why}."
        s.move(j["id"], j["ctx"].get("resume_state", "ready"), f"retried by {m['by']}")
    if j["state"] == "parked":
        if not switch and only_ci_left(e, j):
            # A leftover merge_parent would hand the next builder an old conflicted tree.
            s.set_ctx(
                j["id"],
                feedback=None,
                failure=None,
                merge_parent=None,
                ci_since=s.now(),
            )
            s.db.execute(
                "DELETE FROM meta WHERE k=? OR k=?",
                (
                    f"cut:{j['full_name']}@{j['ctx']['head']}",
                    f"nolog:{j['id']}:{j['ctx']['head']}",
                ),
            )
            s.move(j["id"], "verifying", f"retried by {m['by']}")
            return f"Job {j['id']} will look at CI again on the same commit, without a builder."
        if not switch and checks_were_the_problem(j):
            s.set_ctx(j["id"], feedback=None, failure=None, ci_since=s.now())
            s.move(j["id"], "verifying", f"retried by {m['by']}")
            return f"Job {j['id']} will run its checks again on the same commit, without a builder."
        if not switch and never_tested(j):
            s.set_ctx(j["id"], ci_since=s.now())
            s.move(j["id"], "verifying", f"retried by {m['by']}")
            return f"Job {j['id']} will run its checks on the same commit, without a builder."
        keep = unpushed_work(e, j)
        s.move(
            j["id"], "fixing" if j["pr_number"] else "ready", f"retried by {m['by']}"
        )
    if switch:
        e.restart(s.job(j["id"]), j["ctx"].get("feedback") or "Try again.", switch=True)
    if keep:
        s.set_ctx(j["id"], keep_files=True)
        said += " The builder starts with the uncommitted work in its folder."
    return said


def only_ci_left(e, j):
    """Whether a parked job's commit passed Foreman's own tests and only CI is unsettled, so no builder is needed."""
    ctx = j["ctx"]
    head = ctx.get("head")
    if not j["pr_number"] or not head or ctx.get("verified") != head:
        return False
    if ctx.get("open_review"):
        return False
    if e.gh.pr(j["full_name"], j["pr_number"])["state"] != "open":
        return False
    return (
        ctx.get("failure") == "ci_missing"
        or (ctx.get("feedback") or "").startswith("CI failed:")
        or e.gh.ci(j["full_name"], head)[0] in ("none", "pending", "cancelled")
    )


def checks_were_the_problem(j):
    """Whether a command failed and the builder then found nothing in the change to fix. Running it again is the only
    way to learn whether the fault outside the change is gone."""
    ctx = j["ctx"]
    # A builder that says the work is done leaves only the tests to ask. One that is blocked may need something else.
    # The feedback need not start with the failed command: revisit puts why the job stopped in front of it.
    return bool(
        j["pr_number"]
        and ctx.get("head")
        and ctx.get("verified") != ctx["head"]
        and (
            ctx.get("failure") == "no_change"
            or ctx.get("failure") == "blocked"
            and "A command failed with exit code" in (ctx.get("feedback") or "")
        )
    )


def never_tested(j):
    """Whether a pull request's commit was never tested and nobody asked for a change, as after a rebuild."""
    ctx = j["ctx"]
    return bool(
        j["pr_number"]
        and ctx.get("head")
        and not ctx.get("verified")
        and not ctx.get("failure")
        and not ctx.get("feedback")
    )


def unpushed_work(e, j):
    """Whether the folder holds a builder's work that was never committed. A retry must not rebuild over it."""
    ctx = j["ctx"]
    return bool(
        not j["pr_number"]
        and not ctx.get("head")
        and ctx.get("provider")
        and ctx.get("checkout") == j["base_sha"]
        and e.work_dir(j["id"]).exists()
    )


def do_park(e, m, job):
    goals.kill_job(e, find(e.s, "job", "job", job)["id"], f"stopped by {m['by']}")
    return f"Job {job} is parked."


def do_priority(e, m, job, priority):
    e.s.update("job", find(e.s, "job", "job", job)["id"], priority=int(priority))
    return "Priority changed."


def known(s, provider):
    if not s.val("SELECT 1 FROM provider WHERE name=?", provider):
        raise ValueError(f"unknown provider {provider}")


def do_canary(e, m, provider):
    known(e.s, provider)
    e.s.db.execute("UPDATE provider SET breaker='half_open' WHERE name=?", (provider,))
    return f"Testing {provider} now."


def do_cap(e, m, provider, tokens):
    known(e.s, provider)
    e.s.db.execute(
        "UPDATE provider SET daily_token_cap=? WHERE name=?", (int(tokens), provider)
    )
    return f"{provider} may use {int(tokens):,} tokens a day."


def do_ask(e, m, **args):
    return asked.put(e, **args)


def do_seen(e, m, decision):
    d = find(e.s, "decision", "question", decision)
    e.s.update("decision", d["id"], delivered_at=e.s.now())


def do_rollout(e, m, advance=False):
    from . import rollout

    if advance:
        return rollout.advance(e, f"by {m['by']}")
    return rollout.text(e)


def repo_id(s, name):
    return goals.find_repo(s, name)["id"]


HANDLERS = {
    "answer": do_answer,
    "ask": do_ask,
    "teach": do_teach,
    "rule": do_rule,
    "goal": do_goal,
    "stop_goal": do_stop_goal,
    "pause": do_pause,
    "resume": do_resume,
    "enable": do_enable,
    "retry": do_retry,
    "park": do_park,
    "priority": do_priority,
    "canary": do_canary,
    "cap": do_cap,
    "seen": do_seen,
    "rollout": do_rollout,
    "own": do_own,
    "rebuild": do_rebuild,
}
