"""foreman rebuild: jobs from GitHub after the database was lost. History and rules come only from a backup."""

import json
import re
import shutil

from . import policy
from .git import GitError
from .github import BOT, GitHubError


def hidden(commands):
    """The last line of a pull request: its checks, in a form that no command can break out of."""
    text = json.dumps(commands).replace(">", "\\u003e")
    return f"<!-- foreman-checks:{text} -->"


def acceptance(body):
    """The commands Foreman wrote into its own pull request. Only the last line counts: a model wrote some of the
    text above it."""
    last = (body.rstrip().splitlines() or [""])[-1]
    m = re.fullmatch(r"<!-- foreman-checks:(\[.*\]) -->", last)
    try:
        found = json.loads(m[1]) if m else []
    except ValueError:
        return []
    return found if all(isinstance(c, str) and c for c in found) else []


def run(e):
    s = e.s
    if s.val("SELECT 1 FROM attempt WHERE job_id IS NOT NULL"):
        raise ValueError(
            "the database still has its history, so there is nothing to rebuild"
        )
    if not e.gh_ok():
        raise ValueError("GitHub asked for a pause. Try again in a few minutes")
    # Jobs get new numbers, and these folders are named by the old ones.
    shutil.rmtree(e.home / "cache" / "jobs", ignore_errors=True)
    e.poll_at.pop("sync", None)
    e.sync()
    found, failed, names, more = 0, [], set(), []
    for r in e.snap["repos"]:
        if r["pr_count"] > len(r["prs"]):
            more.append(f"{r['full_name']} ({len(r['prs'])} of {r['pr_count']})")
        for p in r["prs"]:
            m = re.match(r"foreman/(\d+)-", p["branch"])
            if p["author"] != BOT or not p["branch"].startswith("foreman/"):
                continue
            where = f"{r['full_name']} PR #{p['number']}"
            names.add(r["full_name"])
            jid = s.val(
                "SELECT job.id FROM job JOIN repo ON repo.id=repo_id WHERE full_name=? AND issue_number=? AND "
                "state='ready' AND pr_number IS NULL",
                r["full_name"],
                int(m[1]) if m else None,
            )
            if not jid:
                known = s.val(
                    "SELECT 1 FROM job JOIN repo ON repo.id=repo_id WHERE full_name=? AND pr_number=?",
                    r["full_name"],
                    p["number"],
                )
                if not known:
                    failed.append(f"{where} (it has no open issue to go with it)")
                continue
            try:
                with s.tx():
                    adopt(e, s.job(jid), p)
                found += 1
            except (GitError, GitHubError, OSError) as x:
                failed.append(f"{where} ({str(x)[:100]})")
    jobs = s.val("SELECT count(*) FROM job WHERE state!='done'")
    s.event("rebuilt", jobs=jobs, prs=found, failed=failed)
    text = f"Rebuilt {jobs} jobs, {found} of them with an open pull request."
    if failed:
        text += f" Not recovered: {'; '.join(failed)}."
    if more:
        text += (
            f" Only some open pull requests were read in {', '.join(more)}. Close or merge the old ones by hand: "
            "a job whose pull request was not read starts over."
        )
    if names:
        text += (
            " No repository was turned on. These have pull requests by Foreman: "
            f"{', '.join(sorted(names))}. Turn each one on with: foreman enable <name>"
        )
    return text


def adopt(e, job, p):
    """Join a job to the pull request it had. It is tested and reviewed again from the start."""
    s, jid, repo = e.s, job["id"], e.repo(job)
    # Every read comes first: the outer transaction cannot undo half of one job.
    main = repo.fetch()
    rows = repo.changed(repo.default, p["sha"])
    commands = acceptance(p["body"])
    # What its worker said about risk is lost, and losing it must not lower the risk. So the owner is asked.
    facts = policy.facts(
        job["full_name"],
        [path for path, _ in rows],
        sum(n for _, n in rows),
        e.repo_cfg(job["full_name"]).get("protected", ()),
        "high",
    )
    s.update(
        "job",
        jid,
        pr_number=p["number"],
        head_sha=p["sha"],
        branch=p["branch"],
        base_sha=main,
        acceptance_json=json.dumps(commands),
        risk="high",
    )
    s.set_ctx(jid, head=p["sha"], facts=facts, ci_since=s.now())
    if not commands:
        s.move(jid, "parked", "rebuilt, but its pull request names no checks to run")
        return
    s.move(jid, "building", "rebuilt from GitHub")
    s.move(jid, "verifying", "rebuilt from its pull request")
