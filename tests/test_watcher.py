"""The watcher, the messages Foreman sends, and the places where it could go quiet."""

import datetime
import json
import sqlite3
import subprocess
import time
import unittest
from unittest import mock

from foreman import cli, config, daemon, marker, outbox, rollout, watch, workers
from foreman.engine import BROKE
from foreman.github import GitHub, GitHubError

from .harness import REPO, Case


class Quiet(Case):
    def setUp(self):
        super().setUp()
        self.woke = mock.patch.object(watch, "asleep_since", return_value=False)
        self.woke.start()
        self.addCleanup(self.woke.stop)

    def check(self, home=None):
        """One run of the watcher, with launchctl and the wait after it faked."""
        with (
            mock.patch.object(watch.subprocess, "run") as run,
            mock.patch.object(watch.time, "time", self.clock),
            mock.patch.object(watch.time, "sleep"),
        ):
            return watch.main(home or self.home), run

    def queued(self, like="%"):
        return [
            json.loads(r["payload_json"]).get("text", "")
            for r in self.s.all(
                "SELECT payload_json FROM outbox WHERE target='notify' AND idem_key LIKE ?",
                like,
            )
        ]

    def add_job(self, state, **ctx):
        return self.s.insert(
            "job",
            repo_id=self.s.val("SELECT id FROM repo"),
            title="t",
            risk="normal",
            state=state,
            state_since=self.s.now(),
            ctx_json=json.dumps(ctx),
        )


class Watcher(Quiet):
    def test_late_jobs_are_still_seen_after_a_pause_and_resume(self):
        self.enable()
        self.command("pause")
        self.command("resume")
        self.add_job("verifying")
        self.s.db.execute("UPDATE job SET state_since=0")
        self.s.meta("last_tick", self.s.now())
        self.assertIn(
            "past their time limit",
            " ".join(watch.problems(self.home, self.clock.t)),
        )

    def test_a_damaged_database_alerts_and_restarts(self):
        home = self.tmp / "broken"
        (home / "state").mkdir(parents=True)
        (home / "state" / "foreman.db").write_bytes(b"not a database" * 100)
        found, run = self.check(home)
        self.assertIn("cannot be read", found[0])
        self.assertIn("kickstart", run.call_args_list[0].args[0])
        self.assertTrue(any("cannot be read" in t for t in self.sent))

    def test_a_bad_config_alerts_through_the_last_good_channel(self):
        self.s.meta("last_tick", self.s.now())
        path = self.home / "config.json"
        path.write_text('{"slack_channel": "C123"}')
        self.assertEqual(self.check()[0], [])
        path.write_text('{"slack_channel": ')
        used = []
        outbox.slack = lambda e, text: used.append(e.cfg["slack_channel"]) or True
        with (
            mock.patch.object(config, "HOME", self.home),
            mock.patch.object(watch.time, "time", self.clock),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(cli.main(["watch"]), 0)
        self.assertEqual(used, ["C123"])

    def test_github_never_read_is_reported(self):
        self.s.event("boot")
        self.clock.t += 3700
        self.s.meta("last_tick", self.s.now())
        self.assertIn(
            "GitHub has never been read", watch.problems(self.home, self.clock.t)
        )

    def test_a_mac_that_just_woke_is_left_alone(self):
        self.s.meta("last_tick", self.s.now() - 28800)
        with mock.patch.object(watch, "asleep_since", return_value=True):
            found, run = self.check()
        self.assertEqual(found, [])
        run.assert_not_called()

    def test_a_bad_setting_alerts_without_a_restart(self):
        self.enable()
        self.add_job("ready")
        self.s.meta("last_tick", self.s.now())
        (self.home / "config.json").write_text('{"state_limit": {"ready": "4h"}}')
        found, run = self.check()
        self.assertIn("the watcher's check failed", found[0])
        run.assert_not_called()
        self.assertTrue(any("check failed" in t for t in self.sent))
        # A loop that has stopped is still seen, and restarted, beside the bad setting.
        self.s.meta("last_tick", self.s.now() - 1000)
        (self.home / "state" / "beat").unlink(missing_ok=True)
        found, run = self.check()
        self.assertIn("main loop", found[0])
        self.assertIn("kickstart", run.call_args_list[0].args[0])

    def test_a_locked_database_is_left_alone_while_the_loop_moves(self):
        beat = self.home / "state" / "beat"
        beat.parent.mkdir(parents=True, exist_ok=True)
        locked = sqlite3.OperationalError("database is locked")
        with mock.patch.object(watch, "connect", side_effect=locked):
            beat.write_text(str(self.s.now()))
            found, run = self.check()
            self.assertEqual(found, [])
            run.assert_not_called()
            beat.write_text(str(self.s.now() - 1000))
            found, run = self.check()
        self.assertIn("database is locked", found[0])
        self.assertIn("kickstart", run.call_args_list[0].args[0])

    def test_a_rebuild_waits_long_only_while_foreman_runs(self):
        beat = self.home / "state" / "beat"
        beat.parent.mkdir(parents=True, exist_ok=True)
        beat.unlink(missing_ok=True)
        answer = {"ok": True, "text": "done"}
        with (
            mock.patch.object(config, "HOME", self.home),
            mock.patch.object(cli.inbox, "reply", return_value=answer) as reply,
            mock.patch("builtins.print"),
        ):
            for age, wait in ((None, 20), (1000, 20), (0, 1800)):
                if age is not None:
                    beat.write_text(str(int(time.time()) - age))
                self.assertEqual(cli.main(["rebuild"]), 0)
                self.assertEqual(reply.call_args.args[2], wait, age)


class Messages(Quiet):
    def at(self, day, hour):
        self.clock.t = datetime.datetime(2026, 3, day, hour).timestamp()

    def test_a_missed_summary_is_sent_at_the_next_run(self):
        self.enable()
        self.at(2, 12)
        for _ in range(9):
            self.add_job("parked")
        self.at(2, 15)
        outbox.daily(self.e)
        self.assertEqual(self.queued("daily-%"), [])
        self.at(3, 9)
        outbox.daily(self.e)
        (text,) = self.queued("daily-%")
        self.assertIn("Parked", text)
        self.assertIn("1 more are parked", text)
        outbox.daily(self.e)
        self.assertEqual(len(self.queued("daily-%")), 1)

    def test_a_summary_covers_everything_since_the_last_one(self):
        self.at(2, 18)
        outbox.daily(self.e)
        self.at(2, 19)
        self.s.event("merged")
        self.at(4, 18)
        outbox.daily(self.e)
        self.assertIn("1 merged", self.queued("daily-%")[0])

    def refuse(self, status):
        """Twelve hours of refusals of one comment. Returns what the owner was told about them."""
        self.gh.fail["comment"] = [GitHubError("no", status)] * 20
        self.s.send("k", "comment", repo=REPO, number=1, body="x")
        for _ in range(12):
            outbox.deliver(self.e)
            self.clock.t += 3600
        return [t for t in self.sent if "refusing" in t]

    def confirmed(self, key="k"):
        return self.s.val("SELECT confirmed_at FROM outbox WHERE idem_key=?", key)

    def test_a_write_that_cannot_work_is_dropped(self):
        self.refuse(410)
        self.assertIsNotNone(self.confirmed())
        self.assertEqual(len(self.gh.fail["comment"]), 14, "six tries, then no more")

    def test_a_missing_permission_is_reported_and_the_write_waits_for_it(self):
        self.assertEqual(len(self.refuse(403)), 1)
        self.assertIsNone(self.confirmed())
        self.gh.fail["comment"] = []  # the owner repairs the permission
        outbox.deliver(self.e)
        self.assertIsNotNone(self.confirmed())

    def test_a_refused_token_counts_as_a_missing_permission(self):
        """GitHub refuses the token, with a 422 or a 404, before any write is tried."""
        gh, refused, wrote = GitHub(self.cfg), ["access_tokens", 422], []

        def call(method, path, auth, body=None):
            if path.endswith(refused[0]):
                raise GitHubError("no", refused[1])
            if "/issues/" in path or "/git/" in path:
                wrote.append(path)
            return {"id": 1, "token": "t"}

        gh._call, gh._jwt, gh.comments = call, lambda: "j", lambda repo, n: []
        self.gh.comment, self.gh.delete_branch = gh.comment, gh.delete_branch
        for kind in (["access_tokens", 422], ["installation", 404]):
            refused[:], key = kind, kind[0]
            told = len([t for t in self.sent if "refusing" in t])
            self.s.send(f"c-{key}", "comment", repo=REPO, number=1, body="x")
            self.s.send(f"d-{key}", "delete_branch", repo=REPO, branch="foreman/x")
            for _ in range(12):
                outbox.deliver(self.e)
                self.clock.t += 3600
            self.assertEqual(wrote, [])
            self.assertEqual(
                len([t for t in self.sent if "refusing" in t]) - told, 1, kind
            )
            refused[:] = ["nothing", 0]  # the owner repairs it
            outbox.deliver(self.e)
            self.assertEqual(len(wrote), 2, kind)
            wrote.clear()
            gh.tokens.clear()
            self.clock.t += 86400  # the owner is told at most once a day

    def test_a_refusal_after_other_failures_is_still_reported(self):
        errors = [GitHubError("down")] * 80 + [GitHubError("no", 403)] * 12
        self.gh.fail["comment"] = errors
        self.s.send("k", "comment", repo=REPO, number=1, body="x")
        while self.gh.fail["comment"]:
            outbox.deliver(self.e)
            self.clock.t += 3600
        self.assertEqual(sum("refusing" in t for t in self.sent), 1)
        self.assertIsNone(self.confirmed())

    def test_a_refusal_that_never_ends_is_given_up(self):
        self.enable()
        gone = GitHubError("no installation", 404)
        gone.permission = True
        with mock.patch.object(self.gh, "delete_branch", side_effect=gone):
            self.s.send("d1", "delete_branch", repo=REPO, branch="foreman/x")
            for hour in range(80):
                outbox.deliver(self.e)
                self.clock.t += 3600
                if hour == 48:
                    self.assertIsNone(self.confirmed("d1"))
                    stuck = watch.problems(self.home, self.s.now())
                    self.assertFalse(any("writes to" in p for p in stuck), stuck)
            self.assertIsNotNone(self.confirmed("d1"))
            self.assertEqual(sum("gave up on a write" in t for t in self.sent), 1)
            # Turning the repository off ends it at once.
            self.s.db.execute("UPDATE repo SET enabled=0")
            self.s.send("d2", "delete_branch", repo=REPO, branch="foreman/y")
            outbox.deliver(self.e)
            self.assertIsNotNone(self.confirmed("d2"))
        found = watch.problems(self.home, self.s.now())
        self.assertFalse(any("writes to" in p for p in found), found)

    def test_a_claim_given_up_is_sent_once_the_repository_is_repaired(self):
        def sync():
            self.e.poll_at.pop("sync", None)
            self.e.sync()

        for how in ("three days", "turned off", "turned off by the owner"):
            for labels in ((), ("build:goal",)):
                with self.subTest(how, labels=labels):
                    n = self.gh.issue(REPO, how, labels=labels)
                    self.s.db.execute("UPDATE repo SET enabled=1")
                    sync()
                    self.s.db.execute("UPDATE repo SET enabled=1")
                    sync()
                    no = GitHubError("no", 403)
                    with mock.patch.object(self.gh, "label", side_effect=no):
                        for hour in range(80 if how == "three days" else 3):
                            outbox.deliver(self.e)
                            self.clock.t += 3600
                        self.assertGreater(
                            self.s.val(
                                "SELECT count(*) FROM outbox WHERE payload_json LIKE '%refused%'"
                            ),
                            0,
                        )
                        if how == "turned off":
                            self.s.db.execute("UPDATE repo SET enabled=0")
                            outbox.deliver(self.e)
                    if how == "turned off by the owner":
                        self.command("enable", repo="demo", on=False)
                    outbox.deliver(self.e)
                    self.assertNotIn("foreman", self.gh.issues[(REPO, n)]["labels"])
                    if how == "turned off":  # the rollout, not the owner, enables it
                        self.s.db.execute("UPDATE repo SET enabled=1")
                    else:
                        self.command("enable", repo="demo")
                    sync()
                    outbox.deliver(self.e)
                    found = set(self.gh.issues[(REPO, n)]["labels"])
                    self.assertLessEqual({"foreman", "bot:skip"}, found)

    def test_a_rate_limit_is_not_a_refusal(self):
        limit = GitHubError("slow down", 410, retry_at=self.s.now() + 60)
        self.assertFalse(outbox.hopeless(limit, 9))

    def test_a_message_id_counts_even_when_the_sender_then_failed(self):
        self.cfg["slack_channel"] = "C1"
        said = '{"messageId": "1.2"}'
        for outcome, delivered in (
            (subprocess.CompletedProcess([], 1, said, ""), True),
            (subprocess.TimeoutExpired("openclaw", 60, output=said.encode()), True),
            (subprocess.TimeoutExpired("openclaw", 60), False),
            (subprocess.CompletedProcess([], 1, '{"messageId": null}', ""), False),
        ):
            with (
                mock.patch.object(outbox.subprocess, "run", side_effect=[outcome]),
                mock.patch("sys.stderr"),
            ):
                self.assertEqual(self._slack(self.e, "hello"), delivered, outcome)


class Housekeeping(Quiet):
    def test_a_backup_cut_short_does_not_count_as_the_days_copy(self):
        real, calls = self.s.db, []

        class Full:
            def __getattr__(self, name):
                return getattr(real, name)

            def backup(self, dst):
                calls.append(1)
                if len(calls) == 2:  # the daily copy, after the hourly one
                    raise OSError("disk full")
                real.backup(dst)

        self.s.db = Full()
        with self.assertRaises(OSError):
            daemon.backup(self.e)
        folder = self.home / "backups"
        self.assertEqual(list(folder.glob("daily-*.db")), [])
        self.e.poll_at.clear()
        daemon.backup(self.e)
        (day,) = folder.glob("daily-*.db")
        self.assertGreater(day.stat().st_size, 0)

    def test_a_reopened_issue_is_not_a_duplicate_pull_request(self):
        def dups():
            return next(
                c["have"]
                for c in rollout.quality(self.s, 0)
                if c["name"] == "duplicate pull requests"
            )

        self.s.event("pr_open", 1, pr=1)
        self.s.event("state", 1, old="done", new="ready")
        self.s.event("pr_open", 1, pr=2)
        self.assertEqual(dups(), 0)
        self.s.event("pr_open", 1, pr=3)
        self.assertEqual(dups(), 1)


class Workers(Quiet):
    def test_a_limit_that_lifts_this_minute_is_tried_again_shortly(self):
        now = datetime.datetime(2026, 3, 2, 17, 0, 20).timestamp()
        said = "You've hit your usage limit. Try again at 5:00 PM."
        self.assertEqual(workers.reset_time(said, now), now + 300)
        night = datetime.datetime(2026, 3, 2, 23, 0).timestamp()
        said = "Try again at 1:00 AM."
        self.assertEqual(workers.reset_time(said, night), night + 7200)

    def test_a_clock_correction_does_not_look_like_a_reboot(self):
        rd = self.tmp / "run"
        rd.mkdir()
        (rd / "pid").write_text("1")
        with mock.patch.object(workers, "boot_id", return_value="this-boot"):
            (rd / "boot").write_text("this-boot")
            with mock.patch.object(workers.time, "time", return_value=1e11):
                self.assertFalse(workers.stale(rd))
            (rd / "boot").write_text("another-boot")
            self.assertTrue(workers.stale(rd))

    def codex_triage(self):
        self.s.db.execute(
            "UPDATE provider SET breaker='open', open_until=? WHERE name='claude'",
            (self.s.now() + 100_000,),
        )
        self.gh.issue(REPO, "x")
        self.enable()
        self.plan("triage", {"hang": 60})
        for _ in range(200):
            self.e.tick()
            a = self.s.one("SELECT * FROM attempt WHERE state='running'")
            if a:
                self.assertEqual(a["provider"], "codex")
                self.assertTrue((self.e.run_dir(a["id"]) / "boot").exists())
                return a
            self.clock.t += 1
            time.sleep(0.05)
        self.fail("no worker")

    def tokens(self, a):
        return self.s.val("SELECT input_tokens FROM attempt WHERE id=?", a["id"])

    def test_a_silent_codex_worker_still_counts_its_tokens(self):
        a = self.codex_triage()
        self.clock.t += 601
        self.e.watch_attempts()
        self.assertGreater(self.tokens(a), 500_000)

    def test_a_parked_codex_worker_still_counts_its_tokens(self):
        a = self.codex_triage()
        self.clock.t += 300
        self.command("park", job=a["job_id"])
        self.assertGreater(self.tokens(a), 200_000)

    def test_time_the_mac_slept_is_not_charged_as_tokens(self):
        a = self.codex_triage()
        self.clock.t += 3600
        self.e.tick()
        self.assertEqual(
            self.s.val("SELECT state FROM attempt WHERE id=?", a["id"]), "running"
        )
        self.clock.t += 60
        self.command("park", job=a["job_id"])
        cap = int(self.s.meta(f"cap:{a['id']}"))
        self.assertGreater(self.tokens(a), 0)
        self.assertLess(self.tokens(a), cap // 4)

    def test_a_codex_worker_stopped_by_standing_by_still_counts_its_tokens(self):
        a = self.codex_triage()
        self.clock.t += 300
        marker.stand_by(self.e, "another Mac holds the owner marker")
        self.assertGreater(self.tokens(a), 200_000)

    def test_a_codex_worker_that_disappears_still_counts_its_tokens(self):
        a = self.codex_triage()
        self.clock.t += 300
        pid = self.s.val("SELECT pid FROM attempt WHERE id=?", a["id"])
        workers.kill(pid, grace=1)
        self.assertFalse((self.e.run_dir(a["id"]) / "exit").exists())
        self.e.watch_attempts()
        self.assertEqual(
            self.s.val("SELECT state FROM attempt WHERE id=?", a["id"]), "lost"
        )
        self.assertGreater(self.tokens(a), 200_000)


class Silence(Quiet):
    def test_a_job_that_keeps_failing_after_the_canary_passes_is_parked(self):
        n = self.gh.issue(REPO, "x")
        self.enable()
        self.plan("builder", *[{"error": "API Error: 500 internal"}] * 30)
        for _ in range(150):
            if self.job(n) and self.job(n)["state"] == "parked":
                break
            self.step(400)
        self.assertEqual(self.job(n)["state"], "parked")
        self.assertTrue(self.calls("doctor"))
        self.assertLessEqual(len(self.events("breaker_open")), 4)

    def test_a_late_job_without_a_doctor_is_reported(self):
        self.enable()
        self.add_job("fixing")
        self.clock.t += 7300
        self.e.limits()
        self.assertIn("has been fixing", self.queued("late-%")[0])

    def test_a_late_job_with_a_worker_says_so(self):
        self.enable()
        jid = self.add_job("ready")
        self.s.move(jid, "building", "a worker is free")
        for failed in (True, False):
            aid, fence = self.s.start_attempt("builder", "claude", "m", "h", 9000, jid)
            if failed:
                self.s.finish_attempt(aid, fence, "killed", "timeout")
        self.clock.t += 7300
        self.e.limits()
        text = self.queued("late-%")[0]
        self.assertIn("a worker is still running", text)
        self.assertIn("failed (timeout)", text)
        self.assertNotIn("a worker is free", text)

    def test_a_pause_is_not_reported_as_a_late_job(self):
        self.enable()
        self.add_job("fixing")
        self.command("pause")
        self.clock.t += 7300
        self.e.limits()
        self.command("resume")
        self.clock.t += 61
        self.e.limits()
        self.assertEqual(self.queued("late-%"), [])

    def test_a_job_waiting_for_cut_short_ci_is_not_reported_as_late(self):
        self.enable()
        self.add_job("verifying", head="abc")
        self.s.meta(f"cut:{REPO}@abc", '{"n": 1}')
        self.clock.t += 7300
        self.e.limits()
        self.assertEqual(self.queued("late-%"), [])

    def test_a_revert_closed_without_a_merge_is_reported(self):
        self.enable()
        self.add_job("done", revert="abc")
        self.s.db.execute("UPDATE repo SET paused=?", (BROKE,))
        self.e.limits()
        self.assertIn("foreman resume demo", self.queued("revert-closed-%")[0])

    def test_an_old_revert_says_nothing_about_a_new_break(self):
        self.enable()
        self.add_job("done", revert="abc")
        self.clock.t += 1000
        repo = self.s.val("SELECT id FROM repo")
        self.s.ask("It broke", [], "", "main_broken", {}, repo_id=repo)
        self.s.db.execute("UPDATE repo SET paused=?", (BROKE,))
        self.e.limits()
        self.assertEqual(self.queued("revert-closed-%"), [])

    def test_a_revert_that_parks_again_is_reported_again(self):
        self.enable()
        jid = self.add_job("ready", revert="abc")
        self.e.park(self.s.job(jid), "first")
        self.clock.t += 60
        self.s.move(jid, "ready")
        self.clock.t += 60
        self.e.park(self.s.job(jid), "second")
        self.assertEqual(len(self.queued("revert-parked-%")), 2)

    def test_a_default_branch_that_stays_red_is_reported_once(self):
        self.gh.issue(REPO, "x")
        self.enable()
        self.gh.default_ci = "failure"
        self.plan("builder", {"files": {"src/a.txt": "two\n"}})
        for _ in range(60):
            self.step(1000)
        self.assertEqual(sum("has failed" in t for t in self.sent), 1)

    def test_a_default_branch_that_breaks_again_is_reported_again(self):
        self.enable()

        def red(*checks):
            self.e.red_main(REPO, set(checks))
            return len(self.queued("red-main-%"))

        def hours(n, *checks):
            for _ in range(n):
                self.clock.t += 3600
                count = red(*checks)
            return count

        self.assertEqual(red("lint"), 0)
        self.assertEqual(hours(4, "lint", "test"), 1)
        self.assertEqual(hours(4, "docs"), 1)  # other checks: the count starts again
        self.assertEqual(hours(1, "docs"), 2)
        repo = {**self.gh.snapshot()["repos"][0], "issues": [], "prs": []}
        self.e.sync_repo({**repo, "main_ci": "success"})
        self.assertEqual(hours(4, "docs"), 2)  # fixed in between, so a new spell
        self.assertEqual(hours(1, "docs"), 3)

    def test_one_canary_runs_while_github_is_paused(self):
        self.s.db.execute("UPDATE provider SET breaker='half_open' WHERE name='claude'")
        self.s.meta("github_pause", self.s.now() + 100_000)
        for _ in range(6):
            self.step()
        self.assertEqual(len(self.calls("canary")), 1)
        self.assertEqual(
            self.s.val("SELECT breaker FROM provider WHERE name='claude'"), "closed"
        )

    def test_a_rate_limit_on_an_update_pauses_github(self):
        self.enable()
        prs = [
            {"number": n, "author": "dependabot[bot]", "ci": "success"} for n in (1, 2)
        ]
        path = self.home / "state" / "snapshot.json"
        path.write_text(json.dumps({"repos": [{"full_name": REPO, "prs": prs}]}))
        limit = GitHubError("rate limit", 403, retry_at=self.s.now() + 600)
        with mock.patch.object(self.e, "dependency_pr", side_effect=limit) as merge:
            self.e.dependency_prs()
        self.assertEqual(merge.call_count, 1)
        self.assertFalse(self.e.gh_ok())


if __name__ == "__main__":
    unittest.main()
