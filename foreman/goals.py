"""Goals: from a short prompt or a full spec to issues, and a final check of the finished product."""

import json
import sqlite3
import subprocess

from . import budgets, policy, prompts
from .git import GitError, Repo
from .github import GitHubError

JOBS_PARKED = " of its jobs are parked"


def find_repo(s, name):
    """The one repository with this full or short name. Compared whole: _ and % are letters like any other."""
    want = name.lower()
    rows = s.all("SELECT * FROM repo ORDER BY id")
    found = [r for r in rows if r["full_name"].lower() == want] or [
        r for r in rows if r["full_name"].lower().split("/", 1)[-1] == want
    ]
    if not found:
        raise ValueError(f"I do not know a repository called {name[:100]}")
    if len(found) > 1:
        both = ", ".join(r["full_name"] for r in found)
        raise ValueError(f"more than one repository is called {name}: {both}")
    return found[0]


def create(e, repo_name, text, source, by):
    s = e.s
    repo = find_repo(s, repo_name)
    gid = s.insert(
        "goal",
        repo_id=repo["id"],
        source=source,
        prompt=text,
        state="specifying",
        created_at=s.now(),
    )
    s.event("goal_new", goal=gid, repo=repo["full_name"], by=by)
    return gid


def from_issue(e, repo, issue):
    source = f"issue:{issue['number']}"
    if not e.s.val(
        "SELECT 1 FROM goal WHERE repo_id=? AND source=?", repo["id"], source
    ):
        create(
            e,
            repo["full_name"],
            f"{issue['title']}\n\n{issue['body']}",
            source,
            issue["author"],
        )


def goal_row(s, gid):
    g = s.one(
        "SELECT goal.*, repo.full_name, repo.default_branch, repo.enabled, repo.paused FROM goal JOIN repo ON repo.id=repo_id "
        "WHERE goal.id=?",
        gid,
    )
    g["ctx"] = json.loads(g["ctx_json"])
    return g


def set_ctx(s, gid, **kw):
    ctx = json.loads(s.val("SELECT ctx_json FROM goal WHERE id=?", gid))
    ctx.update(kw)
    s.update(
        "goal",
        gid,
        ctx_json=json.dumps({k: v for k, v in ctx.items() if v is not None}),
    )


def open_issues(e, repo_name):
    """What is already filed, so a plan does not file it twice."""
    path = e.home / "state" / "snapshot.json"
    repos = json.loads(path.read_text())["repos"] if path.exists() else []
    lines = [
        f"#{i['number']} {i['title']}"
        for r in repos
        if r["full_name"] == repo_name
        for i in r["issues"]
    ]
    return prompts.fence("open issues", "\n".join(lines) or "none")


def revive(s):
    """Go on with a goal that stopped only because jobs were parked, once none of them is."""
    for g in s.all(
        "SELECT id FROM goal WHERE state='parked' AND result LIKE ? AND NOT EXISTS "
        "(SELECT 1 FROM job WHERE goal_id=goal.id AND state='parked')",
        "%" + JOBS_PARKED,
    ):
        s.update("goal", g["id"], state="active", result=None)
        s.event("goal_resumed", goal=g["id"])


def start(e, busy):
    s = e.s
    revive(s)
    for row in s.all(
        "SELECT id FROM goal WHERE state IN ('specifying','testing','active') ORDER BY id"
    ):
        g = goal_row(s, row["id"])
        key = f"broken:goal:{g['id']}"
        try:
            start_one(e, g, busy)
            s.db.execute("DELETE FROM meta WHERE k=?", (key,))
        except GitHubError as x:
            if x.retry_at:
                raise  # GitHub asked everyone to pause
            e.gh_error("goals", x)
        except (GitError, OSError, subprocess.SubprocessError) as x:
            s.event("step_error", goal=g["id"], step="goals", error=str(x)[:400])
        except sqlite3.OperationalError:
            raise  # the database is the problem, not this goal
        except Exception as x:  # one broken goal must not stop the others
            why = f"{type(x).__name__}: {x}"[:400]
            s.event("step_error", goal=g["id"], step="goals", error=why)
            first = int(s.meta(key) or s.now())
            s.meta(key, first)
            if s.now() - first > 3600:  # as start_work does for a job
                park(e, g, why)


def start_one(e, g, busy):
    s = e.s
    if e.working(goal_id=g["id"]):
        return
    # A paused or disabled repository takes no planner, no new issues and no final check.
    held = not g["enabled"] or g["paused"]
    if g["ctx"].get("to_file"):
        if not held and e.gh_ok() and g["ctx"].get("wake", 0) <= s.now():
            file_or_give_up(e, g)
        return
    if g["state"] == "active":
        finish_check(e, g)
        return
    if (
        busy
        or held
        or e.live() >= e.cfg["max_workers"]
        or g["ctx"].get("wake", 0) > s.now()
    ):
        return
    role = "planner" if g["state"] == "specifying" else "tester"
    if role == "planner" and e.spike:
        return
    provider, _ = budgets.pick(s, e.cfg, role)
    if not provider:
        return
    repo = Repo(e.cfg, e.gh, g["full_name"], g["default_branch"])
    work = e.home / "work" / f"goal-{g['id']}"
    main = repo.fetch()
    if work.exists():
        e.kill_orphans({work.name}.__contains__)
    repo.checkout(work, main, "foreman/goal")
    request = prompts.fence("owner request", g["prompt"])
    if role == "planner":
        text = prompts.render(
            "planner",
            repo=g["full_name"],
            request=request,
            history=open_issues(e, g["full_name"]),
        )
    else:
        text = prompts.render(
            "tester",
            repo=g["full_name"],
            request=request,
            acceptance="\n".join(f"- {a}" for a in g["ctx"].get("acceptance", [])),
        )
    e.launch(role, provider, text, work, goal=g)


def result(e, a, r):
    s, g = e.s, goal_row(e.s, a["goal_id"])
    if g["state"] in ("done", "parked"):
        return
    if a["role"] == "tester":
        if r["verdict"] == "pass":
            s.update("goal", g["id"], state="done", result=r["summary"])
            s.event("goal_done", goal=g["id"])
            s.send(
                f"goal-done-{g['id']}",
                "notify",
                text=f"Goal finished in {g['full_name']}: {g['prompt'].splitlines()[0][:120]}. {r['summary'][:400]}",
            )
            return
        if g["rounds"] >= 3:
            park(e, g, "still has gaps after three rounds: " + r["summary"][:400])
            return
    elif not r["issues"]:
        park(e, g, "the planner found nothing to build: " + r["summary"][:300])
        return
    bad = check_plan(r["issues"])
    if not r["issues"]:
        bad = "the tester reported gaps but listed none"
    if bad:
        failure(e, a, "bad_output", bad)
        return
    if a["role"] == "tester":
        s.update("goal", g["id"], rounds=g["rounds"] + 1)
    else:
        set_ctx(
            s,
            g["id"],
            acceptance=r["acceptance"],
            design=r["design"],
            assumptions=r["assumptions"],
            contradictions=r.get("contradictions", []),
        )
        lines = "\n".join(f"- {i['title']}" for i in r["issues"][:15])
        extra = (
            "\nI assumed: " + "; ".join(r["assumptions"][:6])
            if r["assumptions"]
            else ""
        )
        if r.get("contradictions"):
            extra += "\nThe request contradicts itself: " + "; ".join(
                r["contradictions"][:6]
            )
        s.send(
            f"goal-plan-{g['id']}-{a['id']}",
            "notify",
            text=f"Plan for {g['full_name']}: {r['summary'][:400]}\n{lines}{extra}\n"
            f"Work starts now. To stop it: foreman stop-goal {g['id']}",
        )
    set_ctx(s, g["id"], to_file=r["issues"], filed=None, tries=None)
    s.update("goal", g["id"], state="active")


def check_plan(issues):
    """Why a plan can't be used, or None."""
    keys = [i["key"] for i in issues]
    if len(set(keys)) != len(keys):
        return "two issues share a key"
    seen = {}
    for i in issues:
        if not i["acceptance"] or not i["files"]:
            return f"{i['key']} has no acceptance command or no files"
        if any(d not in keys for d in i["depends_on"]):
            return f"{i['key']} depends on an unknown issue"
        seen[i["key"]] = set(i["depends_on"])
    while seen:
        free = [k for k, d in seen.items() if not d & set(seen)]
        if not free:
            return "the dependencies form a loop"
        for k in free:
            del seen[k]
    return None


def body_for(i, note):
    return (
        f"{i['body']}\n\nFiles: {', '.join(i['files'])}\n\nAcceptance:\n"
        + "\n".join(f"- `{a}`" for a in i["acceptance"])
        + f"\n\n{note}"
    )


def file_issues(e, g):
    """Create the planned issues one by one. Progress is saved after each, so a restart can't file one twice."""
    s = e.s
    filed = dict(g["ctx"].get("filed") or {})
    for i in g["ctx"]["to_file"]:
        if i["key"] in filed:
            continue
        mark = f"Foreman goal {g['id']}, round {g['rounds']}, part {i['key']}"
        filed[i["key"]] = file_one(e, g["full_name"], g["repo_id"], i, mark, g["id"])
        set_ctx(s, g["id"], filed=filed, refused=None, wake=None)  # counted per issue
    with s.tx():
        link(s, g["ctx"]["to_file"], filed)
        set_ctx(s, g["id"], to_file=None, filed=None, refused=None, wake=None)


def file_or_give_up(e, g):
    """File the plan. GitHub refusing an issue is tried five times with longer waits; an outage without limit."""
    s = e.s
    try:
        file_issues(e, g)
    except GitHubError as x:
        if x.retry_at or not 400 <= x.status < 500:
            raise
        ctx = goal_row(s, g["id"])["ctx"]
        n = ctx.get("refused", 0) + 1
        set_ctx(s, g["id"], refused=n, wake=s.now() + 60 * 2**n)
        if n >= 5:
            park(e, g, f"GitHub refused an issue {n} times: {str(x)[:300]}")
        raise


def file_one(e, repo_name, repo_id, i, mark, goal_id):
    """File one planned issue. If the reply to an earlier try was lost, take the issue it made."""
    s, body = e.s, body_for(i, mark)
    # Planned text is a model's: on GitHub it may mention nobody and close nothing. The job keeps it as written.
    title = policy.neutral(i["title"])
    # The mark is the last line, compared whole: one key can be the start of another.
    n = e.gh.find_issue(repo_name, title, mark)
    if not n:
        # The commands stay as written: a rebuild reads them back from the issue.
        shown = body_for({**i, "body": policy.neutral(i["body"])}, mark)
        n = e.gh.create_issue(repo_name, title, shown, ["foreman"])
    with s.tx():
        old = s.val("SELECT id FROM job WHERE repo_id=? AND issue_number=?", repo_id, n)
        if old:
            # A sync adopted the issue first. What its triage says must not replace the plan.
            kill_attempts(e, "job_id", old, "the planned issue replaces this work")
        jid = add_job(s, repo_id, n, i, body, goal_id)
        # Held until link() has recorded what it depends on.
        s.set_ctx(jid, held=1, pending=None)
        return jid


def add_job(s, repo_id, number, i, body, goal_id=None):
    old = s.val(
        "SELECT id FROM job WHERE repo_id=? AND issue_number=?", repo_id, number
    )
    fields = dict(
        goal_id=goal_id,
        title=i["title"],
        body=body,
        acceptance_json=json.dumps(i["acceptance"]),
        files_json=json.dumps(i["files"]),
        risk=i["risk"],
        priority=20 if goal_id else 40,
    )
    if old:
        # A plan may raise the risk already recorded, never lower it.
        risks = (s.val("SELECT risk FROM job WHERE id=?", old), i["risk"])
        fields["risk"] = max(risks, key=("low", "normal", "high").index)
        s.update("job", old, **fields)
        return old
    jid = s.insert(
        "job",
        repo_id=repo_id,
        issue_number=number,
        state="ready",
        state_since=s.now(),
        **fields,
    )
    s.event("job_new", jid, issue=number, goal=goal_id)
    return jid


def link(s, issues, filed):
    """Record the dependencies and let the filed jobs start. Call it in a transaction."""
    # A part labeled not for Foreman before it started has no job any more.
    there = {k: j for k, j in filed.items() if s.val("SELECT 1 FROM job WHERE id=?", j)}
    for jid in there.values():
        s.set_ctx(jid, held=None)
    for i in issues:
        for d in i["depends_on"]:
            if i["key"] in there and d in there:
                s.db.execute(
                    "INSERT OR IGNORE INTO job_dep VALUES(?,?)",
                    (there[i["key"]], there[d]),
                )


def drop_split(e, job_id, why):
    """A split that will not finish: the parts already filed are linked as far as they can be, then parked."""
    s = e.s
    ctx = s.job(job_id)["ctx"]
    parts = [s.job(j) for j in (ctx.get("split") or {}).values()]
    if not any(p and p["ctx"].get("held") for p in parts):
        return  # nothing was split, or every part was already let go
    park_parts(
        e, ctx.get("parts") or [], ctx["split"], f"the split did not finish: {why}"
    )


def park_parts(e, issues, filed, why):
    """Filing ends here: the parts already filed are linked as far as they can be, then parked."""
    s = e.s
    with s.tx():
        link(s, issues, filed)
        for jid in filed.values():
            job = s.job(jid)
            if job and job["state"] not in ("parked", "done"):
                kill_job(e, jid, why)
                s.set_ctx(jid, dropped=1)  # a later split takes it up again


def stop_filing(e, gid, why):
    """A goal that stops while its plan is being filed will file no more of it."""
    ctx = goal_row(e.s, gid)["ctx"]
    if ctx.get("to_file"):
        with e.s.tx():
            park_parts(e, ctx["to_file"], ctx.get("filed") or {}, why)
            set_ctx(e.s, gid, to_file=None, filed=None)


def filing(s, job):
    """Whether the plan or split that filed this part is still at work, so its hold must stay."""
    if not job["ctx"].get("held"):
        return False
    if job["goal_id"] and goal_row(s, job["goal_id"])["ctx"].get("to_file"):
        return True
    return any(
        job["id"] in (json.loads(r["ctx_json"]).get("split") or {}).values()
        for r in s.all(
            "SELECT ctx_json FROM job WHERE repo_id=? AND state NOT IN ('done','parked')",
            job["repo_id"],
        )
    )


def dropped(s, job_id):
    """Whether drop_split parked this part, and nobody has taken it up since."""
    job = s.job(job_id)
    return bool(job and job["ctx"].get("dropped"))


def still_named(s, job_id, parts):
    """What an earlier split filed, without the keys that stand for other work in the new plan."""
    titles = {i["key"]: i["title"] for i in parts}
    return {
        k: j
        for k, j in (s.job(job_id)["ctx"].get("split") or {}).items()
        if k not in titles or titles[k] == (s.job(j) or {}).get("title")
    }


def given_up(s, job_id):
    """Whether this part was parked by drop_split and its issue then closed without a merge."""
    job = s.job(job_id)
    return (
        dropped(s, job_id)
        and job["state"] == "done"
        and not job["ctx"].get("merge_sha")
    )


def take_up(s, job_id):
    """A part that an earlier, unfinished split parked is wanted again."""
    with s.tx():
        if not dropped(s, job_id):
            return
        if s.job(job_id)["state"] == "done":  # merged by hand since
            s.set_ctx(job_id, dropped=None)
            return
        # Its dependencies are the new plan's, which link() records.
        s.db.execute("DELETE FROM job_dep WHERE job_id=?", (job_id,))
        s.set_ctx(job_id, dropped=None)
        s.move(job_id, "ready", "the issue was split again")


def split(e, job, parts):
    """Replace one large issue with smaller ones."""
    s = e.s
    bad = check_plan(parts)
    if bad:
        e.doctor(job, "bad_split", bad)
        return
    filed = dict(job["ctx"].get("split") or {})
    # A reopened issue is split again: its new parts must not match the closed ones of the earlier round.
    again = job["ctx"].get("round")
    for i in parts:
        if i["key"] not in filed or dropped(s, filed[i["key"]]):
            mark = f"Split from #{job['issue_number']}, part {i['key']}." + (
                f" Round {again}." if again else ""
            )
            # The same title finds the issue already filed. New work under an old key is filed anew.
            where = (e, job["full_name"], job["repo_id"], i)
            jid = file_one(*where, mark, job["goal_id"])
            while given_up(s, jid):
                # Taking up a closed issue would end at the next sync. Its number leads to the one filed in its place.
                instead = f"{mark} In place of #{s.job(jid)['issue_number']}."
                jid = file_one(*where, instead, job["goal_id"])
            filed[i["key"]] = jid
            take_up(s, filed[i["key"]])
            s.set_ctx(job["id"], split=filed)
    # A parked part the new plan no longer names stays parked, and nothing waits for it.
    keys = {i["key"] for i in parts}
    filed = {k: j for k, j in filed.items() if k in keys or not dropped(s, j)}
    with s.tx():
        link(s, parts, filed)
    # A part dropped before it started has no job, so no number to name.
    numbers = [
        s.val("SELECT issue_number FROM job WHERE id=?", j) for j in filed.values()
    ]
    names = ", ".join(f"#{n}" for n in numbers if n) or "parts since removed"
    s.send(
        e.key(job, "split"),
        "comment",
        repo=job["full_name"],
        number=job["issue_number"],
        body=f"Split into {names}.",
    )
    if job["issue_number"]:
        e.gh.close_issue(job["full_name"], job["issue_number"])
    s.set_ctx(job["id"], pending=None)
    s.move(job["id"], "done", f"split into {names}")


def finish_check(e, g):
    s = e.s
    rows = s.all(
        "SELECT state, count(*) n FROM job WHERE goal_id=? GROUP BY state", g["id"]
    )
    states = {r["state"]: r["n"] for r in rows}
    # A job that needs a parked one will not start, so it does not keep the goal open.
    stuck = s.val(
        "SELECT count(DISTINCT job_id) FROM job_dep JOIN job a ON a.id=job_id JOIN job b ON b.id=needs_job_id "
        "WHERE a.goal_id=? AND a.state IN ('ready','waiting') AND b.state!='done'",
        g["id"],
    )
    idle = states.get("ready", 0) + states.get("waiting", 0)
    if states.get("parked") and idle == stuck:
        states.pop("ready", None)
        states.pop("waiting", None)
    if not states or set(states) - {"done", "parked"}:
        return
    if states.get("parked"):
        coming_back = s.val(
            "SELECT 1 FROM job WHERE goal_id=? AND state='parked' "
            "AND json_extract(ctx_json,'$.again_at') IS NOT NULL",
            g["id"],
        )
        park(e, g, f"{states['parked']}{JOBS_PARKED}", tell=not coming_back)
        return
    s.update("goal", g["id"], state="testing")


def park(e, g, why, tell=True):
    stop_filing(e, g["id"], why)
    e.s.update("goal", g["id"], state="parked", result=why)
    e.s.event("goal_parked", goal=g["id"], why=why)
    if not tell:  # a job in it will be tried again by itself
        return
    e.s.send(
        f"goal-parked-{g['id']}-{g['rounds']}",
        "notify",
        text=f"I stopped a goal in {g['full_name']}: {why}",
    )


def failure(e, a, cls, why):
    s, g = e.s, goal_row(e.s, a["goal_id"])
    if cls in ("quota", "auth"):
        return
    n = g["ctx"].get("tries", 0) + 1
    set_ctx(s, g["id"], tries=n, wake=s.now() + 60 * 5 ** min(n, 3))
    if n >= 4:
        park(e, g, f"{a['role']} failed {n} times: {str(why)[:300]}")


def stop(e, gid, why="stopped by the owner"):
    s = e.s
    kill_attempts(e, "goal_id", gid, "the goal was stopped")  # its planner or tester
    stop_filing(e, gid, why)  # before the jobs are parked, so their order is recorded
    for j in s.all("SELECT id FROM job WHERE goal_id=? AND state!='done'", gid):
        kill_job(e, j["id"], "the goal was stopped")
    s.update("goal", gid, state="parked", result=why)


def kill_attempts(e, column, key, why):
    """Stop the live workers of one job or goal, and drop results not yet applied. The column is job_id or goal_id."""
    from . import budgets, workers
    from .engine import saved_pid, sweep

    for a in e.s.all(
        f"SELECT * FROM attempt WHERE {column}=? AND state IN ('starting','running')",
        key,
    ):
        rd = e.run_dir(a["id"])
        pid = a["pid"] or saved_pid(rd)
        if workers.alive(pid, rd):
            workers.kill(pid)
            budgets.estimate_killed(e.s, e.cfg, a)
        sweep(pid, rd)  # a worker that just exited may have left a server running
        e.s.finish_attempt(a["id"], a["fence"], "killed", "stopped", {"why": why})
    for a in e.s.all(
        f"SELECT id, job_id FROM attempt WHERE {column}=? AND EXISTS "
        "(SELECT 1 FROM meta WHERE k='apply:'||attempt.id)",
        key,
    ):
        e.s.db.execute("DELETE FROM meta WHERE k=?", (f"apply:{a['id']}",))
        e.s.event("stale_result", a["job_id"], a["id"], why=why)


def kill_job(e, job_id, why):
    s = e.s
    kill_attempts(e, "job_id", job_id, why)
    job = s.job(job_id)
    # None: a part labeled not for Foreman before it started has no job any more.
    if job and job["state"] == "parked":
        s.set_ctx(job_id, again_at=None)
    elif job and job["state"] != "done":
        e.park(job, why, again=False)
