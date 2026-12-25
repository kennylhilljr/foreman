"""Run past issues through triage and review again, to compare a new model or prompt with the current one (FR-68).

It reads the database and Foreman's local mirrors. It writes only under <home>/replay, never the database, GitHub or
Slack. Only roles that cannot change anything run."""

import json
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

from . import prompts, workers
from .engine import (
    FIRST_REVIEW,
    REOPENED,
    blocking,
    notes_of,
    quoted,
    review_fields,
    reviewer_text,
    sweep,
    triage_text,
    useless,
    worker_risk,
)
from .git import Repo
from .web import Reader, masked, write_private

ROLES = ("triage", "reviewer")
# The CLIs a plan pays for. A call to the paid API has to be counted in the database, which replay never writes.
PROVIDERS = ("claude", "codex")
LIMIT, PER_REPO, PARALLEL = 10, 3, 2
NEAR = 10  # lines
BRANCH = "foreman/replay"
SHA = re.compile(r"[0-9a-f]{40}")
NOT_COVERED = [
    "The builder, tester, planner and decider roles. Planning here means triage of one issue.",
    "Reviews through the paid OpenAI API, even when it is turned on for real reviews.",
    "Follow-up reviews. Only the first review of each change is run again.",
    "Changes whose first review was replaced by a follow-up of the same commit, as after a dispute. "
    "They are not picked as cases.",
    "The issue text, notes and list of other open issues are as they were when the cases were saved, "
    "not as they were when the job ran.",
    "Whether a new finding that was not in the old review is right. Only old findings found again are counted.",
    "Acceptance commands from triage are not run.",
    "Triage reads the commit the builder started from, which can be later than the one the first triage read.",
    "Later commits are unnamed in a checkout but their objects are still there, so a model with a shell "
    "could dig them out.",
    "The memory limit, the silence and start limits, provider breakers, daily token caps and pause. "
    "These tokens are not counted against any cap.",
    "Each case runs once per variant, so a difference may be chance.",
]


# ---------- cases ----------


def select(cfg, limit=LIMIT):
    """Merged jobs that a model reviewed, newest first."""
    r = Reader(cfg["home"])
    cases, taken = [], {}
    jobs = r.all(
        "SELECT job.*, repo.full_name, repo.default_branch FROM job JOIN repo ON repo.id=repo_id "
        "WHERE state='done' AND json_extract(ctx_json,'$.merge_sha') IS NOT NULL "
        "ORDER BY state_since DESC, job.id DESC"
    )
    for job in jobs:
        name = job["full_name"]
        if len(cases) >= limit:
            break
        if taken.get(name, 0) >= PER_REPO:
            continue
        first = first_review(r, job["id"])
        if not first:
            continue
        taken[name] = taken.get(name, 0) + 1
        # The engine keeps a model's paths as given, which can point into the job's old folder.
        findings = json.loads(first["findings_json"])
        for home in (Path(cfg["home"]), Path(cfg["home"]).resolve()):
            findings = relative(findings, home / "work" / f"job-{job['id']}")
        ctx = json.loads(job["ctx_json"])
        others = r.all(
            "SELECT issue_number, title FROM job WHERE repo_id=? AND id!=? AND state!='done' LIMIT 40",
            job["repo_id"],
            job["id"],
        )
        cases.append(
            {
                "job": job["id"],
                "repo": name,
                "default_branch": job["default_branch"],
                "issue_number": job["issue_number"],
                "title": job["title"],
                "body": job["body"],
                "notes": "\n".join(notes_of(ctx)),
                "others": others,
                "review_risk": worker_risk({"risk": job["risk"], "ctx": ctx}),
                "built_by": ctx.get("built_by"),
                "base_sha": job["base_sha"],
                "head": first["head_sha"],
                "review_base": first["base_sha"],
                "findings": findings,
            }
        )
    return cases


def first_review(r, job_id):
    """The first review of the job's current round of work, or None when it is not on file."""
    # A reopened issue reuses its job row, and the reviews of the earlier round stay.
    since = r.val(
        "SELECT coalesce(max(attempt_id),0) FROM event WHERE job_id=? AND kind='attempt_start' AND id<("
        "SELECT max(id) FROM event WHERE job_id=? AND kind='state' AND json_extract(data_json,'$.reason')=?)",
        job_id,
        job_id,
        REOPENED,
    )
    row = r.one(
        "SELECT * FROM review WHERE job_id=? AND attempt_id>? AND verdict!='error' ORDER BY attempt_id LIMIT 1",
        job_id,
        since,
    )
    if not row:
        return None
    # A follow-up of the same commit overwrites its row. An earlier answer the engine took shows that happened.
    earlier = r.all(
        "SELECT result_json FROM attempt WHERE job_id=? AND role='reviewer' AND state='succeeded' "
        "AND id>? AND id<?",
        job_id,
        since,
        row["attempt_id"],
    )
    for a in earlier:
        result = json.loads(a["result_json"] or "null")
        if result and not useless("reviewer", result):
            return None
    return row


def load_cases(path):
    """Cases saved by an earlier run. They are checked, since their values reach git."""
    try:
        cases = json.loads(Path(path).read_text())
        for c in cases:
            if not re.fullmatch(r"[\w-]+/[\w.-]+", c["repo"]):
                raise ValueError("repo")
            if not re.fullmatch(r"\w[\w./-]*", c["default_branch"]):
                raise ValueError("default_branch")
            for k in ("base_sha", "head", "review_base"):
                # A job can lack one; that case is skipped and named. Anything else is refused.
                if c[k] is not None and not SHA.fullmatch(c[k]):
                    raise ValueError(k)
            for k in ("job", "issue_number", "title", "body", "notes", "built_by"):
                c[k]
            for o in c["others"]:
                o["issue_number"], o["title"]
            if c["review_risk"] not in ("low", "normal", "high"):
                raise ValueError("review_risk")
            if not all(map(is_finding, c["findings"])):
                raise ValueError("findings")
    except (OSError, ValueError, TypeError, KeyError) as e:
        raise SystemExit(f"cannot use {path} as a cases file: {e!r}")
    return cases


def is_finding(f):
    """check_shape does not look inside a list, and the counting below needs these three."""
    return (
        isinstance(f, dict)
        and isinstance(f.get("file"), str)
        and isinstance(f.get("line"), int)
        and isinstance(f.get("priority"), str)
    )


def missing(cfg, case):
    """Why this case cannot be run from the local mirror, or None."""
    repo = Repo(cfg, None, case["repo"], case["default_branch"])
    for k in ("base_sha", "head", "review_base"):
        if not case[k]:
            return f"the job has no {k}"
        if not repo.has(case[k]):
            return f"{k} {case[k][:10]} is not in the local mirror"
    return None


# ---------- variants ----------


def enabled(cfg, provider):
    return cfg["providers"].get(provider, {}).get("enabled", True)


def variants(cfg, specs):
    """The current config first, then one variant for each --candidate."""
    out = [{"name": "baseline", "provider": None, "model": None, "prompts": None}]
    for n, spec in enumerate(specs, 1):
        v = dict(out[0], name=f"candidate-{n}")
        for part in spec.split(","):
            key, _, value = part.partition("=")
            if key not in ("provider", "model", "prompts") or not value:
                raise SystemExit(
                    f"--candidate takes provider=, model= and prompts=, not {part!r}"
                )
            v[key] = value
        if v["provider"] and v["provider"] not in PROVIDERS:
            raise SystemExit("a candidate's provider must be claude or codex")
        if v["provider"] and not enabled(cfg, v["provider"]):
            raise SystemExit(f"{v['provider']} is turned off in config.json")
        if v["model"] and not v["provider"]:
            raise SystemExit("a candidate with model= needs provider= too")
        if v["prompts"]:
            folder = Path(v["prompts"]).expanduser().resolve()
            for role in ROLES:
                if not (folder / f"{role}.md").is_file():
                    raise SystemExit(f"{folder} has no {role}.md")
            v["prompts"] = str(folder)
        out.append(v)
    return out


def provider_for(cfg, variant, role, case):
    """As the engine chooses when nothing is busy: the first preferred model, and for a review not the builder's."""
    if variant["provider"]:
        return variant["provider"]
    order = [p for p in cfg["prefer"] if p in PROVIDERS and enabled(cfg, p)]
    if not order:
        raise SystemExit("neither claude nor codex is in prefer and turned on")
    if role == "reviewer":
        order.sort(key=lambda p: p == case["built_by"])
    return order[0]


def plan(cfg, cases, chosen):
    """(runs, skipped cases)"""
    runs, skipped = [], []
    for case in cases:
        why = missing(cfg, case)
        if why:
            skipped.append({"case": label(case), "why": why})
            continue
        for variant in chosen:
            for role in ROLES:
                provider = provider_for(cfg, variant, role, case)
                # The engine triages a new or reopened job before anything can raise its risk from normal.
                risk = "normal" if role == "triage" else case["review_risk"]
                runs.append(
                    {
                        "n": len(runs) + 1,
                        "case": case,
                        "variant": variant,
                        "role": role,
                        "provider": provider,
                        "model": variant["model"]
                        or workers.model_for(cfg, provider, role, risk),
                        "high": risk == "high",
                    }
                )
    return runs, skipped


def label(case):
    return f"{case['repo']} #{case['issue_number'] or 'job ' + str(case['job'])}"


# ---------- one run ----------


def checkout(repo, dest, commit, tip):
    """The commit with tip as the default branch. A plain clone would also name the merge that solved the issue."""
    repo.checkout(dest, commit, BRANCH)

    def git(*args):
        return repo.git("-C", str(dest), *args)

    git("remote", "remove", "origin")
    for ref in git("for-each-ref", "--format=%(refname)").split():
        if ref != f"refs/heads/{BRANCH}":
            git("update-ref", "-d", ref)
    git("update-ref", f"refs/remotes/origin/{repo.default}", tip)
    shutil.rmtree(Path(dest) / ".git" / "logs", ignore_errors=True)


def prompt_for(run, repo):
    case, folder = run["case"], run["variant"]["prompts"] or prompts.DIR
    job = dict(case, full_name=case["repo"])
    if run["role"] == "triage":
        return triage_text(job, case["notes"], case["others"], folder)
    title, issue = quoted(job)
    fields = review_fields(job, title, issue, FIRST_REVIEW)
    return reviewer_text(fields, repo.diff(case["review_base"], case["head"]), folder)


def command(cfg, run, work, run_dir):
    role, model = run["role"], run["model"]
    assert role in workers.READ_ONLY
    if run["provider"] == "claude":
        session = workers.new_session()
        return workers.claude_cmd(cfg, role, model, session, False, work)
    return workers.codex_cmd(cfg, role, model, run_dir, None, False, high=run["high"])


def follow(cfg, run, p, run_dir, stop):
    """Read the run's events until it ends or passes a limit. Returns (stream, why it was stopped)."""
    cap, timeout = cfg["token_cap"][run["role"]], cfg["role_timeout"][run["role"]]
    st, offset, start = workers.Stream(run["provider"]), 0, time.monotonic()
    path, why = run_dir / "events.jsonl", None
    while True:
        ended = why is not None or p.poll() is not None
        if path.exists():
            with open(path, "rb") as f:
                f.seek(offset)
                chunk = f.read()
            cut = len(chunk) if ended else chunk.rfind(b"\n") + 1
            offset += cut
            st.feed(chunk[:cut].decode(errors="replace"), time.time())
        if ended:
            return st, why
        if stop.is_set():
            why = "stopped"
        elif time.monotonic() - start > timeout:
            why = "timeout"
        elif cap and st.input + st.output > cap:
            why = "budget"
        if why:
            workers.kill(p.pid)
        else:
            time.sleep(0.1)


def execute(cfg, run, out, stop):
    """One model run. Returns its row for the report; a failure is a row too."""
    case, role = run["case"], run["role"]
    row = {
        "variant": run["variant"]["name"],
        "case": label(case),
        "role": role,
        "provider": run["provider"],
        "model": run["model"],
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "minutes": 0.0,
        "error": None,
    }
    if stop.is_set():
        return dict(row, error="stopped")
    work, run_dir = out / "work" / str(run["n"]), out / "runs" / str(run["n"])
    start, p = time.monotonic(), None
    try:
        # Its own private folders: a daemon that starts meanwhile empties the ones beside the mirrors.
        repo = Repo(cfg, None, case["repo"], case["default_branch"], temps=out)
        if role == "triage":
            checkout(repo, work, case["base_sha"], case["base_sha"])
        else:
            checkout(repo, work, case["head"], case["review_base"])
        text = prompt_for(run, repo)
        cmd = command(cfg, run, work, run_dir)
        p = workers.spawn(cmd, work, run_dir, text, workers.clean_env(cfg))
        st, why = follow(cfg, run, p, run_dir, stop)
        row.update(
            input_tokens=st.input, cached_tokens=st.cached, output_tokens=st.output
        )
        result = None
        if why is None:
            why, result = outcome(role, st, run_dir)
        if why:
            row.update(error=why, detail=(st.failed or stderr(run_dir))[-600:])
        elif role == "triage":
            row.update(action=result["action"], risk=result["risk"], result=result)
        else:
            found = relative(result["findings"], work)
            old = blocking(case)
            row.update(
                verdict="changes" if blocking(result) else "pass",
                found_again=found_again(old, found),
                historical=len(old),
                findings=found,
                summary=result["summary"],
            )
    except Exception as e:  # one broken case must not lose what the others cost
        row.update(error="internal", detail=f"{type(e).__name__}: {e}"[:600])
    finally:
        if p:
            if p.poll() is None:
                workers.kill(p.pid)
            sweep(p.pid, run_dir)
        shutil.rmtree(work, ignore_errors=True)
    row["minutes"] = round((time.monotonic() - start) / 60, 2)
    return row


def stderr(run_dir):
    path = run_dir / "stderr.txt"
    return path.read_text(errors="replace")[-4000:] if path.exists() else ""


def outcome(role, st, run_dir):
    """(error, result) of a run that ended by itself, judged as the engine judges it."""
    try:
        code = int((run_dir / "exit").read_text().strip() or 1)
    except OSError:
        return "lost", None
    state, error = workers.classify(st, code, stderr(run_dir))
    if state != "succeeded":
        return error, None
    shape = json.loads(workers.schema(role).read_text())
    if not workers.check_shape(st.result, shape):
        return "bad_output", None
    if role == "reviewer" and not all(map(is_finding, st.result["findings"])):
        return "bad_output", None
    if why := useless(role, st.result):
        st.failed = why  # the report's detail
        return "bad_output", None
    return None, st.result


def relative(findings, work):
    """Findings with paths from the repository root, which is how two runs can be compared."""
    root = f"{work}/"
    return [
        dict(f, file=f["file"].removeprefix(root).removeprefix("./")) for f in findings
    ]


def found_again(old, new):
    """How many old blocking findings have a new blocking one in the same file within NEAR lines."""
    new = blocking({"findings": new})
    return sum(
        any(
            f["file"].removeprefix("./") == g["file"]
            and abs(f["line"] - g["line"]) <= NEAR
            for g in new
        )
        for f in old
    )


# ---------- report ----------


def totals(chosen, rows):
    out = []
    for v in chosen:
        mine = [r for r in rows if r["variant"] == v["name"]]
        reviews = [r for r in mine if "found_again" in r]
        tokens = ("input_tokens", "cached_tokens", "output_tokens")
        out.append(
            {
                "variant": v["name"],
                "runs": len(mine),
                "failed": sum(bool(r["error"]) for r in mine),
                **{k: sum(r[k] for r in mine) for k in tokens},
                "minutes": round(sum(r["minutes"] for r in mine), 2),
                # Only reviews that gave a verdict, so a failed run does not look like a missed finding.
                "found_again": sum(r["found_again"] for r in reviews),
                "historical": sum(r["historical"] for r in reviews),
            }
        )
    return out


def said(r):
    if r["error"]:
        return f"failed: {r['error']}"
    if r["role"] == "triage":
        return f"{r['action']}, {r['risk']} risk"
    return f"{r['verdict']}, found {r['found_again']} of {r['historical']}"


def why(r):
    """The first line of what a failed run said, if it said anything."""
    lines = (x.strip() for x in r.get("detail", "").splitlines())
    line = next((x for x in lines if x), "")
    return f"{r['error']}. {line[:200]}" if line else r["error"]


def markdown(data):
    lines = [f"# Replay {data['stamp']}", ""]
    for v in data["variants"]:
        changes = ", ".join(
            f"{k} {v[k]}" for k in ("provider", "model", "prompts") if v[k]
        )
        lines.append(f"- {v['name']}: {changes or 'the current config'}")
    lines += [
        "",
        "## Totals",
        "",
        "Tokens in include cached ones. Minutes are summed over runs. An old blocking finding counts as found "
        f"again when a new blocking finding is in the same file within {NEAR} lines.",
        "",
        "| Variant | Runs | Failed | Tokens in | Cached | Out | Minutes | Old blocking findings found again |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for t in data["totals"]:
        lines.append(
            f"| {t['variant']} | {t['runs']} | {t['failed']} | {t['input_tokens']:,} | {t['cached_tokens']:,} | "
            f"{t['output_tokens']:,} | {t['minutes']} | {t['found_again']} of {t['historical']} |"
        )
    lines += [
        "",
        "## Runs",
        "",
        "| Case | Variant | Role | Model | Tokens in | Cached | Out | Minutes | Result |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in data["runs"]:
        lines.append(
            f"| {r['case']} | {r['variant']} | {r['role']} | {r['model']} | {r['input_tokens']:,} | "
            f"{r['cached_tokens']:,} | {r['output_tokens']:,} | {r['minutes']} | {said(r)} |"
        )
    skipped = [f"- {s['case']}: {s['why']}" for s in data["skipped"]]
    failed = [
        f"- {r['case']}, {r['variant']}, {r['role']}: {why(r)}"
        for r in data["runs"]
        if r["error"]
    ]
    lines += ["", "## Skipped cases", "", *(skipped or ["None."])]
    lines += ["", "## Failed runs", "", *(failed or ["None."])]
    lines += ["", "## Not covered", "", *(f"- {x}" for x in data["not_covered"])]
    return "\n".join(lines) + "\n"


def new_folder(home):
    root = Path(home).resolve() / "replay"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp, n = time.strftime("%Y%m%d-%H%M%S"), 1
    while True:
        out = root / (stamp if n == 1 else f"{stamp}-{n}")
        try:
            out.mkdir(mode=0o700)
            return out
        except FileExistsError:
            n += 1


def run_all(cfg, runs, out):
    """(rows in plan order, whether it was interrupted)"""
    stop, stopped = threading.Event(), False
    with ThreadPoolExecutor(PARALLEL) as pool:
        jobs = [pool.submit(execute, cfg, run, out, stop) for run in runs]
        try:
            wait(jobs)
        except KeyboardInterrupt:
            # The workers are in process groups of their own, so they only end when told to.
            stop.set()
            stopped = True
            wait(jobs)
    return [j.result() for j in jobs], stopped


def main(cfg, cases_file=None, candidates=(), limit=LIMIT, yes=False):
    chosen = variants(cfg, candidates)
    if cases_file:
        cases = load_cases(cases_file)
    else:
        if not (Path(cfg["home"]) / "state" / "foreman.db").exists():
            raise SystemExit(f"there is no database in {cfg['home']}")
        cases = select(cfg, limit)
    runs, skipped = plan(cfg, cases, chosen)
    for case in cases:
        print(label(case))
    for s in skipped:
        print(f"Skipped {s['case']}: {s['why']}")
    for v in chosen:
        used = sorted(
            {
                f"{r['role']} {r['provider']} {r['model']}"
                for r in runs
                if r["variant"] is v
            }
        )
        print(f"{v['name']}: {'; '.join(used) or 'no runs'}")
    caps = ", ".join(f"{r} {cfg['token_cap'][r]:,}" for r in ROLES)
    print(
        f"{len(runs)} model runs on {len(cases) - len(skipped)} cases, {PARALLEL} at a time. "
        f"Token cap per run: {caps}."
    )
    if not yes:
        print(
            "Nothing was started. Add --yes to start these runs; they spend real tokens."
        )
        return 0
    out = new_folder(cfg["home"])
    write_private(out / "cases.json", json.dumps(cases, indent=1))
    print(f"Starting {len(runs)} model runs in {out}", flush=True)
    rows, stopped = run_all(cfg, runs, out)
    shutil.rmtree(out / "work", ignore_errors=True)
    data = masked(
        {
            "stamp": out.name,
            "variants": chosen,
            "totals": totals(chosen, rows),
            "runs": rows,
            "skipped": skipped,
            "not_covered": NOT_COVERED,
        }
    )
    write_private(out / "report.json", json.dumps(data, indent=1))
    write_private(out / "report.md", markdown(data))
    failed = sum(bool(r["error"]) for r in rows)
    print(
        ("Stopped. " if stopped else "")
        + f"{len(rows) - failed} runs done, {failed} failed. Report: {out / 'report.md'}"
    )
    return 1 if stopped else 0
