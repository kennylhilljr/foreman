"""Goals: from a short prompt or a full spec to issues, and a final check of the finished product."""

import json
import subprocess

from . import budgets, policy, prompts
from .git import GitError, Repo
from .github import GitHubError

JOBS_PARKED = " of its jobs are parked"


def create(e, repo_name, text, source, by):
    s = e.s
    repo = s.one(
        "SELECT * FROM repo WHERE full_name=? OR full_name LIKE ?",
        repo_name,
        f"%/{repo_name}",
    )
    if not repo:
        raise ValueError(f"I do not know a repository called {repo_name}")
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
        try:
            start_one(e, g, busy)
        except GitHubError as x:
            if x.retry_at:
                raise  # GitHub asked everyone to pause
            e.gh_error("goals", x)
        except (GitError, OSError, subprocess.SubprocessError) as x:
            s.event("step_error", goal=g["id"], step="goals", error=str(x)[:400])


def start_one(e, g, busy):
    s = e.s
    if e.working(goal_id=g["id"]):
        return
    if g["ctx"].get("to_file"):
        file_issues(e, g)
        return
    if g["state"] == "active":
        finish_check(e, g)
        return
    if (
        busy
        or not g["enabled"]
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
        set_ctx(s, g["id"], filed=filed)
    link(s, g["ctx"]["to_file"], filed)
    set_ctx(s, g["id"], to_file=None, filed=None)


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
        return add_job(s, repo_id, n, i, body, goal_id)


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
    for i in issues:
        for d in i["depends_on"]:
            s.db.execute(
                "INSERT OR IGNORE INTO job_dep VALUES(?,?)", (filed[i["key"]], filed[d])
            )


def split(e, job, parts):
    """Replace one large issue with smaller ones."""
    s = e.s
    bad = check_plan(parts)
    if bad:
        e.doctor(job, "bad_split", bad)
        return
    filed = dict(job["ctx"].get("split") or {})
    for i in parts:
        if i["key"] not in filed:
            mark = f"Split from #{job['issue_number']}, part {i['key']}."
            filed[i["key"]] = file_one(
                e, job["full_name"], job["repo_id"], i, mark, job["goal_id"]
            )
            s.set_ctx(job["id"], split=filed)
    link(s, parts, filed)
    names = ", ".join(
        f"#{s.val('SELECT issue_number FROM job WHERE id=?', j)}"
        for j in filed.values()
    )
    s.send(
        f"split-{job['id']}",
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
        park(e, g, f"{states['parked']}{JOBS_PARKED}")
        return
    s.update("goal", g["id"], state="testing")


def park(e, g, why):
    e.s.update("goal", g["id"], state="parked", result=why)
    e.s.event("goal_parked", goal=g["id"], why=why)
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


def stop(e, gid):
    s = e.s
    kill_attempts(e, "goal_id", gid, "the goal was stopped")  # its planner or tester
    for j in s.all(
        "SELECT id FROM job WHERE goal_id=? AND state NOT IN ('done','parked')", gid
    ):
        kill_job(e, j["id"], "the goal was stopped")
    s.update("goal", gid, state="parked", result="stopped by the owner")


def kill_attempts(e, column, key, why):
    """Stop the live workers of one job or goal. The column is job_id or goal_id."""
    from . import budgets, workers

    for a in e.s.all(
        f"SELECT * FROM attempt WHERE {column}=? AND state IN ('starting','running')",
        key,
    ):
        if workers.alive(a["pid"], e.run_dir(a["id"])):
            workers.kill(a["pid"])
            budgets.estimate_killed(e.s, e.cfg, a)
        e.s.finish_attempt(a["id"], a["fence"], "killed", "stopped", {"why": why})


def kill_job(e, job_id, why):
    s = e.s
    kill_attempts(e, "job_id", job_id, why)
    job = s.job(job_id)
    if job["state"] not in ("parked", "done"):
        e.park(job, why)
