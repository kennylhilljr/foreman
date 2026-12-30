"""Faults from a live run: cut-short CI, conflicting pull requests, package caches and retrying parked jobs."""

import json
from pathlib import Path
from unittest import mock

from foreman import workers
from foreman.github import GitHub

from .harness import BUILD, REPO, Case


class CutShort(Case):
    def verifying(self, ci="cancelled"):
        n = self.gh.issue(REPO, "CI")
        self.enable()
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "verifying"))
        self.gh.checks[self.job(n)["head_sha"]] = ci
        return n

    def hours(self, count, step=600):
        for _ in range(int(count * 3600 / step)):
            self.step(step)

    def test_a_cancelled_run_is_asked_for_again_and_never_parks_the_job(self):
        n = self.verifying()
        self.hours(20)
        job = self.job(n)
        self.assertEqual((job["state"], job["fix_rounds"]), ("verifying", 0))
        self.assertEqual([c["role"] for c in self.calls()], ["triage", "builder"])
        # Slower and slower: the last wait is two hours.
        self.assertTrue(6 <= len(self.gh.reruns) <= 15, len(self.gh.reruns))
        self.assertEqual(len([t for t in self.sent if "keeps being cancelled" in t]), 1)
        self.gh.checks[job["head_sha"]] = "success"
        self.until(self.state_is(n, "done"))

    def test_the_first_waits_grow(self):
        self.verifying()
        times = []
        for _ in range(200):
            before = len(self.gh.reruns)
            self.step(30)
            if len(self.gh.reruns) > before:
                times.append(self.clock.t)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertEqual(gaps, sorted(gaps))
        self.assertGreater(gaps[-1], gaps[0] * 2)

    def test_a_failure_without_a_log_is_fetched_again(self):
        n = self.verifying("failure")
        self.gh.log = ""
        self.step()
        self.assertEqual(self.job(n)["state"], "verifying")
        self.gh.log = "the real error"
        self.until(lambda: len(self.calls("builder")) == 2)
        self.assertIn("the real error", self.calls("builder")[1]["prompt"])

    def test_a_log_that_never_comes_still_reaches_the_builder(self):
        self.verifying("failure")
        self.gh.log = ""
        self.until(lambda: len(self.calls("builder")) == 2)
        self.assertIn("did not return the log", self.calls("builder")[1]["prompt"])

    def test_a_cancelled_dependency_update_is_run_again_and_then_merged(self):
        self.enable()
        self.gh.commit(REPO, {"package.json": "{}\n"})
        head = self.gh.sha(REPO)
        self.gh.prs[(REPO, 7)] = pr = {
            "number": 7,
            "title": "Bump x from 1.0 to 1.1",
            "body": "",
            "state": "open",
            "author": "dependabot[bot]",
            "ci": "failure",
            "head": {"ref": "main", "sha": head, "repo": {"full_name": REPO}},
        }
        self.gh.files[(REPO, 7)] = ["package.json"]
        self.gh.checks[head] = "cancelled"
        self.hours(1)
        self.assertTrue(self.gh.reruns)
        self.assertEqual(self.gh.merges, [])
        pr["ci"], self.gh.checks[head] = "success", "success"
        self.gh.merge = mock.Mock(return_value="x")
        self.hours(1)
        self.gh.merge.assert_called_once()

    def test_retry_after_a_cancelled_run_needs_no_builder(self):
        n = self.verifying()
        self.until(lambda: self.job(n)["ctx"].get("verified"))
        self.e.park(
            self.job(n), "no_change: the builder finished without changing any file"
        )
        said = self.command("retry", job=self.job(n)["id"])
        self.assertIn("without a builder", said["text"])
        self.assertEqual(self.job(n)["state"], "verifying")
        self.hours(1)
        self.assertTrue(self.gh.reruns)
        self.assertEqual(len(self.calls("builder")), 1)

    def test_retry_runs_the_checks_again_when_they_were_at_fault(self):
        n = self.verifying("success")
        self.s.set_ctx(
            self.job(n)["id"],
            verified=None,
            failure="blocked",
            feedback="A command failed with exit code 1 when the controller ran it.",
        )
        self.e.park(self.job(n), "the machine has no pytest")
        said = self.command("retry", job=self.job(n)["id"])
        self.assertIn("run its checks again", said["text"])
        self.until(self.state_is(n, "done"))
        self.assertEqual(len(self.calls("builder")), 1)

    def test_retry_runs_the_checks_again_after_foreman_tried_by_itself(self):
        n = self.verifying("success")
        self.s.set_ctx(
            self.job(n)["id"],
            verified=None,
            failure="blocked",
            feedback="This job has stopped 2 times. Do not repeat the last approach.\n"
            "A command failed with exit code 1 when the controller ran it.",
        )
        self.e.park(self.job(n), "the submodule was not checked out")
        said = self.command("retry", job=self.job(n)["id"])
        self.assertIn("run its checks again", said["text"])
        self.until(self.state_is(n, "done"))
        self.assertEqual(len(self.calls("builder")), 1)

    def test_retry_tests_a_commit_its_builder_calls_finished(self):
        n = self.verifying("success")
        self.s.set_ctx(
            self.job(n)["id"],
            verified=None,
            failure="no_change",
            feedback="Decision: accept this one failure.",
        )
        self.e.park(self.job(n), "the work is already committed")
        said = self.command("retry", job=self.job(n)["id"])
        self.assertIn("run its checks again", said["text"])
        self.until(self.state_is(n, "done"))
        self.assertEqual(len(self.calls("builder")), 1)

    def test_retry_of_a_builder_blocked_on_something_else_needs_a_builder(self):
        n = self.verifying("success")
        self.s.set_ctx(
            self.job(n)["id"],
            verified=None,
            failure="blocked",
            feedback="Decision: use the second design.",
        )
        self.e.park(self.job(n), "the design was not chosen")
        self.command("retry", job=self.job(n)["id"])
        self.assertEqual(self.job(n)["state"], "fixing")


class Rerun(Case):
    def test_only_a_finished_run_is_asked_for_again(self):
        gh = GitHub(self.cfg)
        status, posted = {"1": "completed", "2": "in_progress", "3": "completed"}, []
        gh.read = lambda path: {"status": status[path.rsplit("/", 1)[1]]}
        gh.token = lambda repo, **perms: self.assertEqual(perms, {"actions": "write"})
        gh._call = lambda method, path, auth, body=None: posted.append(path)
        url = "https://github.com/me/demo/actions/runs/{}/job/{}"
        urls = [url.format(*x) for x in ((1, 10), (2, 20), (3, 30), (3, 31))]
        self.assertEqual(gh.rerun(REPO, [*urls, "", "https://ci.example/9"]), 2)
        self.assertEqual(
            posted,
            [
                "/repos/me/demo/actions/jobs/10/rerun",
                "/repos/me/demo/actions/runs/3/rerun",
            ],
        )


class Conflicting(Case):
    CI = {".github/workflows/ci.yml": "on: pull_request\n"}

    def stuck(self, *resolutions):
        self.gh.commit(REPO, self.CI)
        n = self.gh.issue(REPO, "Conflict")
        self.enable()
        self.plan("builder", BUILD, *resolutions)
        self.until(self.state_is(n, "verifying"))
        head = self.job(n)["head_sha"]
        self.gh.checks[head] = "none"
        self.pr = self.gh.prs[(REPO, self.job(n)["pr_number"])]
        return n

    def test_a_conflict_is_resolved_instead_of_waiting_for_ci(self):
        n = self.stuck({"files": {"src/a.txt": "both\n"}})
        self.gh.commit(REPO, {"src/a.txt": "three\n"}, "rival")
        self.pr["mergeable"] = None
        for _ in range(8):
            self.step()
        self.assertEqual(len(self.calls("builder")), 1, "GitHub has not said yet")
        self.pr["mergeable"] = False
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done")
        self.assertEqual(self.gh.show(REPO, "src/a.txt"), "both")
        self.assertEqual(
            (self.job(n)["fix_rounds"], self.job(n)["ctx"]["conflicts"]), (0, 1)
        )
        self.assertEqual(self.calls("doctor"), [])

    def test_a_moved_default_branch_is_brought_in(self):
        n = self.stuck()
        self.gh.commit(REPO, {"src/other.txt": "x\n"})
        self.pr["mergeable"] = True
        self.until(self.state_is(n, "done"), 90)
        self.assertEqual(self.calls("doctor"), [])

    def test_no_ci_for_another_reason_still_reaches_the_doctor(self):
        self.stuck()
        self.pr["mergeable"] = True
        self.plan("doctor", {"result": {"action": "park"}})
        self.until(lambda: self.calls("doctor"))


class Caches(Case):
    def test_builders_get_a_writable_cache_of_their_own(self):
        n = self.gh.issue(REPO, "Native")
        self.enable()
        self.plan("builder", BUILD)
        self.until(lambda: self.calls("builder"))
        call = self.calls("builder")[0]
        cache = str(self.home / "cache" / "jobs" / str(self.job(n)["id"]))
        self.assertEqual(call["caches"]["npm_config_devdir"], cache + "/node-gyp")
        self.assertEqual(call["caches"]["npm_config_cache"], cache + "/npm")
        self.assertIn(cache, " ".join(call["argv"]))
        self.until(self.state_is(n, "done"))
        self.assertFalse(Path(cache).exists())

    def test_both_sandboxes_allow_the_cache_and_node_headers(self):
        claude = workers.claude_cmd(
            self.cfg, "builder", "m", "s", False, self.tmp, self.tmp / "c"
        )
        sandbox = json.loads(claude[claude.index("--settings") + 1])["sandbox"]
        self.assertEqual(sandbox["filesystem"]["allowWrite"], [str(self.tmp / "c")])
        self.assertIn("nodejs.org", sandbox["network"]["allowedDomains"])
        codex = " ".join(workers.codex_profile("builder", self.tmp / "c"))
        self.assertIn(f'"{self.tmp / "c"}" = "write"', codex)

    def test_verify_fetches_node_headers_while_online(self):
        self.gh.commit(REPO, {"package-lock.json": "{}\n"})
        self.gh.issue(REPO, "Native")
        self.enable()
        self.plan("builder", BUILD)
        specs = lambda: list((self.home / "runs").glob("*/verify.json"))
        self.until(specs)
        spec = json.loads(specs()[0].read_text())
        self.assertIn('node-gyp.js" install', spec["setup"][1])


class Retry(Case):
    def test_uncommitted_work_survives_a_retry_after_main_moved(self):
        n = self.gh.issue(REPO, "Half done")
        self.enable()
        self.plan(
            "builder",
            {"files": {"src/kept.txt": "work\n"}, "result": {"status": "blocked"}},
            {},
        )
        self.plan("doctor", {"result": {"action": "park"}})
        self.until(self.state_is(n, "parked"))
        base = self.job(n)["base_sha"]
        self.gh.commit(REPO, {"src/other.txt": "theirs\n"})
        said = self.command("retry", job=self.job(n)["id"])
        self.assertIn("uncommitted work", said["text"])
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done")
        self.assertEqual(self.job(n)["base_sha"], base)
        self.assertEqual(self.gh.show(REPO, "src/kept.txt"), "work")
        self.assertEqual(self.gh.show(REPO, "src/other.txt"), "theirs")
