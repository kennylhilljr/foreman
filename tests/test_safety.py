"""The memory limit, the token spike pause, the owner marker and the rebuild command."""

import base64
import json
import os
import shutil
import subprocess
import time
import unittest
from unittest import mock

from foreman import (
    budgets,
    daemon,
    inbox,
    marker,
    outbox,
    rebuild,
    watch,
    workers,
)
from foreman.git import Repo, Unreachable
from foreman.github import BOT, GitHub, GitHubError

from .harness import BUILD, REPO, Case

DAY = 86400


class Started(Case):
    def start_one(self):
        """A repository just turned on is read once before its first worker starts."""
        self.e.tick()
        self.clock.t += 20
        self.e.tick()
        self.assertEqual(len(self.live()), 1)


class Memory(Started):
    def test_a_worker_over_the_limit_is_stopped(self):
        self.gh.issue(REPO, "Eat memory")
        self.enable()
        self.plan("triage", {"hang": 60})
        self.start_one()
        a = self.live()[0]
        with mock.patch("foreman.workers.tree", return_value=([a["pid"]], 6145)):
            self.clock.t += 20
            self.e.tick()
        a = self.s.one("SELECT * FROM attempt WHERE id=?", a["id"])
        self.assertEqual((a["state"], a["error_class"]), ("killed", "memory"))
        self.assertFalse(workers.alive(a["pid"], self.e.run_dir(a["id"])))

    def test_a_worker_under_the_limit_carries_on(self):
        self.gh.issue(REPO, "Stay small")
        self.enable()
        self.plan("triage", {"hang": 60})
        self.start_one()
        with mock.patch("foreman.workers.tree", return_value=([], 6143)):
            self.clock.t += 20
            self.e.tick()
        self.assertEqual(len(self.live()), 1)

    def test_a_child_in_a_session_of_its_own_is_stopped_too(self):
        self.gh.issue(REPO, "Eat memory in a child")
        self.enable()
        self.plan("triage", {"child": True, "hang": 60})
        self.start_one()
        file = self.plan_dir / "child"
        self.wait_for(lambda: file.exists() and file.read_text())
        child = int(file.read_text())
        self.cfg["worker_max_mb"] = 1
        self.clock.t += 20
        self.e.tick()
        self.assertEqual(self.s.val("SELECT error_class FROM attempt"), "memory")

        def gone():
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return True

        self.wait_for(gone)

    def test_a_failed_measurement_is_recorded(self):
        self.gh.issue(REPO, "Hide from ps")
        self.enable()
        self.plan("triage", {"hang": 60})
        self.start_one()
        with mock.patch("foreman.workers.tree", return_value=None):
            for _ in range(2):
                self.clock.t += 20
                self.e.tick()
        self.assertEqual(len(self.live()), 1)
        self.assertEqual(len(self.events("memory_unknown")), 1)

    def test_no_answer_from_ps_is_not_zero_memory(self):
        for effect in (
            subprocess.TimeoutExpired("ps", 10),
            [subprocess.CompletedProcess([], 1, "", "")],
        ):
            with mock.patch("foreman.workers.subprocess.run", side_effect=effect):
                self.assertIsNone(workers.tree(10))

    def wait_for(self, test):
        end = time.time() + 20
        while not test():
            self.assertLess(time.time(), end)
            time.sleep(0.05)

    def test_the_tree_holds_grandchildren_in_other_groups(self):
        table = (
            "10 1 10 1024\n11 10 10 2048\n12 11 12 1024\n13 12 12 1024\n99 1 99 9999\n"
        )
        done = subprocess.CompletedProcess([], 0, table, "")
        with mock.patch("foreman.workers.subprocess.run", return_value=done):
            pids, mb = workers.tree(10)
        self.assertEqual((sorted(pids), mb), ([10, 11, 12, 13], 5))


class Spike(Case):
    def use(self, days_ago, tokens, provider="claude"):
        self.s.insert(
            "attempt",
            role="builder",
            provider=provider,
            model="m",
            host="h",
            state="succeeded",
            fence=1,
            lease_until=0,
            input_tokens=tokens,
            started_at=self.s.now() - days_ago * DAY,
        )

    def week(self, tokens=30_000_000):
        for d in range(1, 9):
            self.use(d, tokens)

    def test_three_times_the_average_trips(self):
        self.week()
        self.use(0, 89_000_000)
        self.assertIsNone(budgets.spike(self.s, self.cfg))
        self.use(0, 1_000_000)
        self.assertEqual(budgets.spike(self.s, self.cfg), (90_000_000, 30_000_000))

    def test_a_history_under_a_week_has_no_average(self):
        self.use(3, 1_000_000)
        self.use(0, 90_000_000)
        self.assertIsNone(budgets.spike(self.s, self.cfg))
        self.use(8, 1_000_000)
        self.assertIsNotNone(budgets.spike(self.s, self.cfg))

    def test_a_small_day_is_no_spike(self):
        self.week(1000)
        self.use(0, 1_000_000)
        self.assertIsNone(budgets.spike(self.s, self.cfg))

    def test_new_builds_wait_and_the_owner_hears_once(self):
        self.week()
        self.use(0, 95_000_000)
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        for _ in range(3):
            self.step()
        self.assertEqual(self.live(), [])
        self.assertIn("three times", self.job(n)["wait_reason"])
        self.assertEqual(sum("three times" in t for t in self.sent), 1)
        self.plan("builder", BUILD)
        self.assertIn("rest of today", self.command("resume")["text"])
        self.until(self.state_is(n, "done"))

    def test_a_resume_right_after_a_restart_counts(self):
        self.week()
        self.use(0, 95_000_000)
        self.boot()
        self.assertIn("rest of today", self.command("resume")["text"])
        self.e.check_spike()
        self.assertIsNone(self.e.spike)

    def test_a_goal_is_planned_only_after_a_resume(self):
        self.week()
        self.use(0, 95_000_000)
        self.enable()
        self.command("goal", repo=REPO, text="Do a thing")
        for _ in range(3):
            self.step()
        self.assertEqual(self.calls("planner"), [])
        self.command("resume")
        self.until(lambda: self.calls("planner"))

    def test_work_under_way_still_finishes(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "verifying"))
        self.week()
        self.use(0, 95_000_000)
        self.until(self.state_is(n, "done"))


class Marker(Started):
    config = {"marker_repo": REPO}

    def test_a_free_marker_is_claimed_and_kept(self):
        self.e.tick()
        self.assertEqual(self.gh.holder, "this-mac")
        self.boot()
        self.e.tick()
        self.assertTrue(self.e.owner)

    def test_a_second_mac_watches_and_changes_nothing(self):
        self.gh.holder = "other-mac"
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.s.send("k", "comment", repo=REPO, number=n, body="x")
        with mock.patch("foreman.daemon.rollout.run") as rolled:
            for _ in range(3):
                daemon.once(self.e)
                self.clock.t += 200
        self.assertEqual(self.job(n)["state"], "ready")
        self.assertEqual(self.calls(), [])
        self.assertEqual((self.gh.posted, self.gh.labels), ([], []))
        rolled.assert_not_called()
        self.assertEqual(self.gh.holder, "other-mac")
        self.assertEqual(len(self.events("standby")), 1)
        self.assertGreater(int(self.s.meta("last_sync")), 0)
        self.assertFalse(self.command("pause")["ok"])

    def test_the_owner_moves_the_role(self):
        self.gh.holder = "other-mac"
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.e.tick()
        self.plan("builder", BUILD)
        reply = self.command("own")
        self.assertTrue(reply["ok"])
        self.assertIn("nothing more is needed", reply["text"])
        self.assertIn("Move to a Mac Studio", reply["text"])
        self.assertEqual(self.gh.holder, "this-mac")
        self.e.tick()
        self.assertEqual(self.calls(), [], "the other Mac gets time to stop")
        self.until(self.state_is(n, "done"))

    def test_a_mac_that_loses_the_marker_stops_its_workers(self):
        self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("triage", {"hang": 60})
        self.start_one()
        a = self.live()[0]
        self.gh.holder = "other-mac"
        self.clock.t += 61
        self.e.tick()
        self.assertFalse(workers.alive(a["pid"], self.e.run_dir(a["id"])))
        # Ended by Foreman itself, so its provider is not blamed.
        a = self.s.one("SELECT * FROM attempt WHERE id=?", a["id"])
        self.assertEqual((a["state"], a["error_class"]), ("killed", "stopped"))

    def test_a_lost_answer_does_not_skip_the_wait(self):
        self.gh.holder = "other-mac"
        self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.e.tick()
        real = self.gh.set_marker

        def lost(*a):
            real(*a)
            raise GitHubError("the reply was lost")

        with mock.patch.object(self.gh, "set_marker", lost):
            self.assertFalse(self.command("own")["ok"])
        self.assertEqual(self.gh.holder, "this-mac")
        self.clock.t += 61
        self.e.tick()
        self.assertFalse(self.e.owns())
        self.assertIn("three minutes", self.command("pause")["text"])
        self.clock.t += marker.HANDOVER
        self.assertTrue(self.e.owns())

    def test_a_command_during_the_wait_does_not_end_it(self):
        self.gh.holder = "other-mac"
        self.e.tick()
        for cmd in ("own", "pause"):
            inbox.put(self.home, cmd, "owner", "cli")
        inbox.drain(self.e)
        self.assertEqual(self.gh.holder, "this-mac")
        self.assertFalse(self.e.owns())
        self.assertIsNone(self.s.meta("paused"))
        self.clock.t += marker.HANDOVER
        self.assertTrue(self.e.owns())

    def test_what_a_check_found_outlives_an_undone_transaction(self):
        self.e.tick()
        self.gh.holder = "other-mac"
        self.clock.t += 61
        with self.assertRaises(GitHubError), self.s.tx():
            self.e.hold()
        self.assertFalse(self.e.owns())
        self.assertEqual(self.s.meta("marker"), "")
        self.gh.fail["marker"] = [GitHubError("down")]
        self.clock.t += 61
        self.assertFalse(self.e.owns(), "an outage must not give the role back")

    def test_an_old_answer_is_not_enough_to_push_or_merge(self):
        self.e.tick()
        self.gh.fail["marker"] = [GitHubError("down"), GitHubError("down")]
        self.clock.t += 61
        self.assertTrue(self.e.owns(), "its workers carry on")
        with self.assertRaises(GitHubError):
            self.e.hold()
        self.e.hold()  # read again, and still this Mac
        self.gh.fail["marker"] = [GitHubError("down")]
        self.clock.t += 61
        self.assertTrue(self.e.owns())
        self.gh.holder = "other-mac"
        with self.assertRaises(GitHubError):
            self.e.hold()
        self.assertFalse(self.e.owns())

    def test_a_standby_does_not_claim_a_marker_that_vanished(self):
        self.gh.holder = "other-mac"
        self.e.tick()
        self.gh.holder = None
        self.clock.t += 61
        self.e.tick()
        self.assertFalse(self.e.owns())
        self.assertIsNone(self.gh.holder)
        self.assertIn("foreman own", self.s.meta("standby"))
        # The same for a restored database that names the Mac it came from.
        self.e.noted.clear()
        self.s.meta("marker", "other-mac")
        self.clock.t += 61
        self.assertFalse(self.e.owns())
        self.assertIsNone(self.gh.holder)
        self.assertTrue(self.command("own")["ok"])
        self.assertFalse(self.e.owns(), "the other Mac gets time to stop")
        self.clock.t += marker.HANDOVER
        self.assertTrue(self.e.owns())

    def test_the_marker_is_read_during_a_pause(self):
        self.e.tick()
        self.s.meta("github_pause", self.s.now() + 600)
        self.gh.holder = "other-mac"
        self.clock.t += 61
        self.assertFalse(self.e.owns())

    def test_a_marker_that_breaks_is_reported_at_once(self):
        self.e.tick()
        self.gh.holder = ""
        self.clock.t += 61
        self.assertFalse(self.e.owns())
        self.assertIn("foreman own", self.s.meta("standby"))
        self.assertEqual(self.events("github_error")[-1]["where"], "marker")

    def test_workers_stopped_after_an_undone_transaction_blame_nobody(self):
        self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("triage", {"hang": 60})
        self.start_one()
        a = self.live()[0]
        starts = self.s.meta(f"starts:{a['provider']}")
        self.gh.holder = "other-mac"
        self.clock.t += 61
        with self.assertRaises(GitHubError), self.s.tx():
            self.e.hold()
        self.assertTrue(workers.alive(a["pid"], self.e.run_dir(a["id"])))
        self.e.watch_attempts()
        self.assertFalse(workers.alive(a["pid"], self.e.run_dir(a["id"])))
        now = self.s.one("SELECT * FROM attempt WHERE id=?", a["id"])
        self.assertEqual((now["state"], now["error_class"]), ("killed", "stopped"))
        self.assertEqual(self.s.meta(f"starts:{a['provider']}"), starts)
        self.assertEqual(len(self.events("standby")), 1)

    def test_a_mac_that_held_it_before_waits_too(self):
        self.e.tick()
        self.boot()
        self.gh.holder = "other-mac"
        self.assertTrue(self.command("own")["ok"])
        self.assertFalse(self.e.owns())
        self.clock.t += marker.HANDOVER
        self.assertTrue(self.e.owns())

    def test_a_standby_sends_no_heartbeat(self):
        for holder, ok in (("this-mac", True), ("other-mac", False)):
            self.gh.holder = holder
            self.clock.t += 61
            self.e.tick()
            with (
                mock.patch.object(watch, "heartbeat") as beat,
                mock.patch.object(watch.time, "time", self.clock),
            ):
                self.assertEqual(watch.main(self.home), [])
            self.assertEqual(beat.call_args.kwargs, {"ok": ok})

    def test_a_role_lost_in_the_middle_of_a_tick_stops_the_merge(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        real = Repo.fetch

        def slow(repo):
            if self.job(n)["state"] == "merging":
                self.gh.holder = "other-mac"
                self.clock.t += 200
            return real(repo)

        with mock.patch.object(Repo, "fetch", slow):
            self.until(lambda: self.gh.holder == "other-mac")
        self.assertEqual(self.gh.merges, [])
        self.assertEqual(self.job(n)["state"], "merging")

    def lose_role_after(self, target, name):
        """Another Mac takes over while this call runs."""
        real = getattr(target, name)

        def slow(*a, **k):
            out = real(*a, **k)
            self.gh.holder = "other-mac"
            self.clock.t += 200
            return out

        return mock.patch.object(target, name, slow)

    def test_a_role_lost_before_the_first_push_stops_it(self):
        self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        with self.lose_role_after(Repo, "collect"):
            self.until(lambda: self.gh.holder == "other-mac")
        self.assertEqual(self.gh.prs, {})
        with self.assertRaises(subprocess.CalledProcessError):
            self.gh.sha(REPO, f"refs/heads/{self.job()['branch']}")

    def test_a_role_lost_while_bringing_in_main_stops_the_push(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "reviewing", "merging"))
        branch = f"refs/heads/{self.job(n)['branch']}"
        before = self.gh.sha(REPO, branch)
        self.gh.commit(REPO, {"src/b.txt": "new\n"})
        with self.lose_role_after(Repo, "merge_main"):
            self.until(lambda: self.gh.holder == "other-mac")
        self.assertEqual(self.gh.sha(REPO, branch), before)
        self.assertEqual(self.gh.merges, [])

    def test_a_role_lost_during_an_update_stops_its_merge(self):
        self.enable()
        self.e.tick()
        sha = self.gh.sha(REPO)
        pr = {
            "state": "open",
            "title": "Bump x from 1.2 to 1.3",
            "head": {"sha": sha, "repo": {"full_name": REPO}},
        }
        repo = self.s.one("SELECT * FROM repo WHERE full_name=?", REPO)
        with (
            mock.patch.object(self.gh, "pr", return_value=pr),
            mock.patch.object(self.gh, "pr_files", return_value=["go.mod"]),
            self.lose_role_after(self.gh, "ci"),
            self.assertRaises(GitHubError),
        ):
            self.e.dependency_pr(repo, {"number": 7, "title": pr["title"]}, "deps:7")
        self.assertEqual(self.gh.merges, [])

    def test_a_failed_own_does_not_silence_the_watcher(self):
        self.gh.holder = ""
        self.e.tick()
        with mock.patch.object(
            self.gh, "set_marker", side_effect=GitHubError("refused", 403)
        ):
            self.assertFalse(self.command("own")["ok"])
        self.e.tick()
        self.assertIn("owner marker", watch.problems(self.home, self.clock.t)[0])

    def test_a_role_lost_between_messages_stops_the_rest(self):
        self.e.tick()
        for i in range(2):
            self.s.send(f"k{i}", "comment", repo=REPO, number=1, body="x")
        real = self.gh.comment

        def slow(*a):
            real(*a)
            self.gh.holder = "other-mac"
            self.clock.t += 200

        with mock.patch.object(self.gh, "comment", slow):
            outbox.deliver(self.e)
        self.assertEqual(len(self.gh.posted), 1)

    def test_any_error_in_the_check_counts_as_an_outage(self):
        for x in (OSError("x"), subprocess.TimeoutExpired("gh", 1), KeyError("sha")):
            self.gh.fail["marker"] = [x]
            self.clock.t += 61
            self.e.tick()
            self.assertFalse(self.e.owner)
        self.assertEqual(len(self.events("standby")), 1)

    def test_only_the_owner_replaces_a_broken_marker(self):
        self.gh.holder = ""
        self.e.tick()
        self.assertFalse(self.e.owner)
        self.assertEqual(self.gh.holder, "")
        self.assertIn("foreman own", self.s.meta("standby"))
        self.assertTrue(self.command("own")["ok"])
        self.assertEqual(self.gh.holder, "this-mac")

    def test_time_spent_watching_counts_against_no_limit(self):
        self.gh.holder = "other-mac"
        self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.e.tick()
        self.clock.t += 2 * DAY
        self.s.meta("last_tick", self.s.now())  # the loop ran all along
        self.assertTrue(self.command("own")["ok"])
        self.clock.t += marker.HANDOVER
        self.e.tick()
        self.assertTrue(self.e.owner)
        self.assertEqual(self.s.all("SELECT k FROM meta WHERE k LIKE 'late:%'"), [])

    def test_an_outage_is_waited_out_only_by_the_last_holder(self):
        def outage():
            self.gh.fail["marker"] = [GitHubError("down")]
            self.clock.t += 61
            self.e.tick()

        outage()
        self.assertFalse(self.e.owner)
        self.clock.t += 61
        self.e.tick()
        self.assertTrue(self.e.owner)
        outage()
        self.assertTrue(self.e.owner)
        # The same database on another Mac proves nothing about that Mac.
        self.e.machine = "restored-mac"
        outage()
        self.assertFalse(self.e.owner)

    def test_two_macs_that_claim_at_once_do_not_both_win(self):
        self.gh.race = "other-mac"
        self.e.tick()
        self.assertFalse(self.e.owner)
        self.assertEqual(self.gh.holder, "other-mac")

    def test_the_watcher_leaves_a_standby_alone(self):
        self.gh.holder = "other-mac"
        self.e.tick()
        self.s.send("k", "comment", repo=REPO, number=1, body="x")
        self.s.db.execute("UPDATE outbox SET tries=8")
        self.assertEqual(watch.problems(self.home, self.clock.t), [])
        self.assertIn("main loop", watch.problems(self.home, self.clock.t + 1000)[0])

    def test_the_watcher_reports_a_marker_nobody_could_check(self):
        self.gh.fail["marker"] = [GitHubError("down")]
        self.e.tick()
        self.assertIn("owner marker", watch.problems(self.home, self.clock.t)[0])

    def test_a_failed_lookup_does_not_make_another_id(self):
        slow = subprocess.TimeoutExpired("ioreg", 30)
        with (
            mock.patch.object(marker.subprocess, "run", side_effect=slow),
            mock.patch.object(marker.sys, "platform", "darwin"),
            self.assertRaises(SystemExit),
        ):
            marker.machine({"marker_repo": REPO})

    def test_the_id_names_no_machine(self):
        self.assertRegex(marker.machine({}), r"^[0-9a-f]{16}$")


class MarkerFile(unittest.TestCase):
    """The real GitHub calls behind the marker, with the network replaced."""

    def setUp(self):
        self.gh = GitHub({})
        self.gh.token = mock.Mock(return_value="t")
        self.gh.read = mock.Mock()
        self.gh._call = mock.Mock()

    def test_reading(self):
        text = base64.b64encode(b'{"machine": "m1"}').decode()
        self.gh.read.return_value = {"content": text, "sha": "v1"}
        self.assertEqual(self.gh.marker(REPO), ("m1", "v1"))
        for broken in (b"{", b"{}", b"[]"):
            text = base64.b64encode(broken).decode()
            self.gh.read.return_value = {"content": text, "sha": "v2"}
            self.assertEqual(self.gh.marker(REPO), ("", "v2"))
        self.gh.read.side_effect = GitHubError("Not Found", 404)
        self.assertEqual(self.gh.marker(REPO), (None, None))
        self.gh.read.side_effect = GitHubError("down", 0)
        with self.assertRaises(GitHubError):
            self.gh.marker(REPO)

    def test_the_first_write_makes_the_branch(self):
        self.gh.read.side_effect = [{"default_branch": "main"}, {"sha": "abc"}] * 2
        for branch in (None, GitHubError("Reference already exists", 422)):
            self.gh._call.reset_mock()
            self.gh._call.side_effect = [branch, None]
            self.gh.set_marker(REPO, "m1", None)
            ref, put = self.gh._call.call_args_list
            self.assertEqual((ref.args[0], ref.args[3]["sha"]), ("POST", "abc"))
            self.assertEqual(put.args[0], "PUT")
            self.assertNotIn("sha", put.args[3])

    def test_a_later_write_names_the_version_it_replaces(self):
        self.gh.set_marker(REPO, "m2", "v1")
        (put,) = self.gh._call.call_args_list
        self.assertEqual(put.args[3]["sha"], "v1")
        said = json.loads(base64.b64decode(put.args[3]["content"]))
        self.assertEqual(said, {"machine": "m2"})


class Rebuild(Case):
    def lose_everything(self):
        self.s.db.close()
        for f in (self.home / "state").glob("foreman.db*"):
            f.unlink()
        shutil.rmtree(self.home / "work", ignore_errors=True)
        self.boot()

    def open_pr(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "reviewing", "merging"))
        for p in self.gh.prs.values():
            p["author"] = BOT
        return n

    def test_a_lost_database_comes_back_with_its_pull_request(self):
        n = self.open_pr()
        other = self.gh.issue(REPO, "Another one")
        pr = self.job(n)["pr_number"]
        self.lose_everything()
        out = self.command("rebuild")
        self.assertTrue(out["ok"], out)
        self.assertIn("Rebuilt 2 jobs, 1 of them", out["text"])
        job = self.job(n)
        self.assertEqual((job["state"], job["pr_number"]), ("verifying", pr))
        self.assertEqual(job["acceptance"], ["test -d src"])
        self.assertEqual(job["files"], ["src/a.txt"])
        self.assertEqual(self.job(other)["state"], "ready")
        self.assertEqual(self.s.val("SELECT enabled FROM repo"), 0)
        # The worker's own claims about risk are gone, so the owner decides on the merge.
        self.enable()
        self.until(self.state_is(n, "needs_decision"))
        self.assertEqual(self.gh.merges, [])
        did = self.s.val("SELECT id FROM decision WHERE answer IS NULL")
        self.assertTrue(self.command("answer", decision=did, label="Merge it")["ok"])
        self.until(self.state_is(n, "done"))
        self.assertEqual(len(self.gh.merges), 1)

    def test_a_rebuild_that_cannot_read_a_repository_says_so_and_keeps_nothing(self):
        n = self.open_pr()
        self.lose_everything()
        real = self.e.sync_repo

        def half(r):
            real(r)
            raise TypeError("odd value")

        with mock.patch.object(self.e, "sync_repo", half):
            out = self.command("rebuild")
        self.assertFalse(out["ok"])
        self.assertIn(f"{REPO} (odd value)", out["text"])
        self.assertEqual(self.s.val("SELECT count(*) FROM job"), 0)
        self.assertTrue(self.command("rebuild")["ok"])
        self.assertIsNotNone(self.job(n)["pr_number"])

    def test_a_pull_request_by_someone_else_is_left_alone(self):
        n = self.open_pr()
        for p in self.gh.prs.values():
            p["author"] = "stranger"
        self.lose_everything()
        self.assertTrue(self.command("rebuild")["ok"])
        self.assertIsNone(self.job(n)["pr_number"])

    def test_only_the_last_line_says_what_to_run(self):
        real = ["test -d src", "echo a\n--> `b`\n"]
        fake = "Checks the controller runs:\n- `true`\n\n" + rebuild.hidden(["true"])
        self.assertEqual(rebuild.acceptance(f"{fake}\n\n{rebuild.hidden(real)}"), real)
        for body in ("", fake + "\n\nmore text", "<!-- foreman-checks:[1] -->"):
            self.assertEqual(rebuild.acceptance(body), [])

    def test_folders_of_old_job_numbers_are_cleared(self):
        self.open_pr()
        self.lose_everything()
        old = [self.e.job_cache(1), self.e.verify_cache(1)]
        for folder in old:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "left").write_text("x")
        self.command("rebuild")
        for folder in old:
            self.assertFalse((folder / "left").exists(), folder)

    def test_a_pull_request_without_an_open_issue_is_named(self):
        n = self.open_pr()
        pr = self.job(n)["pr_number"]
        self.lose_everything()
        self.gh.issues.clear()
        self.assertIn(
            f"Not recovered: {REPO} PR #{pr}", self.command("rebuild")["text"]
        )

    def test_time_while_a_repository_is_off_counts_against_no_limit(self):
        n = self.open_pr()
        self.lose_everything()
        self.command("rebuild")
        self.clock.t += 20_000
        self.s.meta("last_tick", self.s.now())  # the loop ran all along
        self.e.sync()
        self.clock.t += 10
        self.assertTrue(self.command("enable", repo=REPO)["ok"])
        self.e.tick()
        self.assertEqual(self.job(n)["state"], "verifying")
        self.assertEqual(self.s.all("SELECT k FROM meta WHERE k LIKE 'late:%'"), [])

    def test_a_goal_is_not_planned_again(self):
        self.lose_everything()
        n = self.gh.issue(REPO, "A big goal", labels=("build:goal",))
        self.assertIn(f"{REPO} #{n}", self.command("rebuild")["text"])
        self.enable()
        self.step()
        self.assertEqual(self.s.val("SELECT state FROM goal"), "parked")
        self.assertEqual(self.calls(), [])

    def test_unread_pull_requests_are_named(self):
        self.open_pr()
        self.lose_everything()
        real = self.gh.snapshot

        def many():
            snap = real()
            snap["repos"][0]["pr_count"] = 31
            return snap

        with mock.patch.object(self.gh, "snapshot", many):
            self.assertIn(f"{REPO} (1 of 31)", self.command("rebuild")["text"])

    def test_a_pull_request_without_checks_is_parked(self):
        n = self.open_pr()
        for p in self.gh.prs.values():
            p["body"] = "no list here"
        self.lose_everything()
        self.assertIn("Parked, because", self.command("rebuild")["text"])
        self.assertEqual(self.job(n)["state"], "parked")

    def lose_all_but_an_old_body(self):
        """A pull request from before Foreman wrote the checks into its last line."""
        n = self.open_pr()
        for p in self.gh.prs.values():
            p["body"] = "no list here"
        self.lose_everything()
        return n

    def test_a_retry_after_adding_checks_runs_them(self):
        n = self.lose_all_but_an_old_body()
        built = len(self.calls("builder"))
        self.command("rebuild")
        self.cfg["repos"] = {REPO: {"checks": ["test -d src"]}}
        self.boot()
        self.enable()
        self.assertTrue(self.command("retry", job=self.job(n)["id"])["ok"])
        self.until(self.state_is(n, "reviewing", "needs_decision"))
        self.assertEqual(len(self.calls("builder")), built)

    def test_a_rebuilt_job_that_keeps_failing_gets_a_fresh_builder(self):
        n = self.lose_all_but_an_old_body()
        self.cfg["repos"] = {REPO: {"checks": ["false"]}}
        self.command("rebuild")
        self.enable()
        more = [{"files": {"src/a.txt": f"{i}\n"}} for i in range(9)]
        self.plan("builder", *more)
        self.until(self.state_is(n, "parked"))
        self.assertIn("after a fresh builder", self.job(n)["wait_reason"])

    def test_a_long_rebuild_tells_the_watcher_it_moves(self):
        self.open_pr()
        self.lose_everything()
        with mock.patch.object(self.e, "beat") as beat:
            self.command("rebuild")
        beat.assert_called()

    def test_checks_from_the_config_are_enough(self):
        n = self.open_pr()
        for p in self.gh.prs.values():
            p["body"] = "no list here"
        self.lose_everything()
        self.cfg["repos"] = {REPO: {"checks": ["test -d src"]}}
        self.command("rebuild")
        self.assertEqual(self.job(n)["state"], "verifying")

    def test_a_pull_request_that_could_not_be_read_is_joined_by_a_second_run(self):
        n = self.open_pr()
        pr = self.job(n)["pr_number"]
        self.lose_everything()
        with mock.patch.object(Repo, "fetch", side_effect=Unreachable("no answer")):
            text = self.command("rebuild")["text"]
        self.assertIn("rebuild again before you turn on any repository", text)
        self.assertNotIn("foreman enable", text)
        self.assertEqual(self.s.val("SELECT enabled FROM repo"), 0)
        self.assertIn("foreman enable", self.command("rebuild")["text"])
        self.assertEqual(self.job(n)["pr_number"], pr)

    def test_a_database_with_history_is_refused(self):
        self.open_pr()
        out = self.command("rebuild")
        self.assertFalse(out["ok"])
        self.assertIn("still has its history", out["text"])


if __name__ == "__main__":
    unittest.main()
