"""Stopping, retrying and filing work: each case is one way a job used to go wrong."""

import json
import unittest

from foreman import goals, workers
from foreman.github import GitHubError

from .harness import BUILD, REPO, Case

PART = {
    "body": "Do it.",
    "files": ["src/a.txt"],
    "depends_on": [],
    "risk": "normal",
    "acceptance": ["test -d src"],
}
A = {**PART, "key": "a", "title": "Add a"}
B = {**PART, "key": "b", "title": "Add b", "files": ["src/b.txt"], "depends_on": ["a"]}
C = {**PART, "key": "c", "title": "Add c", "files": ["src/c.txt"]}


class Closed(Case):
    def check_stopped(self, state, hold=False):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        if hold:  # a paused Foreman reviews the job and leaves it waiting to merge
            self.until(self.state_is(n, "reviewing"))
            self.s.meta("paused", "test")
        self.until(self.state_is(n, state))
        del self.gh.issues[(REPO, n)]
        self.e.poll_at.pop("sync", None)
        self.e.sync()
        self.assertEqual(self.job(n)["state"], "done")
        self.assertEqual(self.live(), [])
        self.s.meta("paused", "")
        for _ in range(4):
            self.step()
        self.assertEqual(self.gh.merges, [])

    def test_while_building(self):
        self.check_stopped("building")

    def test_while_verifying(self):
        self.check_stopped("verifying")

    def test_while_reviewing(self):
        self.check_stopped("reviewing")

    def test_while_merging(self):
        self.check_stopped("merging", hold=True)

    def test_the_jobs_own_merge_is_still_recorded(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.gh.fail["merge_after"] = [GitHubError("no reply")]
        self.until(lambda: self.gh.merges)
        self.e.poll_at.pop("sync", None)
        self.e.sync()
        self.assertEqual(self.job(n)["state"], "done")
        self.assertEqual(len(self.events("merged")), 1)


class Retry(Case):
    def test_switch_during_a_review_starts_a_new_builder(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD, {"files": {"src/a.txt": "three\n"}})
        self.plan("reviewer", {"hang": 30})
        self.until(lambda: any(a["role"] == "reviewer" for a in self.live()))
        out = self.command("retry", job=self.job(n)["id"], switch=True)
        self.assertTrue(out["ok"], out)
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done")
        self.assertEqual(len(self.calls("builder")), 2)

    def test_a_stopped_result_is_not_applied_after_a_retry(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD, BUILD)
        self.until(lambda: any(a["role"] == "builder" for a in self.live()))
        self.s.meta("github_pause", self.s.now() + 3600)
        self.step()
        self.assertTrue(self.s.val("SELECT 1 FROM meta WHERE k LIKE 'apply:%'"))
        jid = self.job(n)["id"]
        self.command("park", job=jid)
        self.command("retry", job=jid)
        self.assertIsNone(self.s.val("SELECT 1 FROM meta WHERE k LIKE 'apply:%'"))

    def test_a_waiting_job_wakes(self):
        n = self.gh.issue(REPO, "Later")
        self.enable()
        jid = self.job(n)["id"]
        self.s.move(jid, "waiting", "usage limit", wake_at=self.s.now() + 9999)
        self.command("retry", job=jid)
        self.assertEqual(self.job(n)["state"], "ready")

    def test_a_pushed_branch_with_no_pull_request_can_be_pushed_again(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD, {"files": {"src/a.txt": "three\n"}})
        self.gh.fail["create_pr"] = [GitHubError("no", 422) for _ in range(5)]
        self.until(self.state_is(n, "parked"))
        self.command("retry", job=self.job(n)["id"])
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done", self.job(n)["wait_reason"])
        self.assertEqual(self.gh.show(REPO, "src/a.txt"), "three")

    def test_a_question_left_for_the_decider_is_withdrawn(self):
        n = self.gh.issue(REPO, "Ask")
        self.enable()
        jid = self.job(n)["id"]
        self.s.ask(
            "Which?", [{"label": "A", "action": "answer"}], "A", "other", {}, jid
        )
        self.s.set_ctx(jid, pending="decider")
        self.command("retry", job=jid)
        self.assertIsNone(self.s.val("SELECT 1 FROM decision WHERE answer IS NULL"))


class Commands(Case):
    def test_wildcards_in_a_name_match_nothing_else(self):
        self.gh.add_repo("me/data-tools", {"a": "1\n"})
        self.gh.add_repo("me/data_tools", {"a": "1\n"})
        self.e.sync()
        self.command("pause", repo="data_tools")
        paused = self.s.all("SELECT full_name FROM repo WHERE paused IS NOT NULL")
        self.assertEqual([r["full_name"] for r in paused], ["me/data_tools"])
        self.assertFalse(self.command("pause", repo="x" * 60_000)["ok"])

    def test_a_disabled_repository_gets_no_push(self):
        self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.until(lambda: any(a["role"] == "builder" for a in self.live()))
        self.command("enable", repo="demo", on=False)
        for _ in range(4):
            self.step()
        self.assertEqual(self.gh.prs, {})

    def test_a_renamed_repository_stays_disabled(self):
        self.e.sync()
        self.command("enable", repo="demo", on=False)
        with self.s.tx():
            self.e.renamed(7, REPO)
            self.e.renamed(7, "me/renamed")
        self.assertIsNotNone(self.s.meta("off:me/renamed"))
        names = self.s.all("SELECT full_name FROM repo")
        self.assertEqual([r["full_name"] for r in names], ["me/renamed"])


class Labels(Case):
    def sync_again(self):
        self.e.poll_at.pop("sync", None)
        self.e.sync()

    def test_bot_stop_stops_a_goal(self):
        n = self.gh.issue(REPO, "Big", labels=["build:goal"])
        self.enable()
        self.sync_again()
        self.gh.issues[(REPO, n)]["labels"].append("bot:stop")
        self.sync_again()
        self.assertEqual(self.s.val("SELECT state FROM goal"), "parked")

    def test_a_goal_label_added_late_takes_the_job_over(self):
        n = self.gh.issue(REPO, "Big")
        self.enable()
        self.gh.issues[(REPO, n)]["labels"].append("build:goal")
        self.sync_again()
        self.assertIsNone(
            self.s.val("SELECT 1 FROM job WHERE issue_number=? AND state!='parked'", n)
        )
        self.assertEqual(self.s.val("SELECT count(*) FROM goal"), 1)


class Plans(Case):
    def goal(self, issues):
        self.enable()
        self.plan("planner", {"result": {"issues": issues}})
        self.command("goal", repo="demo", text="Build it")

    def test_nothing_starts_before_the_dependencies_are_recorded(self):
        down = [GitHubError("502", 502) for _ in range(3)]
        self.gh.fail["create_issue"] = [None, None, *down]
        self.goal([A, B, C])
        self.until(lambda: self.gh.fail["create_issue"] == [])
        self.assertEqual([x for x in self.live() if x["job_id"]], [])
        self.assertEqual(self.calls("builder"), [])

    def test_a_refused_issue_parks_the_goal(self):
        self.gh.fail["create_issue"] = [GitHubError("too long", 422) for _ in range(50)]
        self.goal([A])
        self.until(lambda: self.s.val("SELECT state FROM goal") == "parked", limit=120)
        self.assertEqual(len(self.gh.fail["create_issue"]), 45)
        self.step()
        self.assertTrue(any("I stopped a goal" in t for t in self.sent))

    def test_a_paused_repository_holds_its_goals(self):
        self.enable()
        self.command("pause", repo="demo")
        self.command("goal", repo="demo", text="Build it")
        for _ in range(3):
            self.step()
        self.assertEqual(self.calls("planner"), [])

    def test_an_adopted_issue_loses_its_triage(self):
        self.enable()
        jid = self.s.insert(
            "job",
            repo_id=1,
            issue_number=500,
            title="Add a",
            risk="normal",
            state="ready",
            state_since=self.s.now(),
        )
        self.s.start_attempt("triage", "claude", "m", "h", 60, job_id=jid)
        self.gh.find_issue = lambda *a: 500
        goals.file_one(self.e, REPO, 1, {**A, "risk": "high"}, "mark", None)
        self.assertEqual(self.live(), [])
        self.assertEqual(self.s.job(jid)["risk"], "high")


class Broken(Case):
    def test_a_nested_value_outside_the_schema_is_refused(self):
        spec = json.loads(workers.schema("planner").read_text())
        good = {
            "summary": "s",
            "contradictions": [],
            "assumptions": [],
            "design": "",
            "acceptance": [],
            "issues": [A],
        }
        self.assertTrue(workers.check_shape(good, spec))
        bad = {**good, "issues": [{**A, "risk": "medium"}]}
        self.assertFalse(workers.check_shape(bad, spec))

    def test_one_jobs_error_does_not_end_the_round(self):
        first = self.gh.issue(REPO, "First")
        self.enable()
        real = self.e.try_start

        def boom(job, busy):
            if job["issue_number"] == first:
                raise TypeError("odd value")
            return real(job, busy)

        self.e.try_start = boom
        second = self.gh.issue(REPO, "Second")
        self.e.poll_at.pop("sync", None)
        self.plan("builder", BUILD)
        self.until(self.state_is(second, "done"))


if __name__ == "__main__":
    unittest.main()
