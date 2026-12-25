"""Risk, protected paths, and the rules the owner teaches. No model is involved in any of it."""

import fnmatch
import glob
import json
import re

CATEGORIES = {
    "workflow_change": "changes to CI workflows",
    "secrets_auth": "changes to secrets, sign-in or permissions",
    "data_deletion": "permanent data deletion",
    "migration": "database migrations",
    "production_deploy": "production deploys",
    "spend": "spending over a cap",
    "breaking_api": "breaking changes to a public interface",
    "install_scripts": "changes to install scripts, hooks or services",
    "dependency": "dependency changes",
    "security_finding": "security findings",
    "agent_instructions": "changes to instructions that agents follow",
    "goal_change": "changes to the original goal",
    "public_release": "publishing or license changes",
    "main_broken": "a broken default branch",
    "ambiguous": "unclear requirements",
    "other": "other questions",
}
# A rule for one of these needs a second confirmation and covers one repository.
GUARDED = {"production_deploy", "data_deletion", "secrets_auth", "spend"}
# Asked unless a rule says otherwise. Everything else goes to the decider.
ASK = {
    "workflow_change",
    "secrets_auth",
    "data_deletion",
    "migration",
    "production_deploy",
    "spend",
    "breaking_api",
    "install_scripts",
    "goal_change",
    "public_release",
    "main_broken",
    "agent_instructions",
}

PATHS = [
    (
        "agent_instructions",
        r"(^|/)(AGENTS|CLAUDE|GEMINI)(\.(override|local))?\.md$|(^|/)\.(claude|codex|cursor|clinerules)/"
        r"|(^|/)\.(cursorrules|windsurfrules|clinerules)$|(^|/)\.mcp\.json$"
        r"|(^|/)\.github/(copilot-instructions\.md$|instructions/)",
    ),
    (
        "production_deploy",
        r"(^|/)scripts/[^/]*deploy[^/]*$|(^|/)deploy(ment)?s?/(?!.*\.(md|rst)$)"
        r"|(^|/)deploy[^/]*\.(sh|py|js|ts|ya?ml|toml)$|(^|/)(k8s|kubernetes|helm)/(?!.*\.(md|rst)$)"
        r"|(^|/)(fly\.toml|vercel\.json|netlify\.toml|render\.yaml|Procfile|Dockerfile[^/]*"
        r"|(docker-)?compose(\.[^/]+)?\.ya?ml)$",
    ),
    ("workflow_change", r"^\.github/(workflows|actions)/|^\.gitlab-ci|^\.circleci/"),
    (
        "secrets_auth",
        r"(^|/)\.env|\.(pem|key|p12)$|(^|/)(secrets?|credentials?)(/|\.|$)|(^|/)(auth|oauth|iam|rbac)(/|\.|_|-)"
        r"|CODEOWNERS$|(^|/)(login|session|authentication)s?(/|\.|_|-)"
        r"|(^|/)(authz|authorization|permissions?)(/|\.|_|-)|(^|/)\.npmrc$",
    ),
    (
        "install_scripts",
        r"^\.gitmodules$|(^|/)\.claude/(settings|hooks)|(^|/)hooks/|\.plist$|(^|/)(install|bootstrap)[^/]*\.sh$"
        r"|(^|/)(launchd|systemd)/|\.(tf|tfvars)$|(^|/)\.husky/|(^|/)\.pre-commit-config\.yaml$|(^|/)setup\.py$",
    ),
    (
        "migration",
        r"(^|/)migrations?/|(^|/)alembic/versions/|(^|/)db/migrate/|(^|/)schema\.(sql|rb)$|\.prisma$",
    ),
    ("public_release", r"(^|/)LICENSE"),
    (
        "dependency",
        r"(^|/)(package(-lock)?\.json|pnpm-lock\.yaml|yarn\.lock|requirements[^/]*\.txt|pyproject\.toml|uv\.lock"
        r"|poetry\.lock|Cargo\.(toml|lock)|go\.(mod|sum))$",
    ),
]
PATHS = [(c, re.compile(p, re.I)) for c, p in PATHS]
HIGH = ASK
# Markdown that steers an agent is code, and so is any .txt outside docs, such as requirements.txt.
DOCS = re.compile(
    r"^(?!.*(^|/)(prompts?|skills|agents?|commands|rules|\.claude)/)(?!.*(^|/)(SKILL|AGENTS|CLAUDE|GEMINI)\.md$)"
    r"(?!.*(^|/)([^/]*prompt[^/]*\.md|(requirements|constraints)[^/]*\.txt|CMakeLists\.txt)$)"
    r"(.*\.(md|rst|png|svg|jpg|gif)$|(.*/)?docs/.*\.txt$)",
    re.I,
)
LOCKS = re.compile(
    r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|uv\.lock|poetry\.lock|Cargo\.lock|go\.sum)$"
)
SECRET = [
    # The last line counts too: the end of a log can hold a key without its first line.
    (
        "a private key",
        re.compile(r"-----(BEGIN|END) [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----"),
    ),
    (
        "an AWS secret key",
        re.compile(
            r"aws_?secret\w*[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])",
            re.I,
        ),
    ),
    ("an npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("a Slack app token", re.compile(r"\bxapp-[A-Za-z0-9-]{20,}")),
    (
        "a GitHub token",
        re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{60,})"),
    ),
    ("an AWS key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("an API key", re.compile(r"\bsk-(ant-|proj-)?[A-Za-z0-9_-]{32,}")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}")),
]


def categories(paths, protected=()):
    """The set of path categories a change touches. protected holds the repository's own globs."""
    found = {c for p in paths for c, rx in PATHS if rx.search(p)}
    if any(fnmatch.fnmatch(p, g) for p in paths for g in protected):
        found.add("install_scripts")
    return found


def narrow(category, paths):
    """What a rule taught from a question may match. A category the paths do not show is only the
    worker's word, so that rule stays on these paths."""
    if paths and category not in categories(paths):
        return {"paths": [glob.escape(p) for p in paths]}
    return {}


def facts(repo, paths, lines=0, protected=(), planned_risk="normal", claimed=()):
    cats = categories(paths, protected)
    # A worker can add a risky category to its own change, never remove one.
    cats |= {c for c in claimed if c in CATEGORIES}
    risk = "high" if cats & HIGH or planned_risk == "high" else "normal"
    # A change in any category is reviewed, even when every file looks like documentation.
    if risk == "normal" and not cats and paths and all(DOCS.search(p) for p in paths):
        risk = "low"
    return {
        "repo": repo,
        "paths": sorted(paths)[:200],
        "cut": len(paths) > 200,
        "lines": lines,
        "categories": sorted(cats),
        "risk": risk,
    }


def skip_review(f):
    # The risk comes from every path; the stored list may be cut short.
    return bool(f["paths"]) and f["risk"] == "low"


def is_manifest(path):
    """A dependency manifest or lock file."""
    return bool(LOCKS.search(path)) or "dependency" in categories([path])


def neutral(text):
    """Model or issue text made safe to post: it can mention nobody, close no issue and switch off no CI."""
    text = re.sub(
        r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)(\s*:?\s+)"
        r"(?:https?://github\.com/[\w.-]+/[\w.-]+/issues/|(?:[\w.-]+/[\w.-]+)?#|GH-)(\d+)",
        r"\1\2issue \3",
        text or "",
        flags=re.I,
    )
    text = re.sub(
        r"\[(skip ci|ci skip|no ci|skip actions|actions skip)\]",
        r"(\1)",
        text,
        flags=re.I,
    )
    text = re.sub(r"\b(skip-checks)\s*:(\s*true)", r"\1 =\2", text, flags=re.I)
    # An invisible word joiner after the @ stops a mention, inside code spans and outside them.
    return re.sub(r"(?<![\w/.])@(?=[A-Za-z0-9])", "@\u2060", text)


def readable(text):
    """Text read back from GitHub without the word joiners neutral() put in: nobody sees them, and code breaks."""
    return text and text.replace("@\u2060", "@")


def leaked_secret(text):
    return next((label for label, rx in SECRET if rx.search(text or "")), None)


# ---------- learned rules ----------


def matches(rule, category, f, repo_id):
    if rule["state"] != "active" or rule["category"] != category:
        return False
    if rule["repo_id"] and rule["repo_id"] != repo_id:
        return False
    m = json.loads(rule["match_json"])
    paths = f.get("paths", [])
    if m.get("paths") and f.get("cut"):
        # Some paths are unknown, so a rule about paths can only make Foreman ask.
        return rule["action"] == "ask"
    if m.get("paths") and not (
        paths and all(any(fnmatch.fnmatch(p, g) for g in m["paths"]) for p in paths)
    ):
        return False
    return not (m.get("max_lines") and f.get("lines", 0) > m["max_lines"])


def find_rule(store, category, f, repo_id):
    """The narrowest matching rule; on a tie, asking wins."""
    hits = [
        r
        for r in store.all("SELECT * FROM policy_rule WHERE state='active'")
        if matches(r, category, f, repo_id)
    ]
    if not hits:
        return None
    return max(
        hits,
        key=lambda r: (
            bool(r["repo_id"]),
            len(json.loads(r["match_json"])),
            r["action"] == "ask",
            r["id"],
        ),
    )


def deciding(store, category, f, repo_id):
    """The categories that settle who answers a question: its own, and those of the change that are risky or that
    the owner always wants to be asked about."""
    also = []
    for c in f.get("categories", []):
        rule = find_rule(store, c, f, repo_id)
        if c in ASK or (rule and rule["action"] == "ask"):
            also.append(c)
    return list(dict.fromkeys([category, *also]))


def breaking_deploy(cats):
    """A deploy change that breaks something is the owner's to decide, whatever the rules say."""
    return {"production_deploy", "breaking_api"} <= set(cats)


def all_decide(store, cats, f, repo_id):
    """Whether a decide rule covers every risky category. False when there is none to cover."""
    if breaking_deploy(cats):
        return False
    risky = [c for c in cats if c in ASK]
    rules = [find_rule(store, c, f, repo_id) for c in risky]
    return bool(risky) and all(r and r["action"] == "decide" for r in rules)


def route(store, cats, f, repo_id):
    """("decide"|"ask", category, rule). A change in several categories is decided only if every one may be."""
    cats = [c for c in cats if c in CATEGORIES] or ["other"]
    if breaking_deploy(cats):
        return "ask", "production_deploy", None
    results = []
    for c in cats:
        rule = find_rule(store, c, f, repo_id)
        action = rule["action"] if rule else ("ask" if c in ASK else "decide")
        results.append((action, c, rule))
    asks = [r for r in results if r[0] == "ask"]
    return asks[0] if asks else next((r for r in results if r[2]), results[0])


def describe(store, rule):
    where = (
        store.val("SELECT full_name FROM repo WHERE id=?", rule["repo_id"])
        if rule["repo_id"]
        else None
    )
    where = f"In {where.split('/')[-1]}" if where else "In every repository"
    m = json.loads(rule["match_json"])
    extra = f" that only touch {', '.join(m['paths'])}" if m.get("paths") else ""
    verb = (
        "I will decide" if rule["action"] == "decide" else "I will always ask you about"
    )
    tail = " myself" if rule["action"] == "decide" else ""
    return f"{where}, {verb} {CATEGORIES[rule['category']]}{extra}{tail}."


def sentence(store, category, repo_id, action, facts_json=None):
    """The rule that teaching from a decision would save."""
    match = narrow(category, json.loads(facts_json or "{}").get("paths") or [])
    rule = {"category": category, "repo_id": repo_id, "action": action}
    return describe(store, {**rule, "match_json": json.dumps(match)})


class NeedsConfirm(Exception):
    pass


def teach(
    store,
    category,
    action,
    created_by,
    source_text,
    repo_id=None,
    match=None,
    guidance="",
    confirmed=False,
):
    """Save a rule from the owner. Returns (rule, sentence). Callers must have checked who is asking."""
    if category not in CATEGORIES or action not in ("decide", "ask"):
        raise ValueError("unknown category or action")
    if not created_by:
        raise ValueError("a rule needs the owner's identity")
    if category in GUARDED and action == "decide":
        if not repo_id:
            raise NeedsConfirm(
                f"Rules about {CATEGORIES[category]} cover one repository at a time."
            )
        if not confirmed:
            raise NeedsConfirm(
                f"Please confirm: let me decide {CATEGORIES[category]} myself in this repository?"
            )
    with store.tx():
        same = [
            r
            for r in store.all(
                "SELECT * FROM policy_rule WHERE category=? AND state='active'",
                category,
            )
            if r["repo_id"] == repo_id and json.loads(r["match_json"]) == (match or {})
        ]
        for r in same:
            store.update("policy_rule", r["id"], state="removed")
        rid = store.insert(
            "policy_rule",
            category=category,
            repo_id=repo_id,
            match_json=json.dumps(match or {}),
            action=action,
            guidance=guidance,
            created_by=created_by,
            source_text=source_text,
            created_at=store.now(),
        )
        store.event(
            "rule_added", rule=rid, category=category, action=action, by=created_by
        )
    rule = store.one("SELECT * FROM policy_rule WHERE id=?", rid)
    text = describe(store, rule)
    if action == "decide":
        past = store.all(
            "SELECT * FROM decision WHERE decided_by='owner' ORDER BY id DESC LIMIT 20"
        )
        n = sum(
            matches(rule, d["category"], json.loads(d["facts_json"]), d["repo_id"])
            for d in past
        )
        if past:
            text += f" This would have covered {n} of your last {len(past)} questions."
    return rule, text


def suspend_for(store, rule_id, why):
    with store.tx():
        rule = store.one("SELECT * FROM policy_rule WHERE id=?", rule_id)
        if rule and rule["state"] == "active":
            store.update("policy_rule", rule_id, state="suspended")
            store.event("rule_suspended", rule=rule_id, why=why)
            store.send(
                f"rule-suspended-{rule_id}",
                "notify",
                text=f"I suspended a rule after a problem ({why}): {describe(store, rule)} Turn it back on from the Rules page.",
            )
