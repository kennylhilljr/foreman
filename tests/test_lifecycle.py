"""Stopping, retrying and filing work: each case is one way a job used to go wrong."""

import json
import subprocess
import unittest
from unittest import mock

from foreman import goals, outbox, workers
from foreman.engine import command_in
from foreman.git import GitError, co_authored
from foreman.github import GitHub, GitHubError

from .harness import BUILD, REPO, Case, git
from .test_faults import Fault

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
        self.e.cfg["co_author"] = "Owner <1+owner@users.noreply.github.com>"
        three = {"files": {"src/a.txt": "three\n"}, "result": {"summary": "Second try"}}
        self.plan("builder", {**BUILD, "result": {"summary": "First try"}}, three)
        self.gh.fail["create_pr"] = [GitHubError("no", 422) for _ in range(5)]
        self.until(self.state_is(n, "parked"))
        self.command("retry", job=self.job(n)["id"])
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done", self.job(n)["wait_reason"])
        self.assertEqual(self.gh.show(REPO, "src/a.txt"), "three")
        text = git("--git-dir", self.gh.repos[REPO], "log", "-1", "--format=%B", "main")
        self.assertIn("Second try", text)
        self.assertNotIn("First try", text)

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


OWNER = "Owner [me] <1+owner@users.noreply.github.com>"
TRAILER = f"Co-authored-by: {OWNER}"
OTHER = "Co-authored-by: Other <other@example.com>"


class CoAuthor(Case):
    def setUp(self):
        super().setUp()
        self.enable()
        self.e.cfg["co_author"] = OWNER
        self.repo = self.e.repo({"full_name": REPO, "default_branch": "main"})
        self.main = self.repo.fetch()
        self.work = self.tmp / "work"
        self.repo.checkout(self.work, self.main, "foreman/x")

    def build(self, text, parent=None, message="change", date=1_700_000_000):
        (self.work / "src" / "a.txt").write_text(text)
        return self.repo.collect(self.work, [parent or self.main], message, date=date)

    def message(self, sha):
        return self.repo.m("log", "-1", "--format=%B", sha).strip()

    def merged_main(self, head):
        self.gh.commit(REPO, {"src/other.txt": "x\n"})
        self.repo.fetch()
        # The fetch prunes what was never pushed, but the objects stay.
        return self.repo.merge_main(head)

    def replaced_try(self):
        """The commit that goes on top of a push that was never recorded."""
        self.repo.push(self.build("two\n"), "foreman/x")
        again = self.build("three\n")
        return self.e.on_earlier_push(self.repo, "foreman/x", again)

    def assert_one_trailer(self, sha):
        text = self.message(sha)
        self.assertEqual(text.count(TRAILER), 1, text)
        self.assertTrue(text.endswith(f"\n\n{TRAILER}"), text)

    def test_co_author_ends_every_commit(self):
        built = self.build("two\n")
        self.assert_one_trailer(built)
        self.repo.push(built, "foreman/x")
        self.assert_one_trailer(self.merged_main(built))

    def test_co_author_ends_a_replaced_earlier_try(self):
        sha = self.replaced_try()
        self.assertTrue(self.message(sha).startswith("Replace an earlier try"))
        self.assert_one_trailer(sha)

    def test_co_author_already_in_the_message_appears_once(self):
        said = f"change\n\nco-AUTHORED-by: {OWNER}\n{OTHER}\n{TRAILER}"
        sha = self.build("two\n", message=said)
        self.assert_one_trailer(sha)
        self.assertIn(OTHER, self.message(sha))
        self.assertEqual(self.message(sha).lower().count(OWNER.lower()), 1)

    def test_co_author_helper_removes_only_whole_lines_of_this_person(self):
        quoted = f"The line {TRAILER} is added."
        longer = f"{TRAILER} and friends"
        self.assertEqual(
            co_authored(f"{quoted}\n{longer}", OWNER),
            f"{quoted}\n{longer}\n\n{TRAILER}",
        )
        self.assertEqual(co_authored("", OWNER), TRAILER)
        self.assertEqual(co_authored(f"a\n\n{TRAILER}\n", ""), f"a\n\n{TRAILER}\n")

    def test_co_author_is_once_at_the_end_of_a_squash_message(self):
        first = self.build("two\n", message=f"one\n\nFirst body\n\n{OTHER}")
        head = self.build("three\n", parent=first, message="two\n\nSecond body")
        said = self.e.merge_message(self.repo, head)
        for text in ("First body", "Second body", OTHER):
            self.assertIn(text, said)
        self.assertEqual(said.count(TRAILER), 1, said)
        self.assertTrue(said.endswith(f"\n\n{TRAILER}"), said)

    def test_co_author_survives_a_long_squash_message(self):
        head = self.build("two\n", message="one\n\n" + "x" * 7000)
        said = self.e.merge_message(self.repo, head)
        self.assertEqual(said, "x" * 6000 + f"\n\n{TRAILER}")

    def test_no_co_author_leaves_messages_as_they_were(self):
        self.e.cfg["co_author"] = ""
        built = self.build("two\n", message="change\n\nBody")
        self.assertEqual(self.message(built), "change\n\nBody")
        self.assertIsNone(self.e.merge_message(self.repo, built))
        self.assertEqual(
            self.message(self.replaced_try()), "Replace an earlier try"
        )
        self.assertEqual(self.message(self.merged_main(built)), "Merge main")

    def test_co_author_keeps_the_same_commit_id_on_a_second_collect(self):
        self.assertEqual(self.build("two\n"), self.build("two\n"))

    def test_co_author_does_not_change_the_conflicted_commit(self):
        head = self.build("two\n")
        self.gh.commit(REPO, {"src/a.txt": "theirs\n"})
        self.repo.push(head, "foreman/x")
        main = self.repo.fetch()
        with_owner = self.repo.conflicted(head, main)[0]
        self.e.cfg["co_author"] = ""
        self.assertEqual(self.repo.conflicted(head, main)[0], with_owner)


class Revisit(Case):
    """A parked job used to wait for the owner to notice it."""

    BLOCKED = {"result": {"status": "blocked", "summary": "no"}}

    def parked(self, *builder):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", *builder)
        self.plan("doctor", *[{"result": {"action": "park"}}] * 9)
        self.until(self.state_is(n, "parked"))
        return n

    def test_a_parked_job_is_tried_again_without_the_owner(self):
        n = self.parked(self.BLOCKED, BUILD)
        self.step()
        self.assertEqual(self.job(n)["state"], "parked")
        self.clock.t += 3600
        self.until(self.state_is(n, "done"))
        self.assertEqual(self.gh.show(REPO, "src/a.txt"), "two")
        self.assertEqual(self.errors(), [])

    def test_a_job_that_keeps_stopping_is_redesigned_and_then_told_once(self):
        n = self.parked(*[self.BLOCKED] * 9)
        for hours in (1, 6, 24):
            self.assertEqual(self.sent, [])
            self.clock.t += hours * 3600
            self.until(lambda: self.job(n)["state"] != "parked")
            self.until(self.state_is(n, "parked"))
        self.step()
        self.assertEqual(len(self.calls("builder")), 4)
        self.assertIn("different design", self.calls("builder")[-1]["prompt"])
        self.assertEqual(len([t for t in self.sent if "stopped working on" in t]), 1)
        self.clock.t += 90 * 86400
        for _ in range(3):
            self.step()
        self.assertEqual(self.job(n)["state"], "parked")
        self.assertEqual(len(self.calls("builder")), 4)

    def test_what_the_owner_stopped_stays_stopped(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.command("park", job=self.job(n)["id"])
        self.clock.t += 90 * 86400
        for _ in range(3):
            self.step()
        self.assertEqual(self.job(n)["state"], "parked")

    def test_the_owner_can_stop_a_job_that_is_already_parked(self):
        n = self.parked(self.BLOCKED, BUILD)
        self.command("park", job=self.job(n)["id"])
        self.clock.t += 90 * 86400
        for _ in range(3):
            self.step()
        self.assertEqual(self.job(n)["state"], "parked")

    def merged_while_parked(self):
        """A stopped job whose pull request a person merged. Its issue stays open, as a revert has none to close."""
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD, *[self.BLOCKED] * 9)
        self.plan("doctor", *[{"result": {"action": "park"}}] * 9)
        self.until(lambda: self.job(n)["pr_number"])
        job = self.job(n)
        self.e.park(job, "it stopped")
        sha = self.gh.sha(REPO, job["branch"])
        issue = self.gh.issues[(REPO, n)]
        self.gh.merge(REPO, job["pr_number"], sha, "By hand")
        self.gh.issues[(REPO, n)] = issue
        return n

    def test_a_pull_request_merged_by_hand_is_not_built_again(self):
        n = self.merged_while_parked()
        built = len(self.calls("builder"))
        self.clock.t += 3600
        self.until(self.state_is(n, "done"), 5)
        self.assertEqual(len(self.events("merged")), 1)
        self.assertEqual(len(self.calls("builder")), built)
        self.assertEqual(self.errors(), [])

    def test_a_job_stopped_for_good_is_finished_by_a_merge_too(self):
        n = self.merged_while_parked()
        self.command("park", job=self.job(n)["id"])
        self.clock.t += 3600
        self.until(self.state_is(n, "done"), 5)

    def test_a_retry_of_a_job_merged_by_hand_finishes_it(self):
        n = self.merged_while_parked()
        out = self.command("retry", job=self.job(n)["id"])
        self.assertIn("already merged", out["text"])
        self.assertEqual(self.job(n)["state"], "done")

    def test_a_pull_request_somebody_closed_is_left_alone(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.until(lambda: self.job(n)["pr_number"])
        self.gh.prs[(REPO, self.job(n)["pr_number"])]["state"] = "closed"
        self.until(self.state_is(n, "parked"))
        self.clock.t += 90 * 86400
        for _ in range(3):
            self.step()
        self.assertEqual(self.job(n)["state"], "parked")

    def test_the_first_warning_about_extra_files_never_parks_a_job(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan(
            "triage",
            {
                "result": {
                    "acceptance": ["grep -q two src/a.txt"],
                    "files": ["src/a.txt"],
                }
            },
        )
        bad = [{"files": {"src/a.txt": f"{i}\n"}} for i in range(3)]
        extra = {"src/a.txt": "two\n", "docs/decisions/issue.md": "Why.\n"}
        self.plan("builder", *bad, {"files": extra}, {"files": extra})
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done", self.job(n)["wait_reason"])

    def test_no_second_command_is_lost_from_an_acceptance_line(self):
        for line in ("`a b`", "`a b`.", "`a b` passes", "`a b`, with the new case."):
            self.assertEqual(command_in(line), "a b", line)
        for line in (
            "a b",
            "`a` and `b` both pass",
            "`a` && b",
            "`a`; b",
            "`a` | b",
            "`a` passes && b",
        ):
            self.assertEqual(command_in(line), line)

    def test_an_acceptance_command_inside_a_sentence_still_runs(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        said = "`grep -q two src/a.txt` passes, including the new case."
        self.plan("triage", {"result": {"acceptance": [said]}})
        self.plan("builder", BUILD)
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done", self.job(n)["wait_reason"])
        self.assertEqual(len(self.calls("builder")), 1)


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

    def test_a_review_is_applied_after_a_rename(self):
        self.review_after_rename()

    def test_a_review_is_applied_after_a_rename_to_a_name_in_use(self):
        self.gh.add_repo("me/renamed", {"README.md": "another project"})
        self.e.repo({"full_name": "me/renamed", "default_branch": "main"})
        self.review_after_rename()

    def review_after_rename(self):
        snapshot, ids = self.gh.snapshot, {REPO: 7, "me/renamed": 8}

        def with_id():
            out = snapshot()
            for r in out["repos"]:
                r["id"] = ids[r["full_name"]]
            return out

        self.gh.snapshot = with_id
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        self.plan("builder", BUILD)
        self.until(lambda: any(a["role"] == "reviewer" for a in self.live()))
        new = "me/renamed"
        ids = {new: 7}
        self.gh.repos[new] = self.gh.repos.pop(REPO)
        for table in (self.gh.issues, self.gh.prs):
            for key in list(table):
                table[(new, key[1])] = table.pop(key)
        self.e.poll_at.pop("sync", None)
        self.e.sync()
        self.until(self.state_is(n, "done", "parked"))
        self.assertEqual(self.job(n)["state"], "done")
        self.assertEqual(len(self.gh.merges), 1)

    def test_a_renamed_repository_stays_disabled(self):
        self.e.sync()
        self.command("enable", repo="demo", on=False)
        with self.s.tx():
            self.e.renamed({7: REPO})
            self.e.renamed({7: "me/renamed"})
        self.assertIsNotNone(self.s.meta("off:me/renamed"))
        names = self.s.all("SELECT full_name FROM repo")
        self.assertEqual([r["full_name"] for r in names], ["me/renamed"])

    def test_a_name_that_changes_hands_loses_its_tokens(self):
        with self.s.tx():
            self.e.renamed({7: REPO, 8: "me/b"})
            self.e.renamed({7: "me/c", 8: REPO})
        self.assertEqual(self.gh.forgotten, {REPO, "me/b", "me/c"})
        gh = GitHub({})
        gh.tokens = {(REPO, ()): ("x", 0), ("me/other", ()): ("y", 0)}
        gh.forget({REPO})
        self.assertEqual(list(gh.tokens), [("me/other", ())])

    def test_writes_that_wait_follow_a_renamed_repository(self):
        self.gh.add_repo("me/b", {"README.md": "x"})
        self.e.sync()
        with self.s.tx():
            self.e.renamed({7: REPO, 8: "me/b"})
            for name in (REPO, "me/b"):
                self.s.send(f"c-{name}", "comment", repo=name, number=1, body=name)
            self.e.renamed({7: "me/b", 8: REPO})
        outbox.deliver(self.e)
        self.assertEqual(
            {(c["repo"], c["body"]) for c in self.gh.posted},
            {("me/b", REPO), (REPO, "me/b")},
        )

    def test_a_repository_without_settings_does_not_take_over_those_left_behind(self):
        self.gh.add_repo("me/b", {"README.md": "x"})
        repos = self.e.cfg["repos"]
        repos["me/b"] = {"checks": ["true"]}
        self.addCleanup(repos.pop, "me/b")
        self.e.sync()
        with self.s.tx():
            self.e.renamed({7: REPO, 8: "me/b"})
            self.e.renamed({7: "me/b", 8: "me/c"})
        self.assertEqual(self.e.repo_cfg("me/b"), {})
        self.assertEqual(self.e.repo_cfg("me/c"), {"checks": ["true"]})
        self.s.meta("cfg:me/b", "me/removed")  # an entry that was there and is no more
        self.assertEqual(self.e.repo_cfg("me/b"), {})
        repos["me/b"] = {"checks": ["false"]}
        self.assertEqual(self.e.repo_cfg("me/b"), {"checks": ["false"]})

    def test_settings_follow_a_repository_onto_a_name_with_an_entry(self):
        self.gh.add_repo("me/b", {"README.md": "x"})
        repos = self.e.cfg["repos"]
        self.addCleanup(repos.update, dict(repos))
        repos.update({"me/b": {"risk": "high"}, REPO: {"checks": ["true"]}})
        self.e.sync()
        with self.s.tx():
            self.e.renamed({7: REPO, 8: "me/b"})
            self.e.renamed({7: "me/b", 8: REPO})
        self.assertTrue(self.e.high_risk(REPO))
        self.assertEqual(self.e.repo_cfg("me/b"), {"checks": ["true"]})
        said = self.s.val("SELECT payload_json FROM outbox WHERE idem_key LIKE 'renamed-me/b-%'")
        self.assertIn("do not apply until you change them", said)
        with self.s.tx():
            self.e.renamed({7: REPO, 8: "me/b"})
            self.assertTrue(self.e.high_risk("me/b"))
            self.assertEqual(self.e.repo_cfg(REPO), {"checks": ["true"]})
            self.e.renamed({7: "me/b", 8: REPO})
        self.assertTrue(self.e.high_risk(REPO))
        repos[REPO] = {"checks": ["true"], "risk": "low"}  # the owner's word on it
        self.assertFalse(self.e.high_risk(REPO))
        repos["me/ahead"] = {"risk": "high"}  # added before the rename
        with self.s.tx():
            self.e.renamed({7: "me/ahead"})
        self.assertTrue(self.e.high_risk("me/ahead"))

    def test_a_rename_keeps_what_was_settled_for_each_pull_request(self):
        self.gh.add_repo("me/demo2", {"README.md": "x"})
        self.e.sync()
        with self.s.tx():
            self.e.renamed({7: REPO, 8: "me/demo2"})
            for k in (
                f"dep:{REPO}#7",
                f"dep-skipped:{REPO}#8",
                f"cut:{REPO}@abc",
                f"red:{REPO}",
                f"unread:{REPO}",
            ):
                self.s.meta(k, "old")
            self.s.meta("dep:me/demo2#7", "other")
            self.e.renamed({7: "me/new", 8: "me/demo2"})
        for k in (
            "dep:me/new#7",
            "dep-skipped:me/new#8",
            "cut:me/new@abc",
            "red:me/new",
            "unread:me/new",
        ):
            self.assertEqual(self.s.meta(k), "old", k)
        self.assertIsNone(self.s.meta(f"dep:{REPO}#7"))
        self.assertEqual(self.s.meta("dep:me/demo2#7"), "other")

    def test_a_name_taken_from_a_deleted_repository_keeps_the_disabled_state(self):
        self.gh.add_repo("me/v2", {"README.md": "x"})
        self.enable()
        self.command("enable", repo="me/v2", on=False)
        with self.s.tx():
            self.e.renamed({7: REPO, 8: "me/v2"})
        ids = {
            r["full_name"]: r["id"] for r in self.s.all("SELECT id, full_name FROM repo")
        }

        def rows():
            found = self.s.all("SELECT id, full_name FROM repo")
            return {r["id"]: r["full_name"] for r in found}

        with self.s.tx():
            self.e.renamed({8: REPO})
        aside = f"{REPO}.gone{ids[REPO]}"
        self.assertEqual(rows(), {ids[REPO]: aside, ids["me/v2"]: REPO})
        self.assertIsNotNone(self.s.meta(f"off:{REPO}"))
        self.assertIsNone(self.s.meta(f"off:{aside}"))
        # It was only missing from one sync: it was renamed too.
        with self.s.tx():
            self.e.renamed({8: REPO, 7: "me/back"})
        self.assertEqual(rows(), {ids[REPO]: "me/back", ids["me/v2"]: REPO})

    def test_repositories_that_take_each_others_names_keep_their_rows(self):
        self.gh.add_repo("me/b", {"README.md": "x"})
        self.e.sync()
        self.command("enable", repo="me/b", on=False)
        ids = {
            r["full_name"]: r["id"] for r in self.s.all("SELECT id, full_name FROM repo")
        }
        with self.s.tx():
            self.e.renamed({7: REPO, 8: "me/b"})
        # The one that takes a name comes before the one that gives it up; then the two swap.
        for now in ({8: REPO, 7: "me/c"}, {8: "me/c", 7: REPO}):
            with self.s.tx():
                self.e.renamed(now)
            rows = {
                r["full_name"]: r["id"]
                for r in self.s.all("SELECT id, full_name FROM repo")
            }
            self.assertEqual(rows, {now[7]: ids[REPO], now[8]: ids["me/b"]})
            self.assertIsNotNone(self.s.meta(f"off:{now[8]}"))
            self.assertIsNone(self.s.meta(f"off:{now[7]}"))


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


class Settled(Case):
    """Nothing is left open or held behind a job that has ended."""

    def sync_again(self):
        self.e.poll_at.pop("sync", None)
        self.e.sync()

    def asked(self):
        n = self.gh.issue(REPO, "Ask")
        self.enable()
        jid = self.job(n)["id"]
        self.s.ask(
            "Which?", [{"label": "A", "action": "answer"}], "A", "other", {}, jid
        )
        return n, jid

    def test_a_merge_by_hand_closes_the_open_question(self):
        n, jid = self.asked()
        self.s.move(jid, "needs_decision", "asked")
        self.s.update("job", jid, pr_number=7, branch="foreman/x")
        self.gh.prs[(REPO, 7)] = {
            "state": "closed",
            "merged": True,
            "merge_commit_sha": self.gh.sha(REPO),
            "author": "someone",
        }
        del self.gh.issues[(REPO, n)]
        self.sync_again()
        self.assertEqual(self.job(n)["state"], "done")
        self.assertEqual(len(self.events("merged")), 1)
        self.assertIsNone(self.s.val("SELECT 1 FROM decision WHERE answer IS NULL"))

    def test_reopening_closes_the_open_question(self):
        n, jid = self.asked()
        self.s.move(jid, "done", "closed")
        self.s.set_ctx(jid, closed=True)
        self.sync_again()
        self.assertEqual(self.job(n)["state"], "ready")
        self.assertIsNone(self.s.val("SELECT 1 FROM decision WHERE answer IS NULL"))

    def half_split(self):
        """A split with part a filed and part b refused."""
        n = self.gh.issue(REPO, "Large")
        self.enable()
        jid = self.job(n)["id"]
        aid, fence = self.s.start_attempt("triage", "claude", "m", "h", 60, job_id=jid)
        self.s.finish_attempt(aid, fence, "succeeded")
        self.s.set_ctx(jid, pending="split", parts=[A, B])
        self.gh.fail["create_issue"] = [None, GitHubError("no", 422)]
        with self.assertRaises(GitHubError):
            goals.split(self.e, self.s.job(jid), [A, B])
        part = self.s.job(self.s.job(jid)["ctx"]["split"]["a"])
        self.assertTrue(part["ctx"]["held"])
        return n, jid, part["id"]

    def check_let_go(self, part):
        job = self.s.job(part)
        self.assertEqual(job["state"], "parked")
        self.assertIn("the split did not finish", job["wait_reason"])
        self.assertNotIn("held", job["ctx"])

    def test_parking_a_half_split_job_parks_its_parts(self):
        _, jid, part = self.half_split()
        self.command("park", job=jid)
        self.check_let_go(part)

    def test_a_label_on_a_half_split_job_parks_its_parts(self):
        n, _, part = self.half_split()
        self.gh.issues[(REPO, n)]["labels"].append("bot:stop")
        self.sync_again()
        self.check_let_go(part)

    def test_closing_a_half_split_job_parks_its_parts(self):
        n, _, part = self.half_split()
        del self.gh.issues[(REPO, n)]
        self.sync_again()
        self.check_let_go(part)

    def test_triage_that_no_longer_splits_parks_the_parts(self):
        _, jid, part = self.half_split()
        self.command("retry", job=jid)
        build = {"action": "build", "acceptance": ["true"], "files": [], "plan": "x"}
        self.e.on_triage(self.s.job(jid), None, {**build, "risk": "normal"})
        self.check_let_go(part)

    def test_a_part_parked_earlier_in_the_round_is_not_started(self):
        _, jid, part = self.half_split()
        self.sync_again()  # no work starts until the first read after enabling
        self.s.update("job", jid, priority=0)  # the parent is looked at first
        self.gh.fail["create_issue"] = [GitHubError("no", 422)] * 2
        self.e.start_work()
        self.clock.t += 3700
        self.e.start_work()
        self.assertEqual(self.s.job(jid)["state"], "parked")
        self.check_let_go(part)

    def test_stopping_a_goal_says_why_its_parts_are_parked(self):
        gid, part = self.half_plan()
        self.command("stop_goal", goal=gid)
        self.assertEqual(self.s.job(part)["wait_reason"], "stopped by the owner")

    def split_again(self, jid, parts):
        self.command("park", job=jid)
        self.command("retry", job=jid)
        plan = {"action": "split", "split": parts, "risk": "normal"}
        self.e.on_triage(self.s.job(jid), None, plan)
        goals.split(self.e, self.s.job(jid), parts)
        self.assertEqual(self.s.job(jid)["state"], "done")

    def check_can_start(self, *numbers):
        for job in (self.s.job(j) for j in numbers):
            self.assertEqual(job["state"], "ready", job["title"])
            self.assertNotIn("held", job["ctx"])

    def test_a_retried_split_takes_its_parked_parts_up_again(self):
        _, jid, part = self.half_split()
        self.split_again(jid, [A, B])
        b = self.s.val("SELECT id FROM job WHERE title='Add b'")
        self.check_can_start(part, b)
        deps = self.s.all("SELECT job_id, needs_job_id FROM job_dep")
        self.assertEqual(deps, [{"job_id": b, "needs_job_id": part}])

    def test_a_part_whose_issue_was_closed_is_filed_again(self):
        _, jid, part = self.half_split()
        self.command("park", job=jid)
        self.gh.close_issue(REPO, self.s.job(part)["issue_number"])
        self.sync_again()
        self.assertEqual(self.s.job(part)["state"], "done")
        self.split_again(jid, [A, B])
        new = self.s.val("SELECT id FROM job WHERE title='Add a' AND id!=?", part)
        b = self.s.val("SELECT id FROM job WHERE title='Add b'")
        self.assertEqual(self.s.val("SELECT needs_job_id FROM job_dep"), new)
        self.sync_again()
        self.assertEqual(self.s.job(part)["state"], "done")
        self.check_can_start(new, b)

    def test_the_part_filed_for_a_closed_one_is_found_again(self):
        _, jid, part = self.half_split()
        self.command("park", job=jid)
        self.gh.close_issue(REPO, self.s.job(part)["issue_number"])
        self.sync_again()
        self.gh.fail["create_issue"] = [None, GitHubError("no", 422)]
        with self.assertRaises(GitHubError):
            self.split_again(jid, [A, B])
        new = self.s.job(jid)["ctx"]["split"]["a"]
        self.assertNotEqual(new, part)
        self.split_again(jid, [A, B])
        self.assertEqual(self.s.val("SELECT needs_job_id FROM job_dep"), new)
        self.check_can_start(new)
        self.assertEqual(self.s.job(part)["state"], "done")
        b = self.s.val("SELECT body FROM job WHERE title=?", B["title"])
        self.assertNotIn("In place of", b)

    def test_a_second_split_cannot_lower_the_risk_of_a_part(self):
        _, jid, part = self.half_split()
        self.s.update("job", part, risk="high")
        self.split_again(jid, [A, B])
        self.assertEqual(self.s.job(part)["risk"], "high")

    def test_reopening_a_job_that_never_merged_needs_no_mirror(self):
        n = self.gh.issue(REPO, "Fix it")
        self.enable()
        jid = self.job(n)["id"]
        self.s.move(jid, "done", "closed")
        self.s.set_ctx(jid, closed=True)
        self.e.repos.clear()
        with mock.patch.object(self.e, "repo", side_effect=GitHubError("no", 404)):
            self.sync_again()
        self.assertEqual(self.job(n)["state"], "ready")

    def test_a_pull_request_that_is_gone_does_not_stop_the_sync(self):
        n = self.gh.issue(REPO, "Fix it")
        self.enable()
        self.s.update("job", self.job(n)["id"], pr_number=12)
        self.command("park", job=self.job(n)["id"])
        del self.gh.issues[(REPO, n)]
        new = self.gh.issue(REPO, "Fix that")
        with mock.patch.object(self.gh, "pr", side_effect=GitHubError("no", 404)):
            self.sync_again()
        self.assertEqual(self.job(n)["state"], "done")
        self.assertIsNotNone(self.job(new))

    def test_a_pull_request_that_cannot_be_read_holds_up_only_its_own_job(self):
        first, second = (self.gh.issue(REPO, t) for t in ("One", "Two"))
        self.enable()
        for number, n in enumerate((first, second), 11):
            self.s.update("job", self.job(n)["id"], pr_number=number)
            del self.gh.issues[(REPO, n)]
        new = self.gh.issue(REPO, "Three")

        def pr(repo, number):
            if number == 12:
                raise GitHubError("bad gateway", 502)
            return {"state": "closed"}

        with mock.patch.object(self.gh, "pr", pr):
            self.sync_again()
        self.assertEqual(self.job(first)["state"], "done")
        self.assertEqual(self.job(second)["state"], "ready")
        self.assertIsNotNone(self.job(new))
        self.assertTrue(self.s.meta(f"unread:{REPO}"))
        with mock.patch.object(self.gh, "pr", return_value={"state": "closed"}):
            self.sync_again()
        self.assertEqual(self.job(second)["state"], "done")

    def test_a_revert_check_that_fails_holds_up_only_its_own_job(self):
        n = self.gh.issue(REPO, "Fix it")
        self.enable()
        jid = self.job(n)["id"]
        self.s.move(jid, "done", "closed")
        self.s.set_ctx(jid, closed=True)
        new = self.gh.issue(REPO, "Fix that")
        with mock.patch.object(self.e, "check_revert", side_effect=GitError("no")):
            self.sync_again()
            self.assertEqual(self.job(n)["state"], "done")
            self.assertIsNotNone(self.job(new))
            self.clock.t += 3600
            self.sync_again()
        self.assertEqual(self.job(n)["state"], "ready")
        said = "SELECT count(*) FROM outbox WHERE idem_key LIKE 'revert:%'"
        self.assertEqual(self.s.val(said), 1)

    def test_a_canary_with_an_odd_answer_is_not_started_again_at_once(self):
        self.s.db.execute("UPDATE provider SET breaker='half_open' WHERE name='codex'")
        aid, _ = self.s.start_attempt("canary", "codex", "m", "h", 60)
        self.e.give_up(
            self.s.one("SELECT * FROM attempt WHERE id=?", aid), TypeError("odd")
        )
        self.assertEqual(
            self.s.val("SELECT breaker FROM provider WHERE name='codex'"), "open"
        )

    def test_a_codex_run_stopped_by_a_bug_is_counted(self):
        n = self.gh.issue(REPO, "Fix it")
        self.enable()
        aid, _ = self.s.start_attempt(
            "builder", "codex", "m", "h", 3600, job_id=self.job(n)["id"]
        )
        self.s.update("attempt", aid, state="running", pid=4242)
        self.s.meta(f"cap:{aid}", 1000)
        self.s.update("attempt", aid, lease_until=self.s.now())
        a = self.s.one("SELECT * FROM attempt WHERE id=?", aid)
        with (
            mock.patch.object(workers, "alive", return_value=True),
            mock.patch.object(workers, "kill"),
        ):
            self.e.give_up(a, TypeError("odd"))
        a = self.s.one("SELECT * FROM attempt WHERE id=?", aid)
        self.assertEqual((a["state"], a["input_tokens"]), ("failed", 1000))

    def test_new_work_under_the_key_of_a_finished_part_is_filed(self):
        _, jid, part = self.half_split()
        self.command("park", job=jid)
        self.command("retry", job=part)
        self.s.db.execute("UPDATE job SET state='done' WHERE id=?", (part,))
        self.split_again(jid, [{**A, "title": "Something else"}, B])
        new = self.s.val("SELECT id FROM job WHERE title='Something else'")
        self.assertIsNotNone(new)
        self.assertEqual(self.s.val("SELECT needs_job_id FROM job_dep"), new)

    def test_what_needs_a_part_labeled_while_filing_waits_for_it(self):
        _, jid, part = self.half_split()
        n = self.s.job(part)["issue_number"]
        self.gh.issues[(REPO, n)]["labels"].append("bot:stop")
        self.sync_again()
        self.assertEqual(self.s.job(part)["state"], "parked")
        goals.split(self.e, self.s.job(jid), [A, B])
        self.assertEqual(self.s.val("SELECT needs_job_id FROM job_dep"), part)

    def test_new_work_under_an_old_key_is_filed(self):
        _, jid, part = self.half_split()
        self.split_again(jid, [{**A, "title": "Something else"}, B])
        new = self.s.val("SELECT id FROM job WHERE title='Something else'")
        b = self.s.val("SELECT id FROM job WHERE title='Add b'")
        self.check_can_start(new, b)
        self.assertEqual(self.s.val("SELECT needs_job_id FROM job_dep"), new)
        self.assertEqual(self.s.job(part)["state"], "parked")

    def test_a_deleted_part_does_not_break_giving_up_a_plan(self):
        self.enable()
        gid = goals.create(self.e, REPO, "Build it", "cli", "owner")
        goals.set_ctx(self.s, gid, to_file=[A, C, B])
        self.s.update("goal", gid, state="active")
        refused = [GitHubError("too long", 422) for _ in range(5)]
        self.gh.fail["create_issue"] = [None, None, *refused]
        for n in range(5):
            with self.assertRaises(GitHubError):
                goals.file_or_give_up(self.e, goals.goal_row(self.s, gid))
            if not n:
                first = self.s.job(self.s.val("SELECT min(id) FROM job"))
                self.e.drop(first, {"bot:stop"})
        goal = goals.goal_row(self.s, gid)
        self.assertEqual(goal["state"], "parked")
        self.assertIn("GitHub refused", goal["result"])
        left = self.s.job(self.s.val("SELECT id FROM job WHERE title='Add c'"))
        self.assertEqual(left["state"], "parked")
        self.assertNotIn("held", left["ctx"])

    def test_a_push_that_would_undo_the_default_branch_is_redone(self):
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        again = {"files": {"src/a.txt": "three\n"}}
        self.plan("builder", BUILD, again, again)  # the third is the redo
        self.until(self.state_is(n, "reviewing"))
        self.s.meta("paused", "test")
        self.until(self.state_is(n, "merging"))
        # The default branch is brought in and pushed, and the reply is lost.
        self.gh.commit(REPO, {"src/other.txt": "x\n"})
        job = self.job(n)
        repo = self.e.repo(job)
        repo.fetch()
        merge = repo.merge_main(job["ctx"]["head"])
        repo.push(merge, job["branch"])
        self.s.set_ctx(job["id"], pushing=merge)
        self.command("retry", job=job["id"], switch=True)
        self.s.meta("paused", "")
        self.until(self.state_is(n, "done", "parked"), limit=100)
        self.assertEqual(self.job(n)["state"], "done", self.job(n)["wait_reason"])
        self.assertEqual(self.gh.show(REPO, "src/other.txt"), "x")
        self.assertEqual(self.gh.show(REPO, "src/a.txt"), "three")
        self.assertEqual(len(self.events("redo_on_branch")), 1)

    def test_a_split_again_without_parking_files_the_new_work(self):
        _, jid, part = self.half_split()
        self.command("retry", job=jid)
        parts = [{**A, "title": "Something else"}, B]
        plan = {"action": "split", "split": parts, "risk": "normal"}
        self.e.on_triage(self.s.job(jid), None, plan)
        goals.split(self.e, self.s.job(jid), parts)
        new = self.s.val("SELECT id FROM job WHERE title='Something else'")
        self.assertIsNotNone(new)
        self.check_can_start(new)
        self.assertEqual(self.s.job(part)["state"], "parked")

    def half_plan(self):
        """A goal with part a filed and part b, which needs it, not yet."""
        self.enable()
        gid = goals.create(self.e, REPO, "Build it", "cli", "owner")
        goals.set_ctx(self.s, gid, to_file=[A, B])
        self.s.update("goal", gid, state="active")
        self.gh.fail["create_issue"] = [None, GitHubError("502", 502)]
        with self.assertRaises(GitHubError):
            goals.file_or_give_up(self.e, goals.goal_row(self.s, gid))
        return gid, self.s.val("SELECT id FROM job WHERE title='Add a'")

    def test_retrying_a_part_keeps_it_held_while_the_plan_is_filed(self):
        _, part = self.half_plan()
        out = self.command("retry", job=part)
        self.assertIn("once the rest", out["text"])
        self.assertIn("held", self.s.job(part)["ctx"])

    def test_retrying_a_part_keeps_it_held_while_its_parent_splits(self):
        _, _, part = self.half_split()
        self.command("retry", job=part)
        self.assertIn("held", self.s.job(part)["ctx"])

    def test_stopping_a_goal_links_its_filed_parts(self):
        gid, a = self.half_plan()
        goals.file_one(self.e, REPO, 1, B, "mark b", gid)
        b = self.s.val("SELECT id FROM job WHERE title='Add b'")
        goals.set_ctx(self.s, gid, filed={"a": a, "b": b})
        self.command("stop_goal", goal=gid)
        deps = self.s.all("SELECT job_id, needs_job_id FROM job_dep")
        self.assertEqual(deps, [{"job_id": b, "needs_job_id": a}])
        for part in (a, b):
            self.command("retry", job=part)
            self.assertNotIn("held", self.s.job(part)["ctx"])

    def test_a_part_that_needs_an_unfiled_one_keeps_its_other_links(self):
        gid, a = self.half_plan()
        needs_both = {**B, "depends_on": ["a", "c"]}
        goals.file_one(self.e, REPO, 1, needs_both, "mark b", gid)
        b = self.s.val("SELECT id FROM job WHERE title='Add b'")
        goals.park_parts(self.e, [A, needs_both, C], {"a": a, "b": b}, "stopped")
        deps = self.s.all("SELECT job_id, needs_job_id FROM job_dep")
        self.assertEqual(deps, [{"job_id": b, "needs_job_id": a}])

    def test_a_goal_that_keeps_failing_parks_its_filed_parts(self):
        gid, part = self.half_plan()

        def broken(*args):
            raise ValueError("malformed reply")

        self.gh.find_issue = broken
        self.clock.t += 600
        goals.start(self.e, None)
        self.clock.t += 3700
        goals.start(self.e, None)
        self.assertEqual(goals.goal_row(self.s, gid)["state"], "parked")
        self.assertIn("malformed reply", self.s.job(part)["wait_reason"])
        self.assertEqual(self.s.job(part)["state"], "parked")
        self.assertNotIn("held", self.s.job(part)["ctx"])

    def test_refusals_are_counted_for_each_issue(self):
        self.enable()
        gid = goals.create(self.e, REPO, "Build it", "cli", "owner")
        goals.set_ctx(self.s, gid, to_file=[A, B])
        self.s.update("goal", gid, state="active")
        no = [GitHubError("no", 403) for _ in range(4)]
        self.gh.fail["create_issue"] = [*no, None, GitHubError("no", 422)]
        for _ in range(5):
            with self.assertRaises(GitHubError):
                goals.file_or_give_up(self.e, goals.goal_row(self.s, gid))
        goal = goals.goal_row(self.s, gid)
        self.assertEqual((goal["state"], goal["ctx"]["refused"]), ("active", 1))

    def test_the_split_comment_names_no_missing_part(self):
        _, jid, part = self.half_split()
        self.s.db.execute("DELETE FROM job WHERE id=?", (part,))
        goals.split(self.e, self.s.job(jid), [A, B])
        said = self.s.val(
            "SELECT payload_json FROM outbox WHERE idem_key LIKE 'split%'"
        )
        self.assertIn("Split into #", said)
        self.assertNotIn("None", said)

    def goal_that_raises(self, error):
        self.enable()
        self.command("goal", repo="demo", text="Build it")

        def fail(*args):
            raise error

        patch = mock.patch("foreman.goals.start_one", fail)
        patch.start()
        self.addCleanup(patch.stop)

        def tries(seconds):
            goals.start(self.e, None)
            self.clock.t += seconds
            goals.start(self.e, None)
            return self.s.val("SELECT state FROM goal")

        return tries

    def test_a_slow_command_never_parks_a_goal(self):
        tries = self.goal_that_raises(subprocess.TimeoutExpired("git", 60))
        self.assertEqual(tries(7200), "specifying")

    def test_an_unexpected_error_parks_a_goal_only_when_it_lasts(self):
        tries = self.goal_that_raises(TypeError("odd value"))
        self.assertEqual(tries(60), "specifying")
        self.assertEqual(tries(3700), "parked")


class Renamed(Case):
    config = {"repos": {REPO: {"risk": "high", "protected": ["src/**"]}}}

    def test_a_renamed_repository_keeps_its_settings(self):
        snapshot = self.gh.snapshot
        name = REPO

        def with_id():
            out = snapshot()
            out["repos"][0].update(id=7, full_name=name)
            return out

        self.gh.snapshot = with_id
        for name in (REPO, "me/renamed", "me/again"):
            self.e.poll_at.pop("sync", None)
            self.e.sync()
            self.assertTrue(self.e.high_risk(name), name)
            self.assertEqual(self.e.repo_cfg(name)["protected"], ["src/**"])
            self.assertEqual(self.s.val("SELECT risk FROM repo"), "high")
        self.assertIn(
            "still apply",
            self.s.val(
                "SELECT payload_json FROM outbox WHERE idem_key LIKE 'renamed%'"
            ),
        )


class ManyRepositories(Case):
    def sync_again(self):
        self.e.poll_at.pop("sync", None)
        self.e.sync()

    def test_a_new_repository_under_an_old_name_does_not_end_the_old_ones_jobs(self):
        snapshot = self.gh.snapshot
        names = {7: REPO}

        def with_ids():
            out = snapshot()
            row = out["repos"][0]
            empty = {**row, "issues": [], "issue_count": 0}
            out["repos"] = [
                {**(row if i == 7 else empty), "id": i, "full_name": name}
                for i, name in names.items()
            ]
            return out

        repos = self.e.cfg["repos"]
        repos[REPO] = {"checks": ["true"]}
        self.addCleanup(repos.pop, REPO)
        self.gh.snapshot = with_ids
        self.gh.issue(REPO, "A")
        self.sync_again()
        jid = self.s.val("SELECT id FROM job")
        names = {8: REPO, 7: "me/renamed"}
        self.sync_again()
        job = self.s.job(jid)
        self.assertEqual((job["full_name"], job["state"]), ("me/renamed", "ready"))
        self.assertEqual(self.e.repo_cfg("me/renamed"), {"checks": ["true"]})
        self.assertEqual(self.e.repo_cfg(REPO), {})
        self.assertEqual(self.s.val("SELECT count(*) FROM job"), 1)

    def test_a_new_repository_does_not_take_the_row_of_a_missing_one(self):
        snapshot = self.gh.snapshot
        names = {7: REPO}

        def with_ids():
            out = snapshot()
            row = out["repos"][0]
            empty = {**row, "issues": [], "issue_count": 0}
            out["repos"] = [
                {**(row if i == 7 else empty), "id": i, "full_name": name}
                for i, name in names.items()
            ]
            return out

        def rows():
            found = self.s.all("SELECT id, full_name, enabled FROM repo")
            return {r["full_name"]: (r["id"], r["enabled"]) for r in found}

        self.gh.snapshot = with_ids
        self.gh.issue(REPO, "A")
        self.enable()
        jid, (first, _) = self.s.val("SELECT id FROM job"), rows()[REPO]
        names = {8: REPO}  # the first was renamed and archived
        self.sync_again()
        self.assertEqual(rows()[f"{REPO}.gone{first}"], (first, 1))
        second, on = rows()[REPO]
        self.assertEqual(on, 0)
        self.assertEqual(self.s.job(jid)["state"], "ready")
        names = {8: REPO, 7: "me/back"}
        self.sync_again()
        self.assertEqual(rows(), {"me/back": (first, 1), REPO: (second, 0)})
        job = self.s.job(jid)
        self.assertEqual((job["full_name"], job["state"]), ("me/back", "ready"))

    def test_a_repository_that_cannot_be_read_stops_no_other_and_is_reported(self):
        other = "me/other"
        self.gh.add_repo(other, {"README.md": "x"})
        self.sync_again()
        real, broken = self.e.sync_repo, TypeError("odd value")

        def sync_repo(r):
            if r["full_name"] == REPO:
                raise broken
            return real(r)

        said = "SELECT count(*) FROM outbox WHERE idem_key LIKE 'unread-%'"
        with mock.patch.object(self.e, "sync_repo", sync_repo):
            for broken in (TypeError("odd value"), GitHubError("no", 422)):
                n = self.gh.issue(other, "A")
                self.sync_again()
                self.assertTrue(
                    self.s.val("SELECT 1 FROM job WHERE issue_number=?", n), broken
                )
            self.assertTrue(self.s.meta("github_error"))
            self.assertEqual(self.s.val(said), 0)
            for _ in range(2):
                self.clock.t += 3600
                self.sync_again()
            self.assertEqual(self.s.val(said), 1)
        errors = [
            json.loads(r["data_json"])
            for r in self.s.all("SELECT data_json FROM event WHERE kind='step_error'")
        ]
        self.assertIn(REPO, [e.get("repo") for e in errors])
        self.sync_again()
        self.assertFalse(self.s.meta("github_error"))
        self.assertFalse(self.s.meta(f"unread:{REPO}"))


class FaultPaths(Fault):
    def test_a_worker_whose_pid_was_not_recorded_is_stopped(self):
        n = self.issue()
        self.plan("builder", {"hang": 30})
        a = self.running("builder")
        self.s.update("attempt", a["id"], pid=None)
        self.command("park", job=self.job(n)["id"])
        self.assertFalse(workers.alive(a["pid"], self.e.run_dir(a["id"])))

    def test_the_token_cap_is_saved_before_the_worker_starts(self):
        self.issue()
        real, caps = workers.spawn, []

        def spawn(cmd, cwd, run_dir, prompt, env):
            caps.append(self.s.meta(f"cap:{run_dir.name}"))
            return real(cmd, cwd, run_dir, prompt, env)

        with mock.patch.object(workers, "spawn", spawn):
            self.running("triage")
        self.assertTrue(caps and all(caps), caps)

    def test_a_retry_by_the_doctor_withdraws_the_open_question(self):
        n = self.issue()
        jid = self.job(n)["id"]
        self.s.ask(
            "Which?", [{"label": "A", "action": "answer"}], "A", "other", {}, jid
        )
        aid, _ = self.s.start_attempt("doctor", "claude", "m", "h", 60, job_id=jid)
        said = {"action": "retry", "diagnosis": "x", "advice": "y"}
        self.e.on_doctor(self.s.job(jid), {"id": aid}, said)
        self.assertIsNone(self.s.val("SELECT 1 FROM decision WHERE answer IS NULL"))

    def test_a_result_nothing_can_use_stops_only_its_own_job(self):
        first = self.issue("First")
        self.plan("triage", {"hang": 30})
        a = self.running("triage")
        real = self.e.watch

        def watch(attempt, now):
            if attempt["id"] == a["id"]:
                raise TypeError("odd value")
            real(attempt, now)

        self.e.watch = watch
        second = self.gh.issue(REPO, "Second")
        self.e.poll_at.pop("sync", None)
        self.plan("builder", BUILD)
        self.until(self.state_is(second, "done"))
        self.assertEqual(self.job(first)["state"], "parked")
        self.assertFalse(workers.alive(a["pid"], self.e.run_dir(a["id"])))

    def test_a_revert_is_seen_before_a_reopened_job_is_reset(self):
        n = self.issue()
        self.command("teach", category="migration", repo="demo")
        files = {"migrations/1.sql": "x\n"}
        self.plan(
            "builder", {"files": files, "result": {"extra_files": ["migrations/**"]}}
        )
        self.plan("decider", {"result": {"answer": "Merge it"}})
        self.until(self.state_is(n, "done"))
        number = self.job(n)["pr_number"]
        self.gh.commit(REPO, {"src/z": "z"}, f"Revert it\n\nReverts {REPO}#{number}")
        for _ in range(2):  # seen closed
            self.e.poll_at.pop("sync", None)
            self.e.sync()
        self.gh.issues[(REPO, n)] = {
            "number": n,
            "title": "Again",
            "body": "Please.",
            "author": "kennylhilljr",
            "labels": [],
            "created": "2026-01-01T00:00:00Z",
        }
        self.e.poll_at.pop("sync", None)
        self.e.sync()
        self.assertEqual(self.job(n)["state"], "ready")
        self.assertEqual(self.s.val("SELECT state FROM policy_rule"), "suspended")

    def test_a_dependency_merge_with_a_lost_reply_is_recorded(self):
        sha = self.gh.sha(REPO)
        git(
            "--git-dir",
            self.gh.repos[REPO],
            "update-ref",
            "refs/heads/dependabot/7",
            sha,
        )
        self.gh.prs[(REPO, 7)] = {
            "number": 7,
            "title": "Bump x from 1.2 to 2.0",
            "body": "",
            "state": "open",
            "author": "dependabot[bot]",
            "head": {"ref": "dependabot/7", "sha": sha, "repo": {"full_name": REPO}},
        }
        self.gh.files[(REPO, 7)] = ["go.mod"]
        self.enable()
        for _ in range(3):
            self.step(400)
            self.e.poll_at.pop("sync", None)
        self.gh.fail["merge_after"] = [GitHubError("no reply")]
        self.assertFalse(self.answer("Merge it")["ok"])
        self.assertTrue(self.answer("Merge it")["ok"])
        self.assertEqual(len(self.events("dependency_merged")), 1)
        self.assertIsNone(
            self.s.val(
                "SELECT 1 FROM outbox WHERE payload_json LIKE '%I did not merge%'"
            )
        )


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
