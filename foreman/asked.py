"""Questions from agents that are not Foreman's own workers, such as a terminal session or a chat agent.

The owner's rules say who answers, exactly as for a job's question. What Foreman may decide goes to the decider."""

import json

from . import budgets, goals, policy, prompts

OWNER = "Ask the owner"  # offered to the decider only
TRIES = 3
AT_ONCE = 2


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
    if found := policy.leaked_secret("\n".join([question, *options])):
        raise ValueError(f"the question holds {found}. Take it out and ask again")
    repo = goals.find_repo(s, repo) if repo else None
    repo_id = repo["id"] if repo else None
    for d in s.all(
        "SELECT * FROM decision WHERE job_id IS NULL AND goal_id IS NULL AND question=? "
        "AND (answer IS NULL OR answered_at>=?) ORDER BY id DESC",
        question,
        s.now() - 86400,
    ):
        if (
            "asked_by" in json.loads(d["facts_json"])
            and d["repo_id"] == repo_id
            and set(labels(d)) == set(options)
        ):
            return str(d["id"])
    did = s.ask(
        question,
        [{"label": o, "action": "answer"} for o in options],
        recommended,
        category,
        {
            "asked_by": str(asker)[:80],
            "repo": repo["full_name"] if repo else "",
            "paths": [],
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


def start(e):
    s, running = e.s, 0
    for d in s.all(
        "SELECT * FROM decision WHERE answer IS NULL AND job_id IS NULL AND goal_id IS NULL ORDER BY id"
    ):
        if not with_decider(d):
            continue
        if s.val(
            "SELECT 1 FROM attempt a WHERE id=? AND (state IN ('starting','running') "
            "OR EXISTS (SELECT 1 FROM meta WHERE k='apply:'||a.id))",
            int(s.meta(f"asked:{d['id']}") or 0),
        ):
            running += 1
            continue
        if running >= AT_ONCE:
            return
        repo = s.one("SELECT * FROM repo WHERE id=?", d["repo_id"] or 0)
        if repo and not repo["enabled"]:
            # A repository Foreman does not run may be one that must stay with Claude.
            provider = None if budgets.available(s, "claude", "decider") else "claude"
        else:
            provider, _ = budgets.pick(s, e.cfg, "decider")
        if not provider:
            continue
        cwd = e.home / "work" / "asked"
        cwd.mkdir(parents=True, exist_ok=True)
        aid = e.launch("decider", provider, text(s, d), cwd)
        if aid:
            s.meta(f"asked:{d['id']}", aid)
            running += 1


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
    n = int(s.meta(f"asktries:{d['id']}") or 0) + 1
    s.meta(f"asktries:{d['id']}", n)
    if n >= TRIES:
        to_owner(s, d)
