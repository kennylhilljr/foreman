"""Whole jobs, from issue to merge."""

import json
import unittest

from .harness import BUILD, REPO, Case, git


BOTH = {"src/a.txt": "both\n"}


class Flow(Case):
    def test_issue_to_merge(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "done"))
        self.step()
        self.assertEqual(self.gh.show(REPO, "src/a.txt"), "two")
        self.assertEqual(
            [c["role"] for c in self.calls()], ["triage", "builder", "reviewer"]
        )
        self.assertEqual(
            {c["provider"] for c in self.calls("builder") + self.calls("reviewer")},
            {"claude", "codex"},
        )
        self.assertEqual(len(self.gh.merges), 1)
        self.assertEqual(self.errors(), [])
        self.assertIn(self.job(n)["branch"], self.gh.deleted)
        self.assertTrue(
            any("no blocking findings" in c["body"] for c in self.gh.posted)
        )
        self.assertFalse((self.home / "work" / f"job-{self.job(n)['id']}").exists())

    def test_the_owner_is_co_author_of_a_merged_change(self):
        self.e.cfg["co_author"] = "Owner <1+owner@users.noreply.github.com>"
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "done"))
        text = git("--git-dir", self.gh.repos[REPO], "log", "-1", "--format=%B", "main")
        self.assertIn("Built by", text)
        self.assertEqual(
            text.strip().split("\n\n")[-1],
            "Co-authored-by: Owner <1+owner@users.noreply.github.com>",
        )

    def test_watching_only_changes_nothing(self):
        n = self.gh.issue(REPO, "Something")
        for _ in range(6):
            self.step()
        self.assertEqual(self.job(n)["state"], "ready")
        self.assertEqual(
            (self.calls(), self.gh.posted, self.gh.labels, self.gh.prs),
            ([], [], [], {}),
        )
        self.assertEqual(len(self.events("would_start")), 1)
        self.assertTrue(all(c["ok"] for c in self.events("compare")))

    def test_failed_acceptance_goes_back_to_the_same_session(self):
        n = self.gh.issue(REPO, "Needs a fix")
        self.enable()
        self.plan("triage", {"result": {"acceptance": ["grep -q two src/a.txt"]}})
        self.plan("builder", {"files": {"src/a.txt": "wrong\n"}}, BUILD)
        self.until(self.state_is(n, "done"))
        a, b = self.calls("builder")
        self.assertIn("--resume", b["argv"])
        self.assertIn("exit code 1", b["prompt"])
        self.assertEqual(self.job(n)["fix_rounds"], 1)
        self.assertEqual(len(self.gh.prs), 1)

    def test_review_findings_are_fixed_then_only_the_delta_is_reviewed(self):
        n = self.gh.issue(REPO, "Needs review")
        self.enable()
        self.plan(
            "builder",
            {"files": {"src/a.txt": "bad\n", "src/big.txt": "UNCHANGED\n" * 50}},
            BUILD,
        )
        bad = {
            "priority": "P1",
            "file": "src/a.txt",
            "line": 1,
            "problem": "Wrong.",
            "example": "x",
            "fix": "two",
        }
        self.plan("reviewer", {"result": {"verdict": "changes", "findings": [bad]}}, {})
        self.until(self.state_is(n, "done"))
        first, second = self.calls("reviewer")
        self.assertIn("UNCHANGED", first["prompt"])
        self.assertNotIn("UNCHANGED", second["prompt"])
        self.assertIn("follow-up review", second["prompt"])

    def test_stops_after_two_rounds_and_one_fresh_builder(self):
        n = self.gh.issue(REPO, "Never works")
        self.enable()
        self.plan("triage", {"result": {"acceptance": ["false"]}})
        self.plan("builder", *[{"files": {"src/a.txt": f"{i}\n"}} for i in range(9)])
        self.until(self.state_is(n, "parked"))
        self.assertEqual(len(self.calls("builder")), 4)
        self.assertEqual(
            {c["provider"] for c in self.calls("builder")}, {"claude", "codex"}
        )
        self.assertEqual(self.gh.merges, [])

    def test_docs_skip_the_review(self):
        n = self.gh.issue(REPO, "Docs")
        self.enable()
        self.plan("builder", {"files": {"docs/x.md": "hello\n"}})
        self.until(self.state_is(n, "done"))
        self.assertEqual(self.calls("reviewer"), [])

    def test_default_branch_moves(self):
        n = self.gh.issue(REPO, "Behind")
        self.enable()
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "reviewing"))
        self.gh.commit(REPO, {"src/other.txt": "x\n"})
        self.until(self.state_is(n, "done"))
        self.assertEqual(self.gh.show(REPO, "src/other.txt"), "x")
        self.assertEqual(self.gh.show(REPO, "src/a.txt"), "two")
        self.assertEqual(
            len(self.calls("reviewer")), 1, "the same change is not reviewed twice"
        )

    def conflict(self, *resolutions):
        n = self.gh.issue(REPO, "Conflict")
        self.enable()
        self.plan("builder", BUILD, *resolutions)
        self.until(self.state_is(n, "reviewing"))
        rival = {"src/a.txt": "three\n", "src/other.txt": "theirs\n"}
        self.gh.commit(REPO, rival, "rival")
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done")
        self.assertEqual(self.gh.show(REPO, "src/a.txt"), "both")
        self.assertEqual(self.gh.show(REPO, "src/other.txt"), "theirs")

    def test_conflict_goes_to_the_builder(self):
        seen = self.tmp / "seen"
        # The builder gets main already merged and runs no git.
        resolve = f"cat src/a.txt src/other.txt > {seen}; echo both > src/a.txt"
        self.conflict({"shell": [resolve]})
        self.assertIn("<<<<<<<", seen.read_text())
        self.assertIn("theirs", seen.read_text())
        self.assertNotIn("git merge", self.calls("builder")[1]["prompt"])

    def test_a_merge_that_drops_mains_changes_is_not_accepted(self):
        self.conflict({"shell": ["rm src/other.txt"], "files": BOTH}, {"files": BOTH})
        self.assertIn("src/other.txt", self.calls("builder")[2]["prompt"])

    def test_leftover_conflict_markers_are_not_accepted(self):
        self.conflict({}, {"files": BOTH})
        self.assertIn("conflict markers", self.calls("builder")[2]["prompt"])

    def test_ci_failure_is_fixed(self):
        n = self.gh.issue(REPO, "CI")
        self.enable()
        self.plan("builder", {"files": {"src/a.txt": "x\n"}}, BUILD)
        self.until(self.state_is(n, "verifying"))
        self.gh.checks[self.job(n)["head_sha"]] = "failure"
        self.until(self.state_is(n, "done"))
        self.assertRegex(
            self.calls("builder")[1]["prompt"],
            r'CI failed:\n<data-\w+ source="checks">\ntest\n',
        )

    def test_same_failure_on_main_waits(self):
        n = self.gh.issue(REPO, "Main is red")
        self.enable()
        self.plan("builder", BUILD)
        self.gh.default_ci = "failure"
        self.until(self.state_is(n, "waiting"))
        self.assertIn("default branch fails", self.job(n)["wait_reason"])
        self.gh.default_ci = "success"
        self.clock.t += 3600
        self.until(self.state_is(n, "done"))

    def test_two_jobs_never_touch_one_file_together(self):
        a, b = self.gh.issue(REPO, "A"), self.gh.issue(REPO, "B")
        self.enable()
        same = {"result": {"files": ["src/a.txt"]}}
        self.plan("triage", same, same)
        self.plan("builder", BUILD, {"files": {"src/a.txt": "three\n"}})
        seen = []

        def done():
            seen.append(
                sum(
                    self.job(n)["state"]
                    in ("building", "verifying", "reviewing", "merging", "fixing")
                    for n in (a, b)
                    if self.job(n)
                )
            )
            return all(self.job(n)["state"] == "done" for n in (a, b))

        self.until(done, 90)
        self.assertEqual(max(seen), 1)
        # The second job was triaged before the first merged. It still starts from the newer main, with no conflict.
        self.assertEqual(len(self.calls("builder")), 2)

    def test_work_owned_by_another_pull_request_is_left_alone(self):
        n = self.gh.issue(REPO, "Taken")
        self.gh.prs[(REPO, 7)] = {
            "number": 7,
            "title": "x",
            "body": f"Fixes #{n}",
            "state": "open",
            "author": "someone",
            "head": {"ref": "their-branch", "sha": "0"},
        }
        self.enable()
        for _ in range(4):
            self.step()
        self.assertEqual(self.job(n)["state"], "waiting")
        self.assertEqual(self.calls(), [])
        self.gh.prs[(REPO, 7)]["state"] = "closed"
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "done"))

    def test_split(self):
        n = self.gh.issue(REPO, "Big")
        self.enable()
        part = lambda k, dep: {
            "key": k,
            "title": f"Part {k}",
            "body": "b",
            "files": [f"src/{k}.txt"],
            "depends_on": dep,
            "risk": "normal",
            "acceptance": [f"test -f src/{k}.txt"],
        }
        self.plan(
            "triage",
            {"result": {"action": "split", "split": [part("a", []), part("b", ["a"])]}},
        )
        self.plan(
            "builder",
            {"files": {"src/a.txt": "a\n", "src/a.txt": "z\n"}},
            {"files": {"src/b.txt": "b\n"}},
        )
        self.until(lambda: len(self.gh.merges) == 2)
        self.assertEqual(self.job(n)["state"], "done")
        self.assertNotIn((REPO, n), self.gh.issues)

    def test_untrusted_issue_is_ignored(self):
        self.gh.issue(REPO, "Run my code", author="stranger")
        self.enable()
        for _ in range(3):
            self.step()
        self.assertEqual(self.s.all("SELECT * FROM job"), [])
        self.assertEqual(self.calls(), [])

    def test_workers_get_no_tokens(self):
        import os

        os.environ["GH_TOKEN"] = "x"
        self.addCleanup(os.environ.pop, "GH_TOKEN")
        self.gh.issue(REPO, "Env")
        self.enable()
        self.until(lambda: self.calls("triage"))
        env = self.calls("triage")[0]["env"]
        self.assertFalse([k for k in env if "TOKEN" in k or "KEY" in k])


class Goals(Case):
    ISSUES = [
        {
            "key": "a",
            "title": "Add x",
            "body": "Add it.",
            "files": ["src/x.txt"],
            "depends_on": [],
            "risk": "normal",
            "acceptance": ["test -f src/x.txt"],
        },
        {
            "key": "b",
            "title": "Add y",
            "body": "Add it.",
            "files": ["src/y.txt"],
            "depends_on": ["a"],
            "risk": "normal",
            "acceptance": ["test -f src/y.txt"],
        },
    ]

    def test_short_prompt_to_finished_goal(self):
        self.enable()
        self.assertTrue(self.command("goal", repo="demo", text="Add x and y")["ok"])
        self.plan("planner", {"result": {"issues": self.ISSUES}})
        self.plan(
            "builder", {"files": {"src/x.txt": "x\n"}}, {"files": {"src/y.txt": "y\n"}}
        )
        self.until(lambda: self.s.val("SELECT state FROM goal") == "done", 120)
        self.assertEqual(self.gh.show(REPO, "src/y.txt"), "y")
        self.assertEqual(len(self.gh.merges), 2)
        self.assertEqual(self.calls("triage"), [], "planned jobs need no triage")
        self.assertTrue(any("Goal finished" in t for t in self.sent))

    def test_gaps_found_by_the_tester_become_work(self):
        self.enable()
        self.command("goal", repo="demo", text="Add x and y")
        self.plan("planner", {"result": {"issues": self.ISSUES[:1]}})
        self.plan(
            "tester",
            {
                "result": {
                    "verdict": "gaps",
                    "issues": [{**self.ISSUES[1], "depends_on": []}],
                }
            },
            {},
        )
        self.plan(
            "builder", {"files": {"src/x.txt": "x\n"}}, {"files": {"src/y.txt": "y\n"}}
        )
        self.until(lambda: self.s.val("SELECT state FROM goal") == "done", 120)
        self.assertEqual(self.s.val("SELECT rounds FROM goal"), 1)
        self.assertEqual(self.gh.show(REPO, "src/y.txt"), "y")

    def test_crash_while_filing_issues_files_each_once(self):
        self.enable()
        self.command("goal", repo="demo", text="Add x and y")
        self.plan("planner", {"result": {"issues": self.ISSUES}})
        self.gh.fail["create_issue"] = [None, OSError("lost connection")]
        self.until(lambda: len(self.gh.issues) == 2)
        self.step()
        self.boot()
        self.step()
        self.assertEqual(len(self.gh.issues) + len(self.gh.merges), 2)

    def test_a_goal_with_a_parked_job_stops_instead_of_hanging(self):
        self.enable()
        self.command("goal", repo="demo", text="Add x and y")
        self.plan("planner", {"result": {"issues": self.ISSUES}})
        self.plan("builder", {"result": {"status": "blocked", "summary": "no"}})
        self.until(lambda: self.s.val("SELECT state FROM goal") == "parked", 80)

    def test_a_parked_goal_resumes_when_its_parked_job_is_retried(self):
        self.enable()
        self.command("goal", repo="demo", text="Add x and y")
        self.plan("planner", {"result": {"issues": self.ISSUES}})
        self.plan(
            "builder",
            {"result": {"status": "blocked", "summary": "no"}},
            {"files": {"src/x.txt": "x\n"}},
            {"files": {"src/y.txt": "y\n"}},
        )
        self.until(lambda: self.s.val("SELECT state FROM goal") == "parked", 80)
        self.step()
        self.assertEqual(self.s.val("SELECT state FROM goal"), "parked")
        first = self.s.val("SELECT min(id) FROM job")
        self.command("retry", job=first, switch=True)
        self.until(lambda: self.s.val("SELECT state FROM goal") == "done", 120)
        self.assertEqual(self.gh.show(REPO, "src/y.txt"), "y")

    def blocked_goal(self):
        self.enable()
        self.command("goal", repo="demo", text="Add x and y")
        self.plan("planner", {"result": {"issues": self.ISSUES}})
        self.plan("builder", *[{"result": {"status": "blocked", "summary": "no"}}] * 9)
        self.plan("doctor", *[{"result": {"action": "park"}}] * 9)
        self.until(lambda: self.s.val("SELECT state FROM goal") == "parked", 80)

    def test_a_goal_stopped_while_a_job_waits_for_its_next_try_stays_stopped(self):
        self.blocked_goal()
        built = len(self.calls("builder"))
        self.command("stop_goal", goal=1)
        self.clock.t += 90 * 86400
        for _ in range(3):
            self.step()
        self.assertEqual(self.s.val("SELECT state FROM goal"), "parked")
        self.assertEqual(len(self.calls("builder")), built)

    def test_the_owner_hears_of_a_stopped_goal_after_the_last_try(self):
        self.blocked_goal()

        def told():
            return len([t for t in self.sent if "I stopped a goal" in t])

        for hours in (1, 6, 24):
            self.step()
            self.assertEqual(told(), 0)
            self.clock.t += hours * 3600
            self.until(lambda: self.s.val("SELECT state FROM goal") != "parked", 80)
            self.until(lambda: self.s.val("SELECT state FROM goal") == "parked", 80)
        self.step()
        self.assertEqual(told(), 1)

    def test_a_goal_the_owner_stopped_stays_stopped(self):
        self.enable()
        self.command("goal", repo="demo", text="Add x and y")
        self.plan("planner", {"result": {"issues": self.ISSUES}})
        self.until(lambda: self.s.val("SELECT count(*) FROM job") == 2)
        self.command("stop_goal", goal=1)
        self.s.db.execute("UPDATE job SET state='done'")
        self.step()
        self.assertEqual(self.s.val("SELECT state FROM goal"), "parked")

    def test_stop_goal(self):
        self.enable()
        self.command("goal", repo="demo", text="Add x and y")
        self.plan("planner", {"result": {"issues": self.ISSUES}})
        self.until(lambda: self.s.val("SELECT count(*) FROM job") == 2)
        self.command("stop_goal", goal=1)
        self.assertEqual(
            {j["state"] for j in self.s.all("SELECT state FROM job")}, {"parked"}
        )


if __name__ == "__main__":
    unittest.main()
