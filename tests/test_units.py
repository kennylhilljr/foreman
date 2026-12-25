"""Rules, parsing, the watcher, the daemon guards and the rollout gates, without running workers."""

import contextlib
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from foreman import (
    budgets,
    config,
    daemon,
    engine,
    github,
    goals,
    outbox,
    policy,
    rollout,
    watch,
    workers,
)
from foreman.git import GitError, Repo
from foreman.store import BadMove, Store

from .harness import REPO, Case

# Built from pieces so that no scanner reads this file as holding a secret.
KEY = "PRIVATE " + "KEY"


class Paths(unittest.TestCase):
    def facts(self, *paths, **kw):
        return policy.facts("me/demo", list(paths), **kw)

    def test_code_past_the_stored_paths_still_gets_a_review(self):
        docs = [f"docs/{n:03}.md" for n in range(200)]
        f = self.facts(*docs, "src/app.py")
        self.assertFalse(policy.skip_review(f))
        rule = {
            "state": "active",
            "category": "dependency",
            "repo_id": None,
            "match_json": json.dumps({"paths": ["docs/*"]}),
        }
        decide, ask = {**rule, "action": "decide"}, {**rule, "action": "ask"}
        self.assertFalse(policy.matches(decide, "dependency", f, 1))
        self.assertTrue(policy.matches(ask, "dependency", f, 1))

    def test_only_documentation_skips_review(self):
        self.assertTrue(policy.skip_review(self.facts("README.md", "docs/notes.txt")))
        for path in (
            "requirements.txt",
            "constraints.txt",
            "SKILL.md",
            "a/AGENTS.md",
            "CLAUDE.md",
            "prompts/x.md",
            "skills/y/z.md",
            "rules/r.md",
            "package-lock.json",
            "uv.lock",
        ):
            self.assertFalse(policy.skip_review(self.facts(path)), path)

    def test_instructions_agents_follow_are_asked_about(self):
        for path in (
            "AGENTS.md",
            "x/CLAUDE.md",
            "GEMINI.md",
            ".claude/commands/a.md",
            "x/.codex/config.toml",
            ".mcp.json",
            ".cursor/rules/a",
            ".github/copilot-instructions.md",
        ):
            f = self.facts(path)
            self.assertIn("agent_instructions", f["categories"], path)
            self.assertEqual(f["risk"], "high", path)
        self.assertIn("agent_instructions", policy.ASK)

    def test_more_protected_paths(self):
        for path, category in (
            (".husky/pre-push", "install_scripts"),
            (".pre-commit-config.yaml", "install_scripts"),
            ("scripts/deploy-prod.sh", "production_deploy"),
            ("src/login.py", "secrets_auth"),
            ("src/session_store.py", "secrets_auth"),
            ("app/authentication/x.go", "secrets_auth"),
        ):
            self.assertIn(category, policy.categories([path]), path)

    def test_a_worker_label_cannot_lower_the_risk(self):
        f = self.facts("config/secrets.yaml", claimed=["other"])
        self.assertEqual(f["risk"], "high")


class Text(unittest.TestCase):
    def test_secret_patterns(self):
        for text in (
            f"-----BEGIN {KEY}-----",
            f"-----BEGIN PGP {KEY} BLOCK-----",
            f"-----BEGIN ENCRYPTED {KEY}-----",
            "aws_secret_access_key = " + "a1B2" * 10,
            '"AwsSecretKey": "' + "a1B2" * 10 + '"',
            "npm_" + "a" * 36,
            "xapp-1-A0-123456-" + "f" * 20,
        ):
            self.assertIsNotNone(policy.leaked_secret(text), text)
        self.assertIsNone(policy.leaked_secret("aws_secret_name = 'prod/db'"))

    def test_model_text_mentions_nobody_and_closes_nothing(self):
        out = policy.neutral(
            "Thanks @octocat and @org/team. Fixes #12, closes: me/demo#3, "
            "resolved https://github.com/me/demo/issues/4. mail a@b.com"
        )
        self.assertNotRegex(out, r"(?<![\w.])@[A-Za-z0-9]")
        self.assertIn("@\u2060octocat", out)
        self.assertIn("@\u2060org/team", out)
        self.assertNotRegex(out, r"(?i)(fixes|closes|resolved):? +\S*(#|/issues/)\d")
        self.assertIn("a@b.com", out)

    def test_an_ask_rule_beats_a_decide_rule_on_a_tie(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(Path(tmp) / "db")
            s.insert("repo", full_name="me/demo", default_branch="main")
            for action in ("ask", "decide"):
                s.insert(
                    "policy_rule",
                    category="migration",
                    repo_id=1,
                    action=action,
                    guidance="",
                    created_by="o",
                    source_text="x",
                    created_at=1,
                )
            self.assertEqual(policy.route(s, ["migration"], {"paths": []}, 1)[0], "ask")

    def test_waiting_and_questions_need_their_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(Path(tmp) / "db")
            s.insert("repo", full_name="me/demo", default_branch="main")
            job = s.insert(
                "job",
                repo_id=1,
                title="t",
                risk="normal",
                state="ready",
                state_since=1,
            )
            for state in ("waiting", "needs_decision"):
                with self.assertRaises(BadMove):
                    s.move(job, state)

    def test_only_the_clis_own_events_report_a_limit(self):
        said = "You've hit your usage limit. try again at 5:00 PM"
        for provider, event in (
            ("claude", {"type": "assistant", "message": {"content": [{"text": said}]}}),
            (
                "codex",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "text": said},
                },
            ),
        ):
            stream = workers.Stream(provider).feed(json.dumps(event) + "\n", 0)
            self.assertFalse(stream.limited, provider)

    def test_a_unicode_line_break_does_not_split_an_event(self):
        result = {"summary": "a\N{LINE SEPARATOR}b\x85c"}
        said = json.dumps(result, ensure_ascii=False)
        item = {"type": "agent_message", "text": said}
        line = json.dumps({"type": "item.completed", "item": item}, ensure_ascii=False)
        stream = workers.Stream("codex").feed(line + "\n", 0)
        self.assertEqual(stream.result, result)


class GitHubTimeout(unittest.TestCase):
    def test_a_read_that_hangs_is_a_github_error(self):
        client = github.GitHub(config.DEFAULTS)
        hung = subprocess.TimeoutExpired("x", 60)
        with mock.patch.object(github.subprocess, "run", side_effect=hung):
            for read in (lambda: client.read("x"), client.snapshot):
                with self.assertRaises(github.GitHubError):
                    read()


class GitHubClient(unittest.TestCase):
    def setUp(self):
        self.gh = github.GitHub({"bin": {"gh": "gh"}})

    def test_a_secret_is_never_sent(self):
        with mock.patch.object(github.urllib.request, "urlopen") as send:
            for key in ("title", "body", "commit_title"):
                with self.assertRaises(github.GitHubError) as caught:
                    self.gh._call("POST", "/x", "t", {key: "npm_" + "a" * 36})
                self.assertEqual(caught.exception.status, 422)
        send.assert_not_called()

    def test_a_dropped_connection_is_a_github_error(self):
        with (
            mock.patch.object(github.urllib.request, "urlopen", side_effect=OSError()),
            mock.patch.object(github.ssl, "create_default_context"),
        ):
            with self.assertRaises(github.GitHubError):
                self.gh._call("GET", "/x", "t")

    def test_only_the_apps_own_marker_counts(self):
        mark = "<!-- foreman:k -->"
        posted = []
        self.gh.token = lambda *a, **k: "t"
        self.gh._call = lambda *a: posted.append(a)
        self.gh.comments = lambda *a: [{"body": mark, "user": {"login": "someone"}}]
        self.gh.comment("me/demo", 1, "hello", "k")
        self.assertEqual(len(posted), 1)
        self.gh.comments = lambda *a: [{"body": mark, "user": {"login": github.BOT}}]
        self.gh.comment("me/demo", 1, "hello", "k")
        self.assertEqual(len(posted), 1)

    def test_a_rate_limited_read_pauses(self):
        failed = mock.Mock(returncode=1, stderr="API rate limit exceeded", stdout="")
        with mock.patch.object(github.subprocess, "run", return_value=failed):
            with self.assertRaises(github.GitHubError) as caught:
                self.gh.read("x")
        self.assertIsNotNone(caught.exception.retry_at)

    def test_an_earlier_issue_is_found_by_its_whole_last_line(self):
        row = lambda n, who, mark: {
            "number": n,
            "title": "T",
            "user": {"login": who},
            "body": f"text\n\n{mark}",
        }
        self.gh.read = lambda path: [
            row(1, "someone", "part api"),
            row(2, github.BOT, "part api-tests"),
            row(3, github.BOT, "part api"),
        ]
        self.assertEqual(self.gh.find_issue("me/demo", "T", "part api"), 3)
        self.assertIsNone(self.gh.find_issue("me/demo", "Other", "part api"))

    def test_every_open_issue_is_read(self):
        row = lambda n: {
            "number": n,
            "title": "T",
            "user": {"login": "me"},
            "body": None,
            "created_at": "",
            "labels": [{"name": "bug"}],
        }
        pages = [
            [row(n) for n in range(99)] + [{**row(99), "pull_request": {}}],
            [row(100)],
        ]
        self.gh.read = lambda path: pages.pop(0)
        self.assertEqual(len(self.gh.open_issues("me/demo")), 100)

    def test_every_page_of_comments_is_read(self):
        pages = [[{"id": i} for i in range(100)], [{"id": 100}]]
        self.gh.read = lambda path: pages.pop(0)
        self.assertEqual(len(self.gh.comments("me/demo", 1)), 101)

    def test_every_page_of_changed_files_is_read(self):
        pages = [[{"filename": f"a{i}"} for i in range(100)]]
        pages.append([{"filename": "new", "previous_filename": "old"}])
        self.gh.read = lambda path: pages.pop(0)
        files = self.gh.pr_files("me/demo", 1)
        self.assertEqual((len(files), files[-2:]), (102, ["new", "old"]))


class Install(unittest.TestCase):
    """deploy/install.sh with every command that touches the system replaced."""

    def install(self, version):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            tools = tmp / "tools"
            tools.mkdir()
            stubs = {
                "launchctl": f'echo "$@" >> "{tmp}/launchctl.log"',
                "plutil": "exit 0",
                "python": f"""[ "$1" = -c ] || exit 1
exec "{sys.executable}" -c "import sys; sys.version_info = {version}; $2\"""",
            }
            for name, body in stubs.items():
                (tools / name).write_text(f"#!/bin/sh\n{body}\n")
                (tools / name).chmod(0o755)
            script = Path(__file__).resolve().parent.parent / "deploy" / "install.sh"
            r = subprocess.run(
                ["/bin/sh", str(script)],
                env={
                    "HOME": str(tmp),
                    "FOREMAN_HOME": str(tmp / "foreman"),
                    "FOREMAN_PYTHON": str(tools / "python"),
                    "PATH": f"{tools}:/usr/bin:/bin",
                },
                capture_output=True,
                text=True,
            )
            touched = (tmp / "foreman").exists() or (tmp / "launchctl.log").exists()
            return r.returncode, r.stderr, touched

    def test_an_old_python_is_refused_before_anything_is_touched(self):
        code, said, touched = self.install((3, 9, 6))
        self.assertEqual((code != 0, touched), (True, False), said)
        self.assertIn("FOREMAN_PYTHON", said)

    def test_a_new_enough_python_installs(self):
        code, said, touched = self.install((3, 13, 0))
        self.assertEqual((code, touched), (0, True), said)


class CheckConclusions(unittest.TestCase):
    def ci(self, *conclusions):
        gh = github.GitHub.__new__(github.GitHub)
        runs = [
            {"name": f"c{i}", "status": "completed", "conclusion": c}
            for i, c in enumerate(conclusions)
        ]
        gh.read = lambda path: {
            "check_runs": runs,
            "statuses": [],
            "workflow_runs": [],
        }
        return gh.ci("me/demo", "abc")[0]

    def test_cancelled_and_stale_are_not_failures(self):
        self.assertEqual(self.ci("success", "cancelled"), "cancelled")
        self.assertEqual(self.ci("stale"), "cancelled")
        self.assertEqual(self.ci("cancelled", "failure"), "failure")


class Guards(Case):
    def test_a_worker_counts_as_alive_when_ps_is_blocked(self):
        with (
            mock.patch.object(workers.os, "waitpid", side_effect=ChildProcessError),
            mock.patch.object(workers.os, "kill"),
            mock.patch.object(workers.subprocess, "run", side_effect=PermissionError),
        ):
            self.assertTrue(workers.alive(4242, self.tmp))

    def test_owner_only_issues_are_never_built(self):
        self.gh.issue(REPO, "Rotate the credentials", labels=["bot:no-code"])
        self.gh.issue(REPO, "Fix it")
        self.enable()
        self.assertEqual(
            [j["title"] for j in self.s.all("SELECT title FROM job")], ["Fix it"]
        )

    def test_a_label_added_later_stops_the_job(self):
        started = self.gh.issue(REPO, "Fix it")
        self.enable()
        self.until(lambda: self.s.all("SELECT 1 FROM attempt"))
        waiting = self.gh.issue(REPO, "Fix that")
        self.clock.t += 600
        self.e.sync()
        self.gh.issues[(REPO, started)]["labels"].append("bot:stop")
        self.gh.issues[(REPO, waiting)]["labels"].append("bot:no-code")
        self.clock.t += 600
        self.e.sync()
        rows = self.s.all("SELECT issue_number n, state FROM job")
        self.assertEqual(rows, [{"n": started, "state": "parked"}])

    def test_the_planner_sees_what_is_already_filed(self):
        self.gh.issue(REPO, "Add an export command")
        self.e.sync()
        self.assertIn("Add an export command", goals.open_issues(self.e, REPO))
        self.assertIn("none", goals.open_issues(self.e, "me/other"))

    def planned(self, key):
        return {
            "key": key,
            "title": f"Part {key}",
            "body": "b",
            "files": ["a"],
            "depends_on": [],
            "risk": "normal",
            "acceptance": ["true"],
        }

    def test_a_planned_issue_is_filed_once_when_the_reply_is_lost(self):
        self.e.sync()
        self.gh.fail["create_issue_after"] = [OSError("reply lost")]
        part = self.planned("a")
        with self.assertRaises(OSError):
            goals.file_one(self.e, REPO, 1, part, "mark a", None)
        goals.file_one(self.e, REPO, 1, part, "mark a", None)
        self.assertEqual(len(self.gh.issues), 1)

    def test_a_key_that_starts_another_key_gets_its_own_issue(self):
        self.e.sync()
        for key in ("api-tests", "api"):
            part = {**self.planned(key), "title": "Same"}
            goals.file_one(self.e, REPO, 1, part, f"part {key}", None)
        self.assertEqual(self.s.val("SELECT count(*) FROM job"), 2)

    def goal(self, state):
        self.e.sync()
        gid = goals.create(self.e, REPO, "Build it", "cli", "owner")
        self.s.update("goal", gid, state=state)
        return gid

    def test_gaps_without_a_list_do_not_finish_a_goal(self):
        gid = self.goal("testing")
        r = {"verdict": "gaps", "summary": "Export crashes", "issues": []}
        goals.result(self.e, {"id": 1, "goal_id": gid, "role": "tester"}, r)
        g = goals.goal_row(self.s, gid)
        self.assertEqual((g["state"], g["ctx"].get("tries")), ("testing", 1))
        self.assertEqual(self.events("goal_done"), [])

    def test_a_plan_that_is_rejected_is_not_announced(self):
        gid = self.goal("specifying")
        part = self.planned("a")
        r = {"summary": "s", "acceptance": [], "design": "d", "assumptions": []}
        a = {"id": 1, "goal_id": gid, "role": "planner"}
        sent = "SELECT count(*) FROM outbox"
        goals.result(self.e, a, {**r, "issues": [{**part, "depends_on": ["a"]}]})
        self.assertEqual(self.s.val(sent), 0)
        goals.result(self.e, a, {**r, "issues": [part]})
        self.assertEqual(self.s.val(sent), 1)

    def test_a_command_with_a_wrong_id_says_so(self):
        for cmd, args in (
            ("stop_goal", {"goal": 99}),
            ("park", {"job": 99}),
            ("retry", {"job": 99}),
            ("priority", {"job": 99, "priority": 1}),
            ("seen", {"decision": 99}),
            ("teach", {"decision": 99}),
        ):
            out = self.command(cmd, **args)
            self.assertFalse(out["ok"], cmd)
            self.assertRegex(out["text"], "^there is no (goal|job|question) 99$")
        out = self.command("cap", provider="nobody", tokens=5)
        self.assertEqual((out["ok"], out["text"]), (False, "unknown provider nobody"))

    def test_without_slack_a_mac_notification_is_delivery(self):
        outbox.slack, outbox.notice = self._slack, lambda text: True
        did = self.s.ask("Which?", [{"label": "A", "action": "go"}], "A", "other", {})
        self.s.send("q", "question", decision=did)
        self.s.send("n", "notify", text="hello")
        for _ in range(60):
            outbox.deliver(self.e)
            self.clock.t += 60
        self.s.meta("last_tick", self.s.now())
        self.assertEqual(self.waiting(), 0)
        self.assertEqual(watch.problems(self.home, self.clock.t), [])

    def waiting(self):
        return self.s.val("SELECT count(*) FROM outbox WHERE confirmed_at IS NULL")

    def test_slack_that_hangs_or_is_missing_is_a_failed_send(self):
        self.cfg["slack_channel"] = "C1"
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("x", 60)):
            with (
                mock.patch.object(outbox.subprocess, "run", side_effect=error),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertFalse(self._slack(self.e, "hello"))

    def test_a_github_pause_does_not_hold_back_questions(self):
        for i in range(6):
            self.s.send(f"c{i}", "claim", repo=REPO, number=i)
        self.s.send("n", "notify", text="hello")
        with mock.patch.object(self.e, "gh_ok", return_value=False):
            outbox.deliver(self.e)
        self.assertIn("hello", self.sent)

    def test_a_cap_follows_the_config_only_when_the_config_changes(self):
        cap = lambda: self.s.val(
            "SELECT daily_token_cap FROM provider WHERE name='codex'"
        )
        self.s.db.execute("UPDATE provider SET daily_token_cap=5")
        budgets.seed(self.s, self.cfg)
        self.assertEqual(cap(), 5)
        self.cfg["providers"]["codex"]["daily_token_cap"] = 7
        budgets.seed(self.s, self.cfg)
        self.assertEqual(cap(), 7)

    def test_a_goal_issue_is_claimed_once_its_repository_is_on(self):
        self.gh.issue(REPO, "Build it", labels=["build:goal"])
        self.e.sync()
        self.assertEqual(self.s.val("SELECT count(*) FROM outbox"), 0)
        self.enable()
        for _ in range(2):
            self.clock.t += 600
            self.e.sync()
        self.assertEqual(
            self.s.val("SELECT count(*) FROM outbox WHERE target='claim'"), 1
        )

    def test_two_daemons_cannot_run_together(self):
        held = daemon.lock(self.home)
        self.addCleanup(held.close)
        with self.assertRaises(SystemExit):
            daemon.lock(self.home)

    def test_only_foreman_branches_are_pushed(self):
        repo = Repo(self.cfg, self.gh, REPO, "main")
        head = repo.fetch()
        for branch in ("main", "feature", "foreman/../main", "refs/heads/main"):
            with self.assertRaises(GitError):
                repo.push(head, branch)

    def test_a_locked_database_starts_nothing_and_keeps_the_loop_alive(self):
        self.gh.issue(REPO, "x")
        self.enable()
        self.s.db.execute("PRAGMA busy_timeout=20")
        other = sqlite3.connect(self.home / "state" / "foreman.db")
        other.execute("BEGIN IMMEDIATE")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            daemon.safe_once(self.e)
        self.assertIn("locked", err.getvalue())
        self.assertEqual(self.calls(), [])
        other.rollback()
        other.close()
        self.until(lambda: self.calls("triage"))

    def test_a_full_disk_starts_nothing_and_alerts(self):
        self.gh.issue(REPO, "x")
        self.enable()
        with mock.patch.object(engine, "disk_low", return_value=True):
            self.step()
            self.step()
        self.assertEqual(self.s.all("SELECT * FROM attempt"), [])
        self.assertTrue(any("Disk space" in t for t in self.sent))


class Watcher(Case):
    def event_boot(self):
        self.s.event("boot")

    def problems(self, after=0):
        return watch.problems(self.home, self.clock.t + after)

    def test_a_dead_loop_is_seen(self):
        self.s.meta("last_tick", self.s.now())
        self.assertEqual(self.problems(), [])
        self.assertIn("main loop", self.problems(1000)[0])

    def test_a_late_job_nobody_reported_is_seen(self):
        self.gh.issue(REPO, "x")
        self.enable()
        self.s.db.execute("UPDATE job SET state='verifying', state_since=0")
        self.s.meta("last_tick", self.s.now())
        self.assertIn("past their time limit", self.problems()[0])
        job = self.s.one("SELECT id FROM job")
        self.s.meta(f"late:{job['id']}:verifying:0", self.s.now())
        self.assertEqual(self.problems(), [])

    def test_a_stuck_github_write_is_seen(self):
        self.s.meta("last_tick", self.s.now())
        self.s.send("k", "comment", repo=REPO, number=1, body="x")
        self.assertEqual(self.problems(), [])
        self.s.db.execute("UPDATE outbox SET tries=8")
        self.assertIn("writes to GitHub", self.problems()[0])

    def test_a_starting_daemon_gets_time(self):
        self.s.meta("last_tick", self.s.now() - 9000)
        self.event_boot()
        self.assertEqual(self.problems(200), [])
        self.assertTrue(self.problems(250))

    def test_a_daemon_that_keeps_restarting_is_still_reported(self):
        self.s.meta("last_tick", self.s.now())
        for _ in range(5):
            self.clock.t += 100
            self.event_boot()
        self.assertTrue(self.problems())

    def test_a_missing_database_gets_time_before_a_restart(self):
        home = self.tmp / "empty"
        home.mkdir()
        with (
            mock.patch.object(watch.subprocess, "run") as run,
            mock.patch.object(watch.time, "sleep"),
            mock.patch.object(watch.time, "time", self.clock),
        ):
            self.assertEqual(watch.main(home), [])
            run.assert_not_called()
            self.clock.t += 250
            self.assertTrue(watch.main(home))
            self.assertIn("kickstart", run.call_args_list[0].args[0])


class Downtime(Case):
    def test_time_without_a_daemon_is_recorded(self):
        self.s.meta("last_tick", self.s.now() - 4000)
        with mock.patch.object(daemon, "asleep_since", return_value=False):
            daemon.boot_gap(self.s)
        self.assertEqual(self.events("gap"), [{"seconds": 4000, "asleep": 0}])
        gaps = next(c for c in rollout.gate(self.e) if "stalls" in c["name"])
        self.assertFalse(gaps["ok"])

    def test_a_sleeping_or_switched_off_mac_is_not_a_stall(self):
        out = mock.Mock(stdout=f"{{ sec = {self.s.now()}, usec = 0 }}")
        self.s.meta("last_tick", self.s.now() - 4000)
        with mock.patch.object(daemon.subprocess, "run", return_value=out):
            daemon.boot_gap(self.s)
        self.assertEqual(self.events("gap")[0]["asleep"], 1)

    def test_a_quick_restart_is_no_gap(self):
        self.s.meta("last_tick", self.s.now() - 60)
        daemon.boot_gap(self.s)
        self.assertEqual(self.events("gap"), [])


class Gates(Case):
    def setUp(self):
        super().setUp()
        self.s.meta("stage_since", self.s.now() - 20 * 86400)

    def add(self, kind, at=None, job=None, **data):
        self.s.insert(
            "event",
            at=at or self.s.now() - 100,
            job_id=job,
            kind=kind,
            data_json=json.dumps(data),
        )

    def passed(self):
        return all(c["ok"] for c in rollout.gate(self.e))

    def stage(self, n):
        self.s.meta("stage", n)

    def run_row(self, role="reviewer", confirmed=True, tokens=1000, provider="codex"):
        start = self.s.now() - 50
        self.s.insert(
            "attempt",
            role=role,
            provider=provider,
            model="m",
            host="h",
            state="succeeded",
            fence=1,
            lease_until=start,
            started_at=start,
            first_event_at=start + 1 if confirmed else None,
            input_tokens=tokens,
        )

    def test_phase_1(self):
        self.stage(1)
        for _ in range(24):
            self.add("compare", ok=True)
        self.assertTrue(self.passed())
        self.add("compare", ok=False)
        self.assertFalse(self.passed())

    def test_phase_2(self):
        self.stage(2)
        for _ in range(19):
            self.add("merged")
        self.run_row()
        self.assertFalse(self.passed())
        self.add("merged")
        self.assertTrue(self.passed())
        self.run_row(role="builder", confirmed=False)
        self.assertFalse(self.passed())

    def test_phase_3(self):
        self.stage(3)
        self.enable()
        for prompt in ("short", "long " * 200):
            self.s.insert(
                "goal",
                repo_id=1,
                source="cli",
                prompt=prompt,
                state="done",
                created_at=self.s.now(),
            )
        self.run_row()
        self.assertFalse(self.passed())
        self.add("breaker_open", at=self.s.now() - 60, provider="claude")
        self.assertTrue(self.passed())

    def test_phase_4(self):
        self.stage(4)
        self.enable()
        self.run_row()
        self.add("pr_open", at=self.s.now() - 3600, job=1)
        self.add("merged", job=1)
        self.assertTrue(self.passed())
        self.add("pr_open", at=self.s.now() - 90000, job=2)
        self.add("merged", job=2)
        self.assertFalse(self.passed())

    def test_an_owners_disable_outlasts_the_rollout(self):
        self.gh.add_repo("me/ctxd", {"a": "a\n"})
        self.e.sync()
        self.assertTrue(self.command("enable", repo="ctxd", on=False)["ok"])
        self.stage(2)
        rollout.advance(self.e, "test")
        rollout.add_group(self.e)
        enabled = "SELECT enabled FROM repo WHERE full_name='me/ctxd'"
        self.assertEqual(self.s.val(enabled), 0)
        self.assertIn("deploy/old-pipeline.sh off", self.sent_later(3))
        self.command("enable", repo="ctxd")
        self.assertEqual(self.s.val(enabled), 1)

    def sent_later(self, stage):
        self.stage(stage)
        return rollout.advance(self.e, "test")


if __name__ == "__main__":
    unittest.main()
