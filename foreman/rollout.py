"""Phases 1 to 4. Each gate reads evidence from the database; passing it moves the rollout forward by itself."""

import json
import statistics

DAY = 86400
OFF = "EXISTS (SELECT 1 FROM meta WHERE k='off:'||repo.full_name)"
FIRST = ["ctxd"]
SECOND = ["skills-catalog", "research-mcp"]
NAMES = {
    1: "watching only",
    2: "one repository",
    3: "goals and three repositories",
    4: "all repositories",
    5: "ready for the Mac Studio",
}


def stage(s):
    return int(s.meta("stage") or 1)


def check(ok, name, have, need):
    return {"ok": bool(ok), "name": name, "have": have, "need": need}


def gate(e):
    """The checks for the current stage."""
    s, now = e.s, e.s.now()
    since = int(s.meta("stage_since") or now)
    n = stage(s)
    hours = (now - since) / 3600
    if n == 1:
        from_ = max(since, now - 3 * DAY)
        comps = [
            json.loads(r["data_json"])["ok"]
            for r in s.all(
                "SELECT data_json FROM event WHERE kind='compare' AND at>=?", from_
            )
        ]
        gaps = s.val(
            "SELECT count(*) FROM event WHERE kind='gap' AND at>=? AND json_extract(data_json,'$.asleep')=0",
            from_,
        )
        return [
            check(hours >= 72, "hours of watching", round(hours, 1), 72),
            check(gaps == 0, "unexplained stalls in the last 3 days", gaps, 0),
            check(
                len(comps) >= 24 and all(comps),
                "hourly comparisons that match GitHub",
                f"{sum(comps)} of {len(comps)}",
                "all, at least 24",
            ),
        ]
    if n == 2:
        merged = s.val(
            "SELECT count(*) FROM event WHERE kind='merged' AND at>=?", since
        )
        return [check(merged >= 20, "jobs merged", merged, 20), *quality(s, since)]
    if n == 3:
        done = s.all("SELECT prompt FROM goal WHERE state='done'")
        short = sum(len(g["prompt"]) < 600 for g in done)
        failover = s.val(
            "SELECT count(*) FROM event a WHERE kind='breaker_open' AND at>=? AND EXISTS (SELECT 1 FROM attempt t WHERE "
            "t.state='succeeded' AND t.provider NOT IN ('local','openai', json_extract(a.data_json,'$.provider')) "
            "AND json_extract(a.data_json,'$.provider')!='openai' AND t.started_at "
            "BETWEEN a.at AND a.at+86400)",
            since,
        )
        return [
            check(short >= 1, "goals finished from a short prompt", short, 1),
            check(
                len(done) - short >= 1,
                "goals finished from a full spec",
                len(done) - short,
                1,
            ),
            check(
                failover >= 1, "times one provider covered for the other", failover, 1
            ),
            *quality(s, since),
        ]
    if n == 4:
        on = s.val("SELECT count(*) FROM repo WHERE enabled=1")
        total = s.val(
            f"SELECT count(*) FROM repo WHERE synced_at>? AND NOT {OFF}", now - DAY
        )
        times = [
            r["t"]
            for r in s.all(
                "SELECT max(e.at)-min(p.at) t FROM event e JOIN event p ON p.job_id=e.job_id AND p.kind='pr_open' "
                "WHERE e.kind='merged' AND e.at>=? GROUP BY e.job_id",
                since,
            )
        ]
        p90 = sorted(times)[int(len(times) * 0.9)] / 3600 if times else None
        return [
            check(on >= total, "repositories run by Foreman", on, total),
            check(hours >= 336, "days", round(hours / 24, 1), 14),
            check(
                p90 is not None and p90 < 4,
                "hours from PR to merge, 90th percentile",
                p90 and round(p90, 1),
                "under 4",
            ),
            *quality(s, since),
        ]
    return []


def quality(s, since):
    runs = s.all(
        "SELECT first_event_at, started_at, state FROM attempt WHERE provider!='local' AND role!='canary' AND started_at>=? "
        "AND state NOT IN ('starting','running')",
        since,
    )
    good = sum(
        1
        for r in runs
        if r["first_event_at"] and r["first_event_at"] - r["started_at"] <= 90
    )
    rate = good / len(runs) if runs else 0
    tokens = [
        r["t"]
        for r in s.all(
            "SELECT input_tokens+output_tokens t FROM attempt WHERE role='reviewer' AND state='succeeded' AND "
            "started_at>=?",
            since,
        )
    ]
    med = statistics.median(tokens) if tokens else None
    # Grouped by round as well: a reopened issue rightly gets a new pull request.
    dup = s.val(
        "SELECT count(*) FROM (SELECT job_id FROM event p WHERE kind='pr_open' AND at>=? GROUP BY job_id, "
        "(SELECT count(*) FROM event r WHERE r.job_id=p.job_id AND r.id<p.id AND r.kind='state' "
        "AND json_extract(r.data_json,'$.old')='done') HAVING count(*)>1)",
        since,
    )
    # Older ones were recorded only as a question, which did not name the job.
    red = s.val(
        "SELECT (SELECT count(*) FROM event WHERE kind='main_broken' AND at>=?) + (SELECT count(*) FROM decision "
        "WHERE category='main_broken' AND json_extract(facts_json,'$.job') IS NULL AND asked_at>=?)",
        since,
        since,
    )
    return [
        check(
            rate >= 0.99,
            "workers confirmed within 90 s",
            f"{rate:.0%} of {len(runs)}",
            "99%",
        ),
        check(
            med is not None and med < 800_000,
            "median tokens per review",
            med and round(med),
            "under 800,000",
        ),
        check(dup == 0, "duplicate pull requests", dup, 0),
        check(red == 0, "merges that broke a default branch", red, 0),
    ]


def run(e):
    """Called every few minutes."""
    s = e.s
    if not s.meta("stage"):
        s.meta("stage", 1)
        s.meta("stage_since", s.now())
    if not e.due("rollout", 300):
        return
    n = stage(s)
    if n == 4:
        add_group(e)
    write_owned(e)
    if n < 5 and s.val("SELECT count(*) FROM repo") and all(c["ok"] for c in gate(e)):
        advance(e, "its checks passed")


def advance(e, why):
    s = e.s
    n = min(5, stage(s) + 1)
    s.meta("stage", n)
    s.meta("stage_since", s.now())
    for name in {2: FIRST, 3: FIRST + SECOND}.get(n, []):
        for r in s.all(
            f"SELECT id FROM repo WHERE enabled=0 AND full_name LIKE ? AND NOT {OFF}",
            f"%/{name}",
        ):
            s.restart_clocks(r["id"])
            s.update("repo", r["id"], enabled=1)
    write_owned(e)
    s.event("stage", stage=n, why=why)
    text = f"Foreman moved to phase {n}, {NAMES[n]}, because {why}."
    if n == 4:
        text += " I add five repositories a day. When all are in, turn off the old pipeline with: deploy/old-pipeline.sh off"
    s.send(f"stage-{n}-{s.now()}", "notify", text=text)
    return text


def add_group(e):
    """Five more repositories a day, quietest first."""
    s = e.s
    if s.now() - int(s.meta("group_at") or 0) < DAY:
        return
    rows = s.all(
        f"SELECT id, full_name FROM repo WHERE enabled=0 AND paused IS NULL AND synced_at>? AND NOT {OFF} ORDER BY "
        "(SELECT count(*) FROM job WHERE repo_id=repo.id AND state!='done') LIMIT 5",
        s.now() - DAY,
    )
    if rows:
        s.meta("group_at", s.now())
        for r in rows:
            s.restart_clocks(r["id"])
            s.update("repo", r["id"], enabled=1)
        s.event("group", repos=[r["full_name"] for r in rows])


def write_owned(e):
    """The old pipeline reads this file and leaves these repositories alone."""
    names = [
        r["full_name"]
        for r in e.s.all(
            "SELECT full_name FROM repo WHERE enabled=1 ORDER BY full_name"
        )
    ]
    path = e.home / "state" / "owned.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(names))
    tmp.replace(path)


def text(e):
    n = stage(e.s)
    lines = [f"Phase {n}: {NAMES[n]}."]
    lines += [
        f"{'ok  ' if c['ok'] else 'wait'} {c['name']}: {c['have']} (needs {c['need']})"
        for c in gate(e)
    ]
    return "\n".join(lines)
