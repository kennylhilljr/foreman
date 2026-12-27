"""Questions from agents that are not Foreman's own workers, such as a terminal session or a chat agent.

The owner's rules say who answers, exactly as for a job's question. What Foreman may decide goes to the decider."""

import json
import sqlite3

from . import budgets, goals, policy, prompts
from .github import GitHubError

OWNER = "Ask the owner"  # offered to the decider only
TRIES = 3
AT_ONCE = 2
A_DAY = 100  # an agent that asks in a loop is refused after this many
TOO_LONG = 1800  # an answer this late helps nobody, so the owner gets the question


def put(e, asker, question, options, recommended="", category="other", repo=None):
    """Record a question and return its number. The same question again returns the one already asked."""
    s = e.s
    question = question.strip()
    options = list(dict.fromkeys(o.strip() for o in options if o.strip()))
    if not question or len(options) < 2 or OWNER in options:
        raise ValueError("give a question and at least two options")
    if recommended and recommended not in options:
        raise ValueError("the recommended answer is not one of the options")
    if category not in policy.CATEGORIES:
        raise ValueError(f"unknown category {category}")
    # It goes to a model and maybe to Slack.
    if found := policy.leaked_secret("\n".join([question, *options, str(asker)])):
        raise ValueError(f"the question holds {found}. Take it out and ask again")
    repo = goals.find_repo(s, repo) if repo else None
    repo_id = repo["id"] if repo else None
    asker = str(asker)[:80]
    # Only the very same question counts as asked before, and Foreman's own answer to it only for an hour: the words
    # may fit another change by then.
    for d in s.all(
        "SELECT * FROM decision WHERE job_id IS NULL AND goal_id IS NULL AND question=? AND category=? "
        "AND recommended=? AND (answer IS NULL OR answered_at>=?) ORDER BY id DESC",
        question,
        category,
        recommended,
        s.now() - 86400,
    ):
        if (
            json.loads(d["facts_json"]).get("asked_by") == asker
            and d["repo_id"] == repo_id
            and set(labels(d)) == set(options)
            and (d["decided_by"] != "decider" or d["answered_at"] >= s.now() - 3600)
        ):
            return str(d["id"])
    asked_today = s.val(
        "SELECT count(*) FROM decision WHERE asked_at>=? AND json_extract(facts_json,'$.asked_by') IS NOT NULL",
        s.now() - 86400,
    )
    if asked_today >= A_DAY:
        raise ValueError(
            f"agents have asked {A_DAY} questions in a day, so this one is not taken"
        )
    did = s.ask(
        question,
        [{"label": o, "action": "answer"} for o in options],
        recommended,
        category,
        {
            "asked_by": asker,
            "repo": repo["full_name"] if repo else "",
            "paths": [],
            # The paths are not known, so a rule about paths can only send this to the owner.
            "cut": True,
        },
        repo_id=repo_id,
    )
    d = s.one("SELECT * FROM decision WHERE id=?", did)
    if route(s, d)[0] == "ask":
        to_owner(s, d)
    return str(did)


def labels(d):
    return [o["label"] for o in json.loads(d["options_json"])]


def route(s, d):
    f = json.loads(d["facts_json"])
    return policy.route(s, [d["category"]], f, d["repo_id"])


def to_owner(s, d):
    f = {**json.loads(d["facts_json"]), "owner_only": True}
    s.update("decision", d["id"], facts_json=json.dumps(f), rule_id=None)
    s.send(f"question-{d['id']}", "question", decision=d["id"])


def with_decider(d):
    """Whether this open question is still Foreman's to answer, so the owner is not shown it."""
    f = json.loads(d["facts_json"])
    return "asked_by" in f and not f.get("owner_only")


def busy(s, d):
    return s.val(
        "SELECT 1 FROM attempt a WHERE id=? AND (state IN ('starting','running') "
        "OR EXISTS (SELECT 1 FROM meta WHERE k='apply:'||a.id))",
        int(s.meta(f"asked:{d['id']}") or 0),
    )


def start(e):
    s = e.s
    waiting = [
        d
        for d in s.all(
            "SELECT * FROM decision WHERE answer IS NULL AND job_id IS NULL AND goal_id IS NULL ORDER BY id"
        )
        if with_decider(d)
    ]
    running = sum(bool(busy(s, d)) for d in waiting)
    for d in waiting:
        if running >= AT_ONCE:
            return
        if busy(s, d) or int(s.meta(f"askwait:{d['id']}") or 0) > s.now():
            continue
        try:
            running += start_one(e, d)
        except (sqlite3.OperationalError, GitHubError):
            raise  # the database or the owner marker is the problem, not this question
        except Exception as x:  # one question must not stop the jobs
            s.event("step_error", step="asked", error=f"{type(x).__name__}: {x}"[:400])
            count(s, d)


def start_one(e, d):
    """Whether a decider was started."""
    s = e.s
    repo = s.one("SELECT * FROM repo WHERE id=?", d["repo_id"] or 0)
    if repo and not repo["enabled"]:
        # A repository Foreman does not run may be one that must stay with Claude.
        provider = None if budgets.available(s, "claude", "decider") else "claude"
    else:
        provider, _ = budgets.pick(s, e.cfg, "decider")
    if not provider:
        return False
    cwd = e.home / "work" / "asked"
    cwd.mkdir(parents=True, exist_ok=True)
    aid = e.launch("decider", provider, text(s, d), cwd)
    if not aid:
        count(s, d)
        return False
    s.meta(f"asked:{d['id']}", aid)
    return True


def text(s, d):
    f = json.loads(d["facts_json"])
    kept = [
        said
        for c, said in policy.CATEGORIES.items()
        if policy.route(s, [c], f, d["repo_id"])[0] == "ask"
    ]
    rule = route(s, d)[2]
    return prompts.render(
        "asked",
        repo=f["repo"] or "not named",
        asker=prompts.fence("asked by", f["asked_by"]),
        question=prompts.fence("question", d["question"]),
        options=prompts.fence("options", json.dumps([*labels(d), OWNER])),
        recommended="The agent recommends: "
        + prompts.fence("recommended", d["recommended"])
        if d["recommended"]
        else "The agent recommends nothing.",
        kept="; ".join([*kept, "a production deploy that breaks something"]),
        guidance="The owner's guidance for this kind of question:\n"
        + prompts.fence("guidance", rule["guidance"])
        if rule and rule["guidance"]
        else "",
    )


def of(s, a):
    """The open question an attempt was started for."""
    key = s.val("SELECT k FROM meta WHERE k LIKE 'asked:%' AND v=?", str(a["id"]))
    return key and s.one(
        "SELECT * FROM decision WHERE id=? AND answer IS NULL", int(key.split(":")[1])
    )


def result(e, a, r):
    s, d = e.s, of(e.s, a)
    if not d or not with_decider(d):
        return
    # Routed again: a rule may have been removed since the question was handed over.
    action, _, rule = route(s, d)
    unsure = d["category"] == "production_deploy" and (
        r["answer"] != d["recommended"] or r["confidence"] == "low"
    )
    if action == "ask" or unsure or r["answer"] not in labels(d):
        to_owner(s, d)
        return
    if rule:
        s.update("decision", d["id"], rule_id=rule["id"])
        s.db.execute(
            "UPDATE policy_rule SET used_count=used_count+1 WHERE id=?", (rule["id"],)
        )
    low = " (low confidence, safer option)" if r["confidence"] == "low" else ""
    e.answer(d["id"], r["answer"], "decider", r["reason"] + low)


def failure(e, a, cls):
    """A decider that gave no answer. It runs again, and after a few tries the owner is asked."""
    s, d = e.s, of(e.s, a)
    if not d or cls in ("quota", "auth"):
        return
    if cls == "provider":  # an outage, which is waited out until too_late
        s.meta(f"askwait:{d['id']}", s.now() + 60)
        return
    count(s, d)


def count(s, d):
    n = int(s.meta(f"asktries:{d['id']}") or 0) + 1
    s.meta(f"asktries:{d['id']}", n)
    if n >= TRIES:
        to_owner(s, d)


def too_late(s, d):
    """Hand the owner a question Foreman could not answer in time, as while it is paused or a provider is down."""
    if with_decider(d) and s.now() - d["asked_at"] >= TOO_LONG:
        to_owner(s, d)
