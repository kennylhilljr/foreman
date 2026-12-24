"""The memory limit, the token spike pause, the owner marker and the rebuild command."""

import shutil
import subprocess
import unittest
from unittest import mock

from foreman import budgets, daemon, marker, watch, workers
from foreman.github import BOT, GitHubError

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
        self.assertTrue(self.command("own")["ok"])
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

    def test_the_id_names_no_machine(self):
        self.assertRegex(marker.machine({}), r"^[0-9a-f]{16}$")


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

    def test_a_pull_request_by_someone_else_is_left_alone(self):
        n = self.open_pr()
        for p in self.gh.prs.values():
            p["author"] = "stranger"
        self.lose_everything()
        self.assertTrue(self.command("rebuild")["ok"])
        self.assertIsNone(self.job(n)["pr_number"])

    def test_a_pull_request_without_checks_is_parked(self):
        n = self.open_pr()
        for p in self.gh.prs.values():
            p["body"] = "no list here"
        self.lose_everything()
        self.command("rebuild")
        self.assertEqual(self.job(n)["state"], "parked")

    def test_a_database_with_history_is_refused(self):
        self.open_pr()
        out = self.command("rebuild")
        self.assertFalse(out["ok"])
        self.assertIn("still has its history", out["text"])


if __name__ == "__main__":
    unittest.main()
