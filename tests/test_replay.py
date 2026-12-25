"""The replay suite (FR-68): past issues through triage and review again."""

import contextlib
import io
import json
import os
import shutil
import signal
import threading
import unittest
from pathlib import Path
from unittest import mock

from foreman import cli, prompts, replay
from foreman.git import GitError, Repo, clear_temps

from .harness import BUILD, REPO, Case

FINDING = {
    "priority": "P1",
    "file": "src/a.txt",
    "line": 1,
    "problem": "wrong",
    "example": "x",
    "fix": "y",
}


class Replay(Case):
    def merged_job(self):
        """One job whose first review asked for a change, then passed and merged."""
        n = self.gh.issue(REPO, "Change one to two", "Make it say two.")
        self.issue = dict(self.gh.issues[(REPO, n)])  # a merge closes it
        self.enable()
        self.plan("builder", {"files": {"src/a.txt": "bad\n"}}, BUILD)
        self.plan("reviewer", {"result": {"verdict": "changes", "findings": [FINDING]}})
        self.until(self.state_is(n, "done"))
        self.step()
        (self.plan_dir / "calls.jsonl").unlink()
        return n

    def replay(self, *argv):
        out = io.StringIO()
        with mock.patch("foreman.config.load", return_value=self.cfg):
            with contextlib.redirect_stdout(out):
                code = cli.main(["replay", *argv])
        self.assertEqual(code, 0, out.getvalue())
        return out.getvalue()

    def reports(self):
        return sorted(self.home.glob("replay/*/report.json"))

    def report(self):
        return json.loads(self.reports()[-1].read_text())

    def test_without_yes_it_only_prints_the_plan(self):
        n = self.merged_job()
        said = self.replay()
        self.assertIn(f"{REPO} #{n}", said)
        self.assertIn("2 model runs on 1 cases", said)
        self.assertIn("--yes", said)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.home / "replay").exists())

    def test_report_and_nothing_else_is_written(self):
        n = self.merged_job()
        before = list(self.s.db.iterdump())
        outside = (list(self.gh.posted), list(self.gh.labels), list(self.sent))
        near = FINDING | {"line": 9}
        self.plan("reviewer", {"result": {"verdict": "changes", "findings": [near]}})
        self.replay("--yes")

        data = self.report()
        triage, review = data["runs"]
        self.assertEqual((triage["action"], triage["risk"]), ("build", "normal"))
        self.assertEqual(review["verdict"], "changes")
        self.assertEqual((review["found_again"], review["historical"]), (1, 1))
        self.assertEqual(review["input_tokens"], 1000)
        self.assertEqual(review["output_tokens"], 100)
        (total,) = data["totals"]
        self.assertEqual((total["runs"], total["failed"]), (2, 0))
        self.assertEqual(total["input_tokens"], 2000)
        text = (self.reports()[0].parent / "report.md").read_text()
        self.assertIn(f"{REPO} #{n}", text)
        self.assertIn("1 of 1", text)
        self.assertIn("## Not covered", text)

        # The builder was claude, so the baseline reviewer is codex, as in the engine.
        self.assertEqual(
            {(c["role"], c["provider"]) for c in self.calls()},
            {("triage", "claude"), ("reviewer", "codex")},
        )
        self.assertEqual(list(self.s.db.iterdump()), before)
        self.assertEqual((self.gh.posted, self.gh.labels, self.sent), outside)
        self.assertFalse((self.reports()[0].parent / "work").exists())

    def test_a_daemon_start_leaves_the_clone_a_replay_is_making(self):
        self.merged_job()
        real = Repo.git

        def started(repo, *args, **kw):
            out = real(repo, *args, **kw)
            if "clone" in args:
                clear_temps(self.home)  # what a daemon does as it starts
            return out

        with mock.patch.object(Repo, "git", started):
            self.replay("--yes")
        self.assertEqual([r["error"] for r in self.report()["runs"]], [None, None])
        self.assertEqual(list(self.reports()[0].parent.glob("tmp-*")), [])

    def test_workers_see_the_commit_and_no_later_history(self):
        self.merged_job()
        case = replay.select(self.cfg)[0]
        for role in replay.ROLES:
            to = f'"$FAKE_PLAN/{role}"'
            see = (
                f"git rev-parse HEAD > {to}.head; "
                f"git for-each-ref --format='%(refname) %(objectname)' > {to}.refs; "
                f"git reflog > {to}.log 2>/dev/null; true"
            )
            self.plan(role, {"shell": [see]})
        self.replay("--yes")
        for role, head, tip in (
            ("triage", case["base_sha"], case["base_sha"]),
            ("reviewer", case["head"], case["review_base"]),
        ):
            seen = {
                end: (self.plan_dir / f"{role}.{end}").read_text().split()
                for end in ("head", "refs", "log")
            }
            self.assertEqual(seen["head"], [head])
            self.assertEqual(
                seen["refs"],
                ["refs/heads/foreman/replay", head, "refs/remotes/origin/main", tip],
            )
            self.assertEqual(seen["log"], [])

    def test_candidate_prompts_and_provider_use_the_same_cases(self):
        self.merged_job()
        folder = self.tmp / "prompts2"
        shutil.copytree(prompts.DIR, folder)
        for role in replay.ROLES:
            path = folder / f"{role}.md"
            path.write_text("NEW WORDING\n" + path.read_text())
        self.replay("--candidate", f"provider=codex,model=m2,prompts={folder}", "--yes")
        calls = self.calls()
        self.assertEqual(len(calls), 4)
        new = [c for c in calls if "NEW WORDING" in c["prompt"]]
        self.assertEqual(sorted(c["role"] for c in new), ["reviewer", "triage"])
        for c in new:
            self.assertEqual(c["provider"], "codex")
            self.assertIn("m2", c["argv"])
            self.assertIn("Make it say two.", c["prompt"])

        saved = self.reports()[0].parent / "cases.json"
        self.s.db.execute("UPDATE job SET body='edited later'")
        self.replay("--cases", str(saved), "--yes")
        self.assertIn("Make it say two.", self.calls("triage")[-1]["prompt"])
        self.assertEqual(
            json.loads(saved.read_text()),
            json.loads((self.reports()[-1].parent / "cases.json").read_text()),
        )

    def test_a_case_with_a_missing_commit_is_skipped_and_named(self):
        n = self.merged_job()
        cases = replay.select(self.cfg)
        cases[0]["head"] = "0" * 40
        path = self.tmp / "cases.json"
        path.write_text(json.dumps(cases))
        said = self.replay("--cases", str(path), "--yes")
        self.assertIn("0 model runs", said)
        self.assertEqual(self.calls(), [])
        (skipped,) = self.report()["skipped"]
        self.assertEqual(skipped["case"], f"{REPO} #{n}")
        self.assertIn("not in the local mirror", skipped["why"])

    def test_the_token_cap_stops_a_run(self):
        self.merged_job()
        big = {"input_tokens": 2_000_000, "output_tokens": 1}
        self.plan("triage", {"usage": big, "linger": 30})
        self.replay("--yes")
        triage, review = self.report()["runs"]
        self.assertEqual(triage["error"], "budget")
        self.assertEqual(triage["input_tokens"], 2_000_000)
        self.assertIsNone(review["error"])

    def test_the_timeout_stops_a_run(self):
        self.merged_job()
        self.cfg["role_timeout"] = dict(self.cfg["role_timeout"], reviewer=1)
        self.plan("reviewer", {"hang": 30})
        self.replay("--yes")
        triage, review = self.report()["runs"]
        self.assertEqual(review["error"], "timeout")
        self.assertIsNone(triage["error"])
        self.assertEqual(self.report()["totals"][0]["historical"], 0)

    def test_ending_the_command_stops_its_workers_and_still_reports(self):
        self.merged_job()
        self.plan("triage", {"hang": 60})
        self.plan("reviewer", {"hang": 60})
        done = threading.Event()

        def end():
            # Only once both workers run, so the command's own signal handler is in place.
            while len(self.calls()) < 2:
                if done.wait(0.05):
                    return
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=end, daemon=True).start()
        self.addCleanup(done.set)
        out = io.StringIO()
        with mock.patch("foreman.config.load", return_value=self.cfg):
            with contextlib.redirect_stdout(out):
                code = cli.main(["replay", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("Stopped.", out.getvalue())
        errors = [r["error"] for r in self.report()["runs"]]
        self.assertEqual(errors, ["stopped", "stopped"])
        for call in self.calls():
            with self.assertRaises(ProcessLookupError):
                os.kill(call["pid"], 0)

    def test_a_failed_or_unusable_answer_is_reported(self):
        self.merged_job()
        self.plan("triage", {"result": {"acceptance": []}})
        self.plan("reviewer", {"result": {"findings": ["not a finding"]}})
        self.replay("--yes")
        errors = [r["error"] for r in self.report()["runs"]]
        self.assertEqual(errors, ["bad_output", "bad_output"])

    def test_changes_with_nothing_blocking_is_a_bad_answer(self):
        self.merged_job()
        minor = FINDING | {"priority": "P3"}
        self.plan("reviewer", {"result": {"verdict": "changes", "findings": [minor]}})
        self.replay("--yes")
        _, review = self.report()["runs"]
        self.assertEqual(review["error"], "bad_output")
        text = (self.reports()[0].parent / "report.md").read_text()
        self.assertIn("bad_output. the review asked for changes and named none", text)

    def test_an_error_of_its_own_is_named_in_the_report(self):
        self.merged_job()
        broken = GitError("git checkout: broken\nand more")
        with mock.patch("foreman.replay.checkout", side_effect=broken):
            self.replay("--yes")
        errors = [r["error"] for r in self.report()["runs"]]
        self.assertEqual(errors, ["internal", "internal"])
        text = (self.reports()[0].parent / "report.md").read_text()
        self.assertIn("triage: internal. GitError: git checkout: broken\n", text)

    def test_triage_runs_at_the_effort_the_engine_gives_it(self):
        self.merged_job()
        self.cfg["repos"] = {REPO: {"risk": "high"}}
        self.replay("--candidate", "provider=codex", "--yes")
        (call,) = [c for c in self.calls("triage") if c["provider"] == "codex"]
        self.assertIn('model_reasoning_effort="medium"', call["argv"])

    def test_an_old_finding_with_a_path_into_the_job_folder(self):
        n = self.merged_job()
        old = FINDING | {"file": f"{self.home}/work/job-{self.job(n)['id']}/src/a.txt"}
        self.s.db.execute("UPDATE review SET findings_json=?", (json.dumps([old]),))
        (case,) = replay.select(self.cfg)
        self.assertEqual(case["findings"][0]["file"], "src/a.txt")

    def test_a_first_review_replaced_after_a_dispute_is_left_out(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", {"files": {"src/a.txt": "two\n"}}, {})
        self.plan("reviewer", {"result": {"verdict": "changes", "findings": [FINDING]}})
        self.until(self.state_is(n, "done"))
        self.assertEqual(len(self.calls("reviewer")), 2)
        self.assertEqual(self.s.val("SELECT count(*) FROM review"), 1)
        self.assertEqual(replay.select(self.cfg), [])

    def test_a_reopened_issue_gives_the_review_of_its_last_round(self):
        n = self.merged_job()
        first = replay.select(self.cfg)[0]

        def resync():
            self.e.poll_at.pop("sync", None)
            self.step()

        resync()  # Foreman sees that the issue was closed
        self.gh.issues[(REPO, n)] = self.issue | {"body": "Now make it say three."}
        resync()
        self.plan("builder", {"files": {"src/a.txt": "three\n"}})
        self.until(lambda: len(self.gh.merges) == 2, 90)
        self.step()
        (case,) = replay.select(self.cfg)
        self.assertEqual(case["body"], "Now make it say three.")
        self.assertNotEqual(case["head"], first["head"])
        self.assertEqual(case["findings"], [])

    def test_a_case_holds_its_notes_as_one_text(self):
        n = self.merged_job()
        jid = self.s.val("SELECT id FROM job WHERE issue_number=?", n)
        for notes in (["first", "second"], "first\nsecond"):  # now, and in an older database
            self.s.set_ctx(jid, notes=notes)
            self.assertEqual(replay.select(self.cfg)[0]["notes"], "first\nsecond")

    def test_newest_first_and_at_most_three_from_a_repository(self):
        self.enable()
        db = self.s.db
        db.execute(
            "INSERT INTO repo(id,full_name,default_branch) VALUES(50,'me/other','main')"
        )
        mine = self.s.val("SELECT id FROM repo WHERE full_name=?", REPO)

        def job(jid, repo, at, merged=True, reviewed=True):
            ctx = json.dumps({"merge_sha": "a" * 40} if merged else {})
            db.execute(
                "INSERT INTO job(id,repo_id,issue_number,title,risk,state,ctx_json,state_since) "
                "VALUES(?,?,?,'t','normal','done',?,?)",
                (jid, repo, jid, ctx, at),
            )
            db.execute(
                "INSERT INTO attempt(id,job_id,role,provider,model,host,state,fence,lease_until,started_at) "
                "VALUES(?,?,'reviewer','codex','m','h','succeeded',1,0,0)",
                (jid, jid),
            )
            if reviewed:
                db.execute(
                    "INSERT INTO review VALUES(?,?,?,'pass','[]',?)",
                    (jid, "b" * 40, "c" * 40, jid),
                )

        for jid in range(1, 6):
            job(jid, mine, jid)
        job(6, 50, 0)
        job(7, 50, 99, merged=False)
        job(8, 50, 99, reviewed=False)
        self.assertEqual([c["job"] for c in replay.select(self.cfg)], [5, 4, 3, 6])
        self.assertEqual([c["job"] for c in replay.select(self.cfg, 2)], [5, 4])

    def test_findings_match_by_file_and_nearby_line(self):
        old = [FINDING | {"line": 20}]
        for line, priority, file, want in (
            (30, "P2", "src/a.txt", 1),
            (10, "P0", "src/a.txt", 1),
            (31, "P1", "src/a.txt", 0),
            (20, "P3", "src/a.txt", 0),
            (20, "P1", "src/b.txt", 0),
        ):
            new = [FINDING | {"line": line, "priority": priority, "file": file}]
            self.assertEqual(replay.found_again(old, new), want, (line, priority, file))
        here = replay.relative([FINDING | {"file": "/x/1/src/a.txt"}], Path("/x/1"))
        self.assertEqual(here[0]["file"], "src/a.txt")

    def test_refusals_start_nothing(self):
        self.merged_job()
        cases = replay.select(self.cfg)
        cases[0]["head"] = "--upload-pack=x"
        not_a_hash = self.tmp / "hash.json"
        not_a_hash.write_text(json.dumps(cases))
        cases[0]["head"] = "0" * 40
        not_a_name = self.tmp / "name.json"
        for name in ("../x", "../../x"):
            not_a_name.write_text(json.dumps([cases[0] | {"repo": name}]))
            with self.assertRaisesRegex(SystemExit, r"ValueError\('repo'\)", msg=name):
                self.replay("--cases", str(not_a_name), "--yes")
        for argv in (
            ["--candidate", "provider=openai"],
            ["--candidate", "model=m2"],
            ["--candidate", "effort=high"],
            ["--candidate", f"prompts={self.tmp}"],
            ["--cases", str(not_a_hash)],
        ):
            with self.assertRaises(SystemExit, msg=argv):
                self.replay(*argv, "--yes")
        with self.assertRaisesRegex(SystemExit, "terminal only"):
            with mock.patch("foreman.config.load", return_value=self.cfg):
                cli.main(["--slack-user", "U1", "replay", "--yes"])
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
