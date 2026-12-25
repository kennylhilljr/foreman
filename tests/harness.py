"""A whole Foreman in a temporary folder: real git, real processes, fake models, fake GitHub. No network."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from foreman import config, daemon, inbox, outbox, rollout
from foreman.engine import Engine
from foreman.github import GitHubError
from foreman.store import Store

HERE = Path(__file__).resolve().parent
REPO = "me/demo"
GIT_ENV = {
    "PATH": os.environ["PATH"],
    "HOME": "/nonexistent",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(*args, cwd=None):
    return subprocess.run(
        ["git", *map(str, args)],
        cwd=cwd,
        env=GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


class FakeGitHub:
    """The methods Foreman uses, over local bare repositories."""

    def __init__(self, root):
        self.root = Path(root)
        self.repos, self.issues, self.prs, self.posted, self.labels, self.deleted = (
            {},
            {},
            {},
            [],
            [],
            [],
        )
        self.closed = {}  # as issues, for those a search still finds
        self.renamed = {}  # repo -> a default branch renamed since the last snapshot
        self.checks = {}  # sha -> (state, bad)
        self.default_ci = "success"
        self.fail = {}  # method name -> list of exceptions to raise first
        self.merges = []
        self.files = {}  # (repo, number) -> paths a pull request touches
        self.reruns = []  # (repo, check URLs) asked to run again
        self.log = "boom"
        self.n = 100
        self.holder, self.version = None, 0  # the owner marker
        self.race = None  # another Mac that claims the marker just before this one does

    def boom(self, name):
        if self.fail.get(name):
            x = self.fail[name].pop(0)
            if x:
                raise x

    def add_repo(self, name, files):
        bare = self.root / (name.replace("/", "_") + ".git")
        git("init", "-q", "--bare", "-b", "main", bare)
        self.repos[name] = bare
        self.commit(name, files, "first")

    def commit(self, name, files, message="more"):
        """A commit on main made by somebody else."""
        with tempfile.TemporaryDirectory() as tmp:
            git("clone", "-q", self.repos[name], tmp)
            git("checkout", "-q", "-B", "main", cwd=tmp)
            for p, text in files.items():
                Path(tmp, p).parent.mkdir(parents=True, exist_ok=True)
                Path(tmp, p).write_text(text)
            git("add", "-A", cwd=tmp)
            git("commit", "-q", "-m", message, cwd=tmp)
            git("push", "-q", "origin", "main", cwd=tmp)
            return git("rev-parse", "HEAD", cwd=tmp)

    def show(self, name, path, ref="main"):
        return git("--git-dir", self.repos[name], "show", f"{ref}:{path}")

    def sha(self, name, ref="main"):
        return git("--git-dir", self.repos[name], "rev-parse", ref)

    def issue(
        self, name, title, body="Please do it.", author="kennylhilljr", labels=()
    ):
        self.n += 1
        self.issues[(name, self.n)] = {
            "number": self.n,
            "title": title,
            "body": body,
            "author": author,
            "labels": list(labels),
            "created": "2026-01-01T00:00:00Z",
        }
        return self.n

    # ---------- the interface ----------

    def snapshot(self):
        self.boom("snapshot")
        out = []
        for name in self.repos:
            issues = [i for (r, _), i in self.issues.items() if r == name]
            prs = [
                {
                    "number": p["number"],
                    "title": p["title"],
                    "branch": p["head"]["ref"],
                    "sha": p["head"]["sha"],
                    "draft": False,
                    "body": p["body"],
                    "author": p["author"],
                    "created": "",
                    "updated": "",
                    "labels": [],
                    "ci": p.get("ci", "success"),
                }
                for (r, _), p in self.prs.items()
                if r == name and p["state"] == "open"
            ]
            out.append(
                {
                    "full_name": name,
                    "private": True,
                    "default_branch": "main",
                    "main_sha": self.sha(name),
                    "main_ci": self.default_ci,
                    "issue_count": len(issues),
                    "pr_count": len(prs),
                    "issues": issues,
                    "prs": prs,
                }
            )
        return {"repos": out, "remaining": 5000}

    def pr(self, repo, number):
        p = self.prs[(repo, number)]
        if p["state"] == "open" and p["author"] == "bot":
            p["head"]["sha"] = self.sha(repo, p["head"]["ref"])
        return p

    def default_branch(self, repo):
        return self.renamed.get(repo, "main")

    def ci(self, repo, sha):
        self.boom("ci")
        got = self.checks.get(sha, self.default_ci)
        return (
            got
            if isinstance(got, tuple)
            else (got, [("test", "")] if got in ("failure", "cancelled") else [])
        )

    def passed(self, repo, sha):
        state, names = self.ci(repo, sha)
        return {n for n, _ in names} or {"test"} if state == "success" else set()

    def parent(self, repo, sha):
        return self.sha(repo, sha + "~1")

    def pr_files(self, repo, number):
        return self.files[(repo, number)]

    def failed_log(self, repo, url):
        self.boom("failed_log")
        return self.log

    def rerun(self, repo, urls):
        self.boom("rerun")
        self.reruns.append((repo, tuple(urls)))
        return 1

    def create_pr(self, repo, branch, base, title, body):
        self.boom("create_pr")
        for (r, n), p in self.prs.items():
            if r == repo and p["head"]["ref"] == branch and p["state"] == "open":
                return n
        self.n += 1
        self.prs[(repo, self.n)] = {
            "number": self.n,
            "title": title,
            "body": body,
            "state": "open",
            "merged": False,
            "author": "bot",
            "head": {"ref": branch, "sha": self.sha(repo, branch)},
            "base": {"ref": base},
        }
        self.boom("create_pr_after")
        return self.n

    def merge(self, repo, number, sha, title, message=None):
        self.boom("merge")
        p = self.prs[(repo, number)]
        if p["head"]["ref"] and self.sha(repo, p["head"]["ref"]) != sha:
            raise GitHubError("Head branch was modified", 409)
        g = ["--git-dir", self.repos[repo]]
        tree = git(*g, "merge-tree", "--write-tree", "main", sha).split()[0]
        text = f"{title} (#{number})" + (f"\n\n{message}" if message else "")
        new = git(*g, "commit-tree", tree, "-p", "main", "-m", text)
        git(*g, "update-ref", "refs/heads/main", new)
        p.update(state="closed", merged=True, merge_commit_sha=new)
        self.merges.append((repo, number, sha))
        for r, n in list(self.issues):
            if r == repo and f"Closes #{n}" in p["body"]:
                del self.issues[(r, n)]
        self.boom("merge_after")
        return new

    def comment(self, repo, number, body, key):
        self.boom("comment")
        if not any(c["key"] == key for c in self.posted):
            self.posted.append(
                {"repo": repo, "number": number, "body": body, "key": key}
            )

    def label(self, repo, number, add=(), remove=()):
        self.boom("label")
        self.labels.append((repo, number, tuple(add)))
        issue = self.issues.get((repo, number))
        if issue:
            issue["labels"] = sorted(set(issue["labels"]) | set(add) - set(remove))

    def create_issue(self, repo, title, body, labels=()):
        self.boom("create_issue")
        n = self.issue(repo, title, body, "openclaw-ops-assist[bot]", labels)
        self.boom("create_issue_after")
        return n

    def find_issue(self, repo, title, mark):
        for (r, n), i in (self.issues | self.closed).items():
            if r == repo and i["title"] == title and i["body"].endswith("\n" + mark):
                return n
        return None

    def close_issue(self, repo, number):
        if issue := self.issues.pop((repo, number), None):
            self.closed[(repo, number)] = issue

    def delete_branch(self, repo, branch):
        self.deleted.append(branch)

    def marker(self, repo):
        self.boom("marker")
        return self.holder, self.version if self.holder else None

    def set_marker(self, repo, machine, version):
        if self.race:
            self.holder, self.race, self.version = self.race, None, self.version + 1
        if version != (self.version if self.holder else None):
            raise GitHubError("does not match", 409)
        self.holder, self.version = machine, self.version + 1

    def token(self, repo, **perms):
        return "not-a-real-token"

    def forget(self, names):
        self.forgotten = names

    def remote(self, repo):
        return str(self.repos[repo])


class Case(unittest.TestCase):
    config = {}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foreman-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.plan_dir = self.tmp / "plan"
        self.plan_dir.mkdir()
        old = os.environ.get("FAKE_PLAN")
        os.environ["FAKE_PLAN"] = str(self.plan_dir)
        self.addCleanup(
            lambda: (
                os.environ.pop("FAKE_PLAN")
                if old is None
                else os.environ.__setitem__("FAKE_PLAN", old)
            )
        )
        bins = self.tmp / "bin"
        bins.mkdir()
        for name in ("claude", "codex"):
            f = bins / name
            f.write_text(
                f'#!{sys.executable}\nimport os, runpy\nos.environ["FAKE_NAME"] = {name!r}\nrunpy.run_path({str(HERE / "fake_model.py")!r}, run_name="__main__")\n'
            )
            f.chmod(0o755)
        self.home = self.tmp / "home"
        self.cfg = config.merge(
            config.DEFAULTS,
            {
                "bin": {
                    "claude": str(bins / "claude"),
                    "codex": str(bins / "codex"),
                    "gh": "/usr/bin/false",
                    "openclaw": "/usr/bin/false",
                },
                "path": os.environ["PATH"],
                "sandbox": False,
                "load_factor": 10_000,
                "min_free_mb": 0,
                "machine_id": "this-mac",
                "marker_repo": "",
                "popups": False,
                **self.config,
            },
        )
        self.cfg["home"] = str(self.home)
        self.clock = Clock()
        # A full disk on the machine running the tests must not stop the fake work.
        roomy = mock.patch("foreman.engine.disk_low", return_value=False)
        roomy.start()
        self.addCleanup(roomy.stop)
        self.gh = FakeGitHub(self.tmp)
        self.gh.add_repo(REPO, {"src/a.txt": "one\n", "README.md": "demo\n"})
        self.sent = []
        self._slack, outbox.slack = (
            outbox.slack,
            lambda e, text: self.sent.append(text) or True,
        )
        self._notice, outbox.notice = outbox.notice, lambda text: False
        self.addCleanup(self.restore)
        self.boot()

    def restore(self):
        outbox.slack, outbox.notice = self._slack, self._notice
        for a in self.s.all(
            "SELECT pid FROM attempt WHERE state IN ('starting','running')"
        ):
            from foreman import workers

            workers.kill(a["pid"], grace=1)

    def boot(self):
        """Start (or restart) Foreman on the same database."""
        self.s = Store(self.home / "state" / "foreman.db", self.clock)
        self.e = Engine(self.s, self.gh, self.cfg, self.clock)

    def plan(self, role, *steps):
        (self.plan_dir / f"{role}.json").write_text(json.dumps(steps))

    def calls(self, role=None):
        f = self.plan_dir / "calls.jsonl"
        rows = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
        return [r for r in rows if role in (None, r["role"])]

    def enable(self, name=REPO):
        self.e.sync()
        self.s.db.execute("UPDATE repo SET enabled=1 WHERE full_name=?", (name,))

    def live(self):
        return self.s.all("SELECT * FROM attempt WHERE state IN ('starting','running')")

    def step(self, seconds=35):
        """One tick, then wait for its workers in real time, then move the clock."""
        self.e.tick()
        outbox.deliver(self.e)
        end = time.time() + 20
        for a in self.live():
            while (
                time.time() < end
                and not (self.home / "runs" / str(a["id"]) / "exit").exists()
            ):
                time.sleep(0.01)
        self.clock.t += seconds

    def until(self, test, limit=60):
        for _ in range(limit):
            if test():
                return
            self.step()
        self.fail(
            "never happened. Jobs: "
            + json.dumps(
                self.s.all("SELECT id,state,wait_reason,ctx_json FROM job"), indent=1
            )[:3000]
            + "\nEvents: "
            + "\n".join(
                f"{e['kind']} {e['data_json'][:300]}"
                for e in self.s.all("SELECT * FROM event ORDER BY id DESC LIMIT 25")
            )
        )

    def job(self, n=None):
        jid = (
            self.s.val("SELECT id FROM job WHERE issue_number=?", n)
            if n
            else self.s.val("SELECT max(id) FROM job")
        )
        return self.s.job(jid)

    def state_is(self, n, *states):
        return lambda: (j := self.job(n)) and j["state"] in states

    def events(self, kind):
        return [
            json.loads(r["data_json"])
            for r in self.s.all(
                "SELECT data_json FROM event WHERE kind=? ORDER BY id", kind
            )
        ]

    def command(self, cmd, by="owner", via="cli", **args):
        cid = inbox.put(self.home, cmd, by, via, **args)
        inbox.drain(self.e)
        return inbox.reply(self.home, cid, wait=1)

    def errors(self):
        return self.events("step_error") + self.events("loop_error")


BUILD = {"files": {"src/a.txt": "two\n"}}
