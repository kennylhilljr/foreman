"""The database. Only foremand writes it; every state change is one transaction with its event row."""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

LIVE = ("starting", "running")
ACTIVE = ("building", "verifying", "reviewing", "fixing", "merging")
WORK = ("ready",) + ACTIVE
MOVES = {
    "ready": {"building", "waiting", "needs_decision", "parked", "done"},
    "building": {
        "ready",
        "verifying",
        "fixing",
        "waiting",
        "needs_decision",
        "parked",
        "done",
    },
    "verifying": {
        "reviewing",
        "fixing",
        "merging",
        "waiting",
        "needs_decision",
        "parked",
        "done",
    },
    "reviewing": {
        "merging",
        "fixing",
        "verifying",
        "waiting",
        "needs_decision",
        "parked",
        "done",
    },
    "fixing": {"verifying", "building", "waiting", "needs_decision", "parked", "done"},
    "merging": {"done", "verifying", "fixing", "waiting", "needs_decision", "parked"},
    "waiting": set(WORK) | {"parked", "done", "needs_decision"},
    "needs_decision": set(WORK) | {"waiting", "parked", "done"},
    "parked": {"ready", "fixing", "building", "verifying", "done"},
    "done": {"ready"},
}


class BadMove(Exception):
    pass


def connect(path, readonly=False):
    if readonly:
        db = sqlite3.connect(
            f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False
        )
    else:
        db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


class Store:
    def __init__(self, path, clock=time.time):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = connect(path)
        self.clock = clock
        self.depth = 0
        self.last_run = 0  # the highest attempt number that has a run folder
        self.db.executescript((Path(__file__).parent / "schema.sql").read_text())

    def now(self):
        return int(self.clock())

    @contextmanager
    def tx(self):
        if self.depth == 0:
            self.db.execute("BEGIN IMMEDIATE")
        self.depth += 1
        try:
            yield
        except BaseException:
            self.depth -= 1
            if self.depth == 0:
                self.db.execute("ROLLBACK")
            raise
        self.depth -= 1
        if self.depth == 0:
            self.db.execute("COMMIT")

    def all(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql, *args):
        r = self.db.execute(sql, args).fetchone()
        return dict(r) if r else None

    def val(self, sql, *args):
        r = self.db.execute(sql, args).fetchone()
        return r[0] if r else None

    def insert(self, table, **kw):
        if table == "job" and "id" not in kw:
            # A dropped job's id is never given out again: messages already sent are remembered by it.
            used = self.val(
                "SELECT max(n) FROM (SELECT max(id) n FROM job UNION ALL SELECT max(job_id) FROM event)"
            )
            kw["id"] = (used or 0) + 1
        cols = ",".join(kw)
        cur = self.db.execute(
            f"INSERT INTO {table} ({cols}) VALUES ({','.join('?' * len(kw))})",
            tuple(kw.values()),
        )
        return cur.lastrowid

    def update(self, table, row_id, **kw):
        self.db.execute(
            f"UPDATE {table} SET {','.join(k + '=?' for k in kw)} WHERE id=?",
            (*kw.values(), row_id),
        )

    def meta(self, key, value=None):
        if value is None:
            return self.val("SELECT v FROM meta WHERE k=?", key)
        self.db.execute(
            "INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, str(value)),
        )
        return value

    def event(self, kind, job_id=None, attempt_id=None, **data):
        return self.insert(
            "event",
            at=self.now(),
            job_id=job_id,
            attempt_id=attempt_id,
            kind=kind,
            data_json=json.dumps(data),
        )

    # ---------- jobs ----------

    def job(self, job_id):
        j = self.one(
            "SELECT job.*, repo.full_name, repo.default_branch, repo.enabled, repo.paused FROM job "
            "JOIN repo ON repo.id=job.repo_id WHERE job.id=?",
            job_id,
        )
        if j:
            j["ctx"] = json.loads(j["ctx_json"])
            j["acceptance"] = json.loads(j["acceptance_json"])
            j["files"] = json.loads(j["files_json"])
        return j

    def set_ctx(self, job_id, **changes):
        """Merge keys into the job's context; None removes a key."""
        with self.tx():
            ctx = json.loads(self.val("SELECT ctx_json FROM job WHERE id=?", job_id))
            for k, v in changes.items():
                if v is None:
                    ctx.pop(k, None)
                else:
                    ctx[k] = v
            self.update("job", job_id, ctx_json=json.dumps(ctx))
        return ctx

    def move(self, job_id, state, reason="", wake_at=None):
        """The only way a job changes state."""
        with self.tx():
            old = self.val("SELECT state FROM job WHERE id=?", job_id)
            if state == old:
                return
            if state not in MOVES[old]:
                raise BadMove(f"job {job_id}: {old} -> {state} is not allowed")
            if state == "waiting":
                if not wake_at:
                    raise BadMove(f"job {job_id}: waiting needs a wake time")
                if old != "needs_decision":
                    self.set_ctx(job_id, resume_state=old)
            if state == "needs_decision":
                if not self.val(
                    "SELECT 1 FROM decision WHERE job_id=? AND answer IS NULL", job_id
                ):
                    raise BadMove(
                        f"job {job_id}: needs_decision needs an open question"
                    )
                # A waiting job already records where it was before it started to wait.
                if old != "waiting":
                    self.set_ctx(job_id, resume_state=old)
            self.update(
                "job",
                job_id,
                state=state,
                state_since=self.now(),
                wait_reason=reason or None,
                wake_at=wake_at if state == "waiting" else None,
            )
            self.event(
                "state", job_id, old=old, new=state, reason=reason, wake_at=wake_at
            )

    # ---------- attempts ----------

    def start_attempt(
        self, role, provider, model, host, lease, job_id=None, goal_id=None
    ):
        with self.tx():
            key, value = ("job_id", job_id) if job_id else ("goal_id", goal_id)
            fence = (
                self.val(f"SELECT max(fence) FROM attempt WHERE {key}=?", value) or 0
            ) + 1
            # A restored database counts from an older number, and a used run folder would end the new worker at once.
            last = self.val("SELECT max(id) FROM attempt") or 0
            aid = self.insert(
                "attempt",
                id=max(last, self.last_run) + 1,
                job_id=job_id,
                goal_id=goal_id,
                role=role,
                provider=provider,
                model=model,
                host=host,
                state="starting",
                fence=fence,
                lease_until=self.now() + lease,
                started_at=self.now(),
            )
            self.event(
                "attempt_start",
                job_id,
                aid,
                role=role,
                provider=provider,
                model=model,
                fence=fence,
            )
        return aid, fence

    def restart_clocks(self, repo_id=None):
        """Time in which a job could not run counts against no limit. Without a repository, this covers every job."""
        self.db.execute(
            f"UPDATE job SET state_since=? WHERE state IN ({','.join('?' * len(WORK))}) AND (? IS NULL OR repo_id=?)",
            (self.now(), *WORK, repo_id, repo_id),
        )

    def finish_attempt(self, attempt_id, fence, state, error_class=None, result=None):
        """False when the result is stale: the attempt already ended, or a newer one exists."""
        with self.tx():
            a = self.one("SELECT * FROM attempt WHERE id=?", attempt_id)
            if a["state"] not in LIVE or a["fence"] != fence:
                self.event("stale_result", a["job_id"], attempt_id, fence=fence)
                return False
            self.update(
                "attempt",
                attempt_id,
                state=state,
                error_class=error_class,
                ended_at=self.now(),
                result_json=json.dumps(result) if result is not None else None,
            )
            self.event(
                "attempt_end",
                a["job_id"],
                attempt_id,
                role=a["role"],
                state=state,
                error_class=error_class,
            )
        return True

    # ---------- questions ----------

    def ask(
        self,
        question,
        options,
        recommended,
        category,
        facts,
        job_id=None,
        goal_id=None,
        repo_id=None,
    ):
        """Options are [{"label", "action", "detail"}]; the recommended label goes first."""
        with self.tx():
            if job_id:
                open_id = self.val(
                    "SELECT id FROM decision WHERE job_id=? AND answer IS NULL", job_id
                )
                if open_id:
                    return open_id
                repo_id = self.val("SELECT repo_id FROM job WHERE id=?", job_id)
            options = sorted(options, key=lambda o: o["label"] != recommended)
            did = self.insert(
                "decision",
                job_id=job_id,
                goal_id=goal_id,
                repo_id=repo_id,
                category=category,
                facts_json=json.dumps(facts),
                question=question,
                options_json=json.dumps(options),
                recommended=recommended,
                asked_at=self.now(),
            )
            self.event("question", job_id, decision=did, category=category)
        return did

    def send(self, idem_key, target, **payload):
        """Queue one outside message or write. The key makes a repeat a no-op."""
        self.db.execute(
            "INSERT OR IGNORE INTO outbox(idem_key,target,payload_json,next_try_at) VALUES(?,?,?,?)",
            (idem_key, target, json.dumps(payload), self.now()),
        )

    def backup(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Renamed into place, so a copy cut short never stands for a finished one.
        part = path.with_name(path.name + ".part")
        part.unlink(missing_ok=True)
        dst = sqlite3.connect(part)
        try:
            with dst:
                self.db.backup(dst)
        finally:
            dst.close()
        os.replace(part, path)
