"""The page and its API. It reads the database and drops commands in the inbox; it never writes state itself."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import asked, budgets, config, inbox, policy, rollout
from .store import connect

UI = Path(__file__).resolve().parent.parent / "ui"
STREAMS = 8  # open live connections at once
CODE_LIFE = 300
SESSION_LIFE = 90 * 86400
COOKIE = "foreman_session"
SESSIONS_LOCK = threading.Lock()
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}


class Reader:
    """Store's read methods over a read-only connection."""

    def __init__(self, home):
        self.home = Path(home)
        self.db = connect(self.home / "state" / "foreman.db", readonly=True)

    def all(self, sql, *a):
        return [dict(r) for r in self.db.execute(sql, a)]

    def one(self, sql, *a):
        r = self.db.execute(sql, a).fetchone()
        return dict(r) if r else None

    def val(self, sql, *a):
        r = self.db.execute(sql, a).fetchone()
        return r[0] if r else None

    def meta(self, k):
        return self.val("SELECT v FROM meta WHERE k=?", k)

    def now(self):
        return int(time.time())


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


# ---------- sign-in ----------
# Workers can reach localhost and can forge headers, so who may use the page is proved by something they cannot read:
# a one-time code kept in the state folder, traded for a cookie. These two paths are all the web process writes there.


def codes_dir(home):
    path = Path(home) / "state" / "web-codes"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def new_code(home):
    code = secrets.token_urlsafe(32)
    write_private(codes_dir(home) / secrets.token_hex(8), code)
    return code


def use_code(home, code):
    """True once for a code that is still fresh."""
    for path in codes_dir(home).iterdir():
        try:
            if time.time() - path.stat().st_mtime > CODE_LIFE:
                path.unlink()
            elif hmac.compare_digest(path.read_text().encode(), code.encode()):
                path.unlink()  # raises if another request took it first
                return True
        except OSError:
            continue
    return False


def digest(session):
    return hashlib.sha256(session.encode()).hexdigest()


def sessions(home):
    """Hash of each live session and when it ends."""
    found = load_json(Path(home) / "state" / "web-sessions.json")
    if not isinstance(found, dict):
        return {}
    return {k: v for k, v in found.items() if v > time.time()}


def new_session(home):
    session = secrets.token_urlsafe(32)
    with SESSIONS_LOCK:
        live = sessions(home)
        live[digest(session)] = int(time.time()) + SESSION_LIFE
        tmp = codes_dir(home) / f".{secrets.token_hex(8)}"
        write_private(tmp, json.dumps(live))
        os.replace(tmp, Path(home) / "state" / "web-sessions.json")
    return session


def masked(value):
    """The same data with secrets hidden in every string."""
    if isinstance(value, str):
        return policy_clean(value)
    if isinstance(value, list):
        return [masked(x) for x in value]
    if isinstance(value, dict):
        return {masked(k): masked(v) for k, v in value.items()}
    return value


sentence = policy.sentence


def ask_next(r, category, repo_id, facts_json=None):
    """The sentences behind "ask me about these next time"."""
    return {
        "category": category,
        "repo": sentence(r, category, repo_id, "ask", facts_json) if repo_id else None,
        "all": sentence(r, category, None, "ask", facts_json),
    }


def offer_ask(r, decisions):
    """Adds the offer to each decision Foreman made itself."""
    for d in decisions:
        facts, repo_id = d.pop("facts_json"), d.pop("repo_id")
        if d["decided_by"] == "decider":
            d["ask_next"] = ask_next(r, d["category"], repo_id, facts)
    return decisions


def state(cfg):
    r = Reader(cfg["home"])
    try:
        now = r.now()
        snap = load_json(r.home / "state" / "snapshot.json") or {"repos": [], "at": 0}
        jobs = r.all(
            "SELECT job.id, issue_number, pr_number, title, job.state, state_since, wait_reason, wake_at, job.risk, job.priority, "
            "fix_rounds, goal_id, full_name repo, repo.enabled, json_extract(ctx_json,'$.pending') pending, "
            "json_extract(ctx_json,'$.diagnosis') diagnosis FROM job JOIN repo ON repo.id=repo_id WHERE job.state!='done' ORDER BY job.id"
        )
        live = {
            a["job_id"]: a
            for a in r.all(
                "SELECT id, job_id, role, provider, model, state, started_at, last_event_at, input_tokens, "
                "output_tokens FROM attempt WHERE state IN ('starting','running') AND job_id IS NOT NULL"
            )
        }
        why = {
            m["k"][4:]: m["v"]
            for m in r.all("SELECT k,v FROM meta WHERE k LIKE 'why:%'")
        }
        for j in jobs:
            j["attempt"] = live.get(j["id"])
            j["why"] = (
                j["wait_reason"]
                if j["state"] in ("waiting", "parked", "needs_decision")
                else why.get(str(j["id"]))
            )
        merged = r.all(
            "SELECT event.at, job_id, title, job.pr_number, full_name repo FROM event JOIN job ON job.id=job_id JOIN repo ON "
            "repo.id=job.repo_id WHERE kind='merged' ORDER BY event.id DESC LIMIT 20"
        )
        by_name = {x["full_name"]: x for x in r.all("SELECT * FROM repo")}
        repos = []
        for x in snap["repos"]:
            row = by_name.get(x["full_name"], {})
            repos.append(
                {
                    "name": x["full_name"],
                    "private": x["private"],
                    "main_ci": x["main_ci"],
                    "issues": x["issue_count"],
                    "prs": x["pr_count"],
                    "pr_list": x["prs"],
                    "enabled": row.get("enabled", 0),
                    "paused": row.get("paused"),
                    "risk": row.get("risk", "normal"),
                    "last_merge": r.val(
                        "SELECT max(event.at) FROM event JOIN job ON job.id=job_id WHERE kind='merged' AND repo_id=?",
                        row.get("id"),
                    ),
                }
            )
        qs = r.all(
            "SELECT decision.*, full_name repo, job.issue_number, job.pr_number, job.state job_state FROM decision LEFT JOIN job ON "
            "job.id=job_id LEFT JOIN repo ON repo.id=decision.repo_id WHERE answer IS NULL ORDER BY decision.id"
        )

        questions = [
            {
                "id": q["id"],
                "job": q["job_id"],
                "repo": q["repo"],
                "issue": q["issue_number"],
                "pr": q["pr_number"],
                "question": q["question"],
                "options": [o["label"] for o in json.loads(q["options_json"])],
                "recommended": q["recommended"],
                "category": q["category"],
                "category_text": policy.CATEGORIES.get(q["category"], q["category"]),
                # The exact sentence "next time" would save: a worker may have picked the category.
                "rule_repo": sentence(
                    r, q["category"], q["repo_id"], "decide", q["facts_json"]
                )
                if q["repo_id"]
                else None,
                "rule_all": sentence(r, q["category"], None, "decide", q["facts_json"]),
                "why": "Asked because it involves "
                + policy.CATEGORIES.get(q["category"], "a choice"),
                "guarded": q["category"] in policy.GUARDED,
                "asked_at": q["asked_at"],
                "delivered": bool(q["delivered_at"]),
            }
            for q in qs
            if (not q["job_id"] and not asked.with_decider(q))
            or q["job_state"] == "needs_decision"
        ]
        decided = r.all(
            "SELECT decision.id, question, answer, decided_by, reason, answered_at, rule_id, category, facts_json, repo_id, "
            "full_name repo FROM decision LEFT JOIN "
            "repo ON repo.id=repo_id WHERE answer IS NOT NULL ORDER BY answered_at DESC LIMIT 30"
        )
        midnight = now - now % 86400
        providers = r.all("SELECT * FROM provider")
        for p in providers:
            p["used"] = r.val(
                "SELECT coalesce(sum(input_tokens+output_tokens),0) FROM attempt WHERE provider=? AND started_at>=?",
                p["name"],
                midnight,
            )
            p["running"] = r.val(
                "SELECT count(*) FROM attempt WHERE provider=? AND state IN ('starting','running')",
                p["name"],
            )
        for p in providers:
            if p["name"] == budgets.API:
                p["spent_usd"] = budgets.spent(r, cfg)
                p["cap_usd"] = cfg["providers"][budgets.API]["cap_usd"]
        usage = r.all(
            "SELECT started_at/86400*86400 day, provider, role, full_name repo, sum(input_tokens+output_tokens) tokens, "
            "sum(cached_tokens) cached, count(*) runs FROM attempt LEFT JOIN job ON job.id=job_id LEFT JOIN repo ON repo.id=job.repo_id "
            "WHERE provider!='local' AND started_at>? GROUP BY 1,2,3,4",
            now - 14 * 86400,
        )
        rules = [
            {**x, "text": policy.describe(r, x)}
            for x in r.all(
                "SELECT * FROM policy_rule WHERE state!='removed' ORDER BY id DESC"
            )
        ]
        goals = r.all(
            "SELECT goal.id, prompt, goal.state, result, rounds, created_at, full_name repo, (SELECT count(*) FROM job WHERE "
            "goal_id=goal.id) jobs, (SELECT count(*) FROM job WHERE goal_id=goal.id AND state='done') done FROM goal JOIN repo ON "
            "repo.id=repo_id ORDER BY goal.id DESC LIMIT 50"
        )

        failures = r.all(
            "SELECT attempt.id, job_id, role, provider, attempt.state, error_class, ended_at at, title, full_name repo FROM attempt "
            "JOIN job ON job.id=job_id JOIN repo ON repo.id=job.repo_id WHERE attempt.state IN ('failed','killed','lost') "
            "ORDER BY attempt.id DESC LIMIT 40"
        )

        class E:
            s = r

        n = rollout.stage(r)
        health = {
            "last_tick": int(r.meta("last_tick") or 0),
            "last_sync": int(r.meta("last_sync") or 0),
            "sync_seconds": cfg["sync_seconds"],
            "github_error": r.meta("github_error"),
            "github_remaining": snap.get("remaining"),
            "last_backup": int(r.meta("last_backup") or 0),
            "watch": load_json(r.home / "state" / "watch.json"),
            "undelivered": r.val(
                "SELECT count(*) FROM outbox WHERE confirmed_at IS NULL"
            ),
            "errors": r.all(
                "SELECT at, kind, data_json FROM event WHERE kind IN ('step_error','loop_error','github_error','outbox_error',"
                "'late','security','gap','stuck_folder') ORDER BY id DESC LIMIT 30"
            ),
        }
        return {
            "now": now,
            "paused": r.meta("paused") or "",
            "standby": r.meta("standby") or "",
            "stage": {"n": n, "name": rollout.NAMES[n], "checks": rollout.gate(E)},
            "jobs": jobs,
            "merged": merged,
            "failures": failures,
            "repos": repos,
            "questions": questions,
            "decided": offer_ask(r, decided),
            "providers": providers,
            "usage": usage,
            "rules": rules,
            "goals": goals,
            "health": health,
            "categories": policy.CATEGORIES,
        }
    finally:
        r.db.close()


def job_detail(cfg, jid):
    r = Reader(cfg["home"])
    try:
        j = r.one(
            "SELECT job.*, full_name repo FROM job JOIN repo ON repo.id=repo_id WHERE job.id=?",
            jid,
        )
        if not j:
            return None
        c = json.loads(j.pop("ctx_json"))
        j["acceptance"] = json.loads(j.pop("acceptance_json"))
        j["files"] = json.loads(j.pop("files_json"))
        j["plan"], j["summary"], j["diagnosis"] = (
            c.get("plan"),
            c.get("summary"),
            c.get("diagnosis"),
        )
        j["facts"] = c.get("facts")
        j["attempts"] = r.all(
            "SELECT id, role, provider, model, state, error_class, started_at, ended_at, input_tokens, cached_tokens, "
            "output_tokens, result_json FROM attempt WHERE job_id=? ORDER BY id DESC",
            jid,
        )
        j["events"] = r.all(
            "SELECT at, kind, data_json FROM event WHERE job_id=? ORDER BY id DESC LIMIT 100",
            jid,
        )
        j["reviews"] = r.all(
            "SELECT head_sha, verdict, findings_json FROM review WHERE job_id=?", jid
        )
        j["decisions"] = offer_ask(
            r,
            r.all(
                "SELECT id, question, answer, decided_by, reason, category, facts_json, repo_id FROM decision "
                "WHERE job_id=? ORDER BY id DESC",
                jid,
            ),
        )
        # A merged job: one offer for each category its change was found to touch.
        found = (c.get("facts") or {}).get("categories") or []
        j["ask_next"] = [
            ask_next(r, x, j["repo_id"])
            for x in found
            if c.get("merge_sha") and x in policy.CATEGORIES
        ]
        return j
    finally:
        r.db.close()


def log_tail(cfg, aid):
    """Readable lines from a run's event file."""
    path = Path(cfg["home"]) / "runs" / str(aid) / "events.jsonl"
    if not path.exists():
        return ""
    with open(path, "rb") as f:
        f.seek(max(0, path.stat().st_size - 400_000))
        text = f.read().decode(errors="replace")
    out = []
    for line in text.split("\n"):
        try:
            out.extend(readable(json.loads(line)))
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            continue  # worker output is untrusted; skip a line of an unexpected shape
    return "\n".join(out[-200:])


def readable(e):
    """The lines to show for one event. Secrets are hidden before a line is cut short."""
    if e.get("type") == "assistant":
        for c in (e.get("message") or {}).get("content") or []:
            if c.get("type") == "text":
                yield policy_clean(c["text"])
            elif c.get("type") == "tool_use":
                call = policy_clean(json.dumps(c.get("input")))[:300]
                yield f"[{c.get('name')}] {call}"
    elif e.get("type") == "item.completed":
        i = e.get("item") or {}
        if i.get("text"):
            yield policy_clean(i["text"])
        else:
            command = policy_clean(str(i.get("command") or ""))
            yield f"[{i.get('type')}] {command}"[:300]
    elif e.get("type") == "command":
        yield policy_clean(f"exit {e['code']}: {e['command']}")
    elif e.get("type") == "verify_result" and e["results"]:
        yield policy_clean(e["results"][-1]["tail"])


def policy_clean(text):
    for _, rx in policy.SECRET:
        text = rx.sub("[hidden]", text)
    return text


def make_handler(cfg, token):
    port = cfg["web_port"]
    local = {f"127.0.0.1:{port}", f"localhost:{port}"}
    hosts = local | {h.lower() for h in cfg.get("web_hosts", [])}
    streams = threading.BoundedSemaphore(STREAMS)

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30  # a client that stops talking does not keep a thread

        def log_message(self, *a):
            pass

        def out(self, code, body, kind="application/json", **headers):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )
            for k, v in headers.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            self.wfile.write(data)

        def reach(self):
            """The caller's name when they came by an allowed route. It does not prove who they are; the cookie does."""
            host = self.headers.get("Host", "").lower()
            if host not in hosts:
                return None
            login = self.headers.get("Tailscale-User-Login")
            if host in local:
                proxied = login or self.headers.get("X-Forwarded-For")
                return None if proxied else "owner"
            return login if login in cfg["owner_ids"]["tailscale"] else None

        def signed_in(self):
            jar = self.headers.get("Cookie", "")
            live = sessions(cfg["home"])
            return any(
                part.strip().startswith(COOKIE + "=")
                and digest(part.strip()[len(COOKIE) + 1 :]) in live
                for part in jar.split(";")
            )

        def same_origin(self):
            host = self.headers.get("Host", "").lower()
            origin = self.headers.get("Origin", "").lower()
            return origin in (f"http://{host}", f"https://{host}")

        def do_GET(self):
            if not self.reach():
                return self.out(403, {"error": "This page is only for its owner."})
            path = self.path.split("?")[0]
            site = self.headers.get("Sec-Fetch-Site", "same-origin")
            if path.startswith("/api/") and site not in ("same-origin", "none"):
                return self.out(403, {"error": "This request came from another site."})
            if path.startswith("/api/") and not self.signed_in():
                return self.out(401, {"error": "Not signed in."})
            try:
                if path == "/api/state":
                    return self.out(200, state(cfg))
                m = re.fullmatch(r"/api/job/(\d+)", path)
                if m:
                    j = job_detail(cfg, int(m[1]))
                    return (
                        self.out(200, masked(j))
                        if j
                        else self.out(404, {"error": "no such job"})
                    )
                m = re.fullmatch(r"/api/log/(\d+)", path)
                if m:
                    return self.out(200, {"text": log_tail(cfg, int(m[1]))})
                if path == "/api/token":
                    return self.out(200, {"token": token})
                if path == "/api/events":
                    return self.stream()
            except Exception as x:
                return self.out(503, {"error": f"{type(x).__name__}: {x}"})
            # The page itself holds no data, so it loads before sign-in.
            name = "index.html" if path in ("/", "/login") else path.lstrip("/")
            try:
                f = (UI / name).resolve()
                if not f.is_relative_to(UI) or f.suffix not in TYPES:
                    raise OSError("outside the page folder")
                data = f.read_bytes()
            except (OSError, ValueError):
                return self.out(404, {"error": "not found"})
            return self.out(200, data, TYPES[f.suffix])

        def stream(self):
            """Tells the page when something changed. The page then reads /api/state."""
            if not streams.acquire(blocking=False):
                self.close_connection = True
                return self.out(503, {"error": "too many open pages"})
            try:
                # Opened before the headers, so a missing database is a plain 503.
                r = Reader(cfg["home"])
                try:
                    self.watch(r)
                finally:
                    r.db.close()
            finally:
                streams.release()

        def watch(self, r):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            last, end = None, time.time() + 600
            try:
                while time.time() < end:
                    try:
                        seen = (
                            r.val("SELECT max(id) FROM event"),
                            r.val("SELECT sum(input_tokens)+count(*) FROM attempt"),
                            r.meta("last_sync"),
                        )
                    except sqlite3.Error:
                        seen = last  # busy for a moment; the page shows its own errors
                    self.wfile.write(
                        b"data: changed\n\n" if seen != last else b": ok\n\n"
                    )
                    self.wfile.flush()
                    last = seen
                    time.sleep(2)
            except OSError:
                pass  # the page went away

        def refuse(self, code, text):
            self.close_connection = True  # the request body was not read
            return self.out(code, {"ok": False, "text": text})

        def body(self, limit):
            n = int(self.headers.get("Content-Length", 0))
            if not 0 <= n <= limit:
                raise ValueError("too large")
            return json.loads(self.rfile.read(n))

        def login(self):
            """Trades a one-time code for a session cookie."""
            if not self.reach() or not self.same_origin():
                return self.refuse(403, "This request was refused.")
            try:
                code = self.body(1000)["code"]
                if not isinstance(code, str) or not use_code(cfg["home"], code):
                    return self.out(
                        401, {"ok": False, "text": "That link was used or has expired."}
                    )
                cookie = f"{COOKIE}={new_session(cfg['home'])}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_LIFE}"
            except (ValueError, KeyError, TypeError) as x:
                return self.refuse(400, str(x))
            except OSError as x:
                return self.out(503, {"ok": False, "text": f"Could not sign in: {x}"})
            if self.headers.get("Host", "").lower() not in local:
                cookie += "; Secure"  # Tailscale serves https; plain localhost cannot
            return self.out(200, {"ok": True}, Set_Cookie=cookie)

        def do_POST(self):
            if self.path == "/api/login":
                return self.login()
            who = self.reach()
            sent = self.headers.get("X-Foreman-Token", "")
            if (
                not who
                or not self.signed_in()
                or not self.same_origin()
                or not hmac.compare_digest(sent.encode(), token.encode())
            ):
                return self.refuse(403, "This request was refused.")
            try:
                m = self.body(2_000_000)
                args = m.get("args", {})
                if (
                    self.path != "/api/command"
                    or m["cmd"] not in inbox.HANDLERS
                    or not isinstance(args, dict)
                    or {"home", "cmd", "by", "via"} & set(args)
                ):
                    raise ValueError("unknown command")
            except (ValueError, KeyError, TypeError, AttributeError) as x:
                return self.refuse(400, str(x))
            try:
                via = "local" if who == "owner" else "tailscale"
                cid = inbox.put(cfg["home"], m["cmd"], who, via, **args)
                return self.out(200, inbox.reply(cfg["home"], cid, wait=15))
            except (OSError, ValueError) as x:
                return self.out(503, {"ok": False, "text": f"Could not save that: {x}"})

    return H


def main(home=None):
    cfg = config.load(home)
    path = Path(cfg["home"]) / "state" / "foreman.db"
    while not path.exists():
        time.sleep(1)
    server = ThreadingHTTPServer(
        ("127.0.0.1", cfg["web_port"]), make_handler(cfg, secrets.token_urlsafe(32))
    )
    server.daemon_threads = True
    server.serve_forever()
