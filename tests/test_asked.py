"""Questions from agents that are not Foreman's own workers."""

import contextlib
import io
import json
from unittest import mock

from foreman import asked, cli, policy
from foreman.web import state

from .harness import REPO, Case


class Asked(Case):
    def ask(self, **args):
        out = self.command(
            "ask",
            **{
                "asker": "a session",
                "question": "Merge the green pull request?",
                "options": ["Yes", "No"],
                **args,
            },
        )
        self.assertTrue(out["ok"], out)
        return int(out["text"])

    def decision(self, did):
        return self.s.one("SELECT * FROM decision WHERE id=?", did)

    def told(self):
        return [t for t in self.sent if t.startswith("Question ")]

    def answered(self, did):
        return lambda: self.decision(did)["answer"]

    def test_foreman_answers_and_the_owner_is_not_told(self):
        self.plan("decider", {"result": {"answer": "Yes"}})
        did = self.ask()
        self.assertEqual(state(self.cfg)["questions"], [])
        self.until(self.answered(did), 5)
        d = self.decision(did)
        self.assertEqual((d["answer"], d["decided_by"]), ("Yes", "decider"))
        self.assertEqual(self.told(), [])
        self.assertEqual(self.errors(), [])
        prompt = self.calls("decider")[0]["prompt"]
        self.assertIn("Merge the green pull request?", prompt)
        self.assertIn("spending over a cap", prompt)

    def test_what_the_rules_keep_for_the_owner_goes_to_the_owner(self):
        did = self.ask(category="spend")
        self.step()
        self.assertEqual(self.calls("decider"), [])
        self.assertEqual(len(self.told()), 1)
        self.assertEqual([q["id"] for q in state(self.cfg)["questions"]], [did])
        self.command("answer", decision=did, label="No")
        self.assertEqual(self.decision(did)["decided_by"], "owner")

    def test_a_taught_rule_covers_an_agents_question(self):
        self.command("teach", category="migration", action="decide")
        self.plan("decider", {"result": {"answer": "Yes"}})
        did = self.ask(category="migration")
        self.until(self.answered(did), 5)
        self.assertEqual(self.s.val("SELECT used_count FROM policy_rule"), 1)

    def test_the_decider_can_hand_a_mislabeled_question_to_the_owner(self):
        self.plan("decider", {"result": {"answer": asked.OWNER}})
        did = self.ask(question="Buy the bigger plan?")
        self.until(self.told, 5)
        for _ in range(3):
            self.step()
        self.assertIsNone(self.decision(did)["answer"])
        self.assertEqual(len(self.calls("decider")), 1)

    def test_a_rule_removed_meanwhile_sends_the_answer_to_the_owner(self):
        self.command("teach", category="migration", action="decide")
        self.plan("decider", {"hang": 1, "result": {"answer": "Yes"}})
        did = self.ask(category="migration")
        self.e.tick()
        self.s.db.execute("UPDATE policy_rule SET state='removed'")
        self.until(self.told, 5)
        self.assertIsNone(self.decision(did)["answer"])

    def test_a_decider_that_keeps_failing_leaves_it_to_the_owner(self):
        self.plan("decider", *[{"error": "bad"}] * 9)
        self.ask()
        self.until(self.told, 12)
        self.assertEqual(len(self.calls("decider")), asked.TRIES)

    def test_a_decider_that_cannot_start_leaves_it_to_the_owner(self):
        self.ask()
        with mock.patch("foreman.workers.spawn", side_effect=OSError("no such file")):
            for _ in range(asked.TRIES):
                self.e.start_work()
                self.s.db.execute("UPDATE provider SET breaker='closed'")
        self.step()
        self.assertEqual(len(self.told()), 1)

    def test_the_owner_gets_a_question_foreman_could_not_answer_in_time(self):
        self.command("pause")
        self.ask(repo=None, asker="the build session")
        self.step()
        self.assertEqual(self.told(), [])
        self.clock.t += asked.TOO_LONG
        self.until(self.told, 3)
        self.assertIn("Asked by the build session", self.told()[0])
        self.assertEqual(len(state(self.cfg)["questions"]), 1)

    def test_a_broken_question_does_not_stop_the_jobs(self):
        self.ask()
        n = self.gh.issue(REPO, "Change one to two")
        self.enable()
        with mock.patch.object(asked, "text", side_effect=KeyError("x")):
            self.until(lambda: self.job(n)["state"] != "ready", 9)
        self.assertEqual(len(self.told()), 1)

    def test_a_rule_about_paths_only_ever_asks(self):
        policy.teach(
            self.s, "dependency", "ask", "owner", "x", match={"paths": ["uv.lock"]}
        )
        self.ask(category="dependency")
        self.step()
        self.assertEqual(len(self.told()), 1)

    def test_an_agent_that_asks_in_a_loop_is_refused(self):
        with mock.patch.object(asked, "A_DAY", 2):
            self.ask(question="1?")
            self.ask(question="2?")
            out = self.command("ask", asker="x", question="3?", options=["A", "B"])
        self.assertFalse(out["ok"])

    def test_the_same_question_is_asked_once(self):
        self.plan("decider", {"result": {"answer": "Yes"}})
        did = self.ask()
        self.assertEqual(self.ask(options=["No", "Yes"]), did)
        self.until(self.answered(did), 5)
        self.assertEqual(self.ask(), did)
        self.assertNotEqual(self.ask(options=["Yes", "Later"]), did)
        self.assertNotEqual(self.ask(asker="another session"), did)
        self.assertNotEqual(self.ask(category="spend"), did)
        self.clock.t += 3700
        self.assertNotEqual(self.ask(), did)

    def test_a_repository_foreman_does_not_run_stays_with_claude(self):
        self.e.sync()
        self.s.db.execute("UPDATE repo SET enabled=0")
        self.s.db.execute(
            "UPDATE provider SET breaker='open', open_until=9e9 WHERE name='claude'"
        )
        self.ask(repo="demo")
        for _ in range(3):
            self.step()
        self.assertEqual(self.calls("decider"), [])

    def test_a_question_that_cannot_be_used_is_refused(self):
        base = {"asker": "x", "question": "Q?", "options": ["A", "B"]}
        for bad in (
            {"options": ["A"]},
            {"recommended": "C"},
            {"category": "nonsense"},
            {"repo": "nobody/knows"},
            {"question": "Use ghp_" + "a" * 36 + "?"},
        ):
            self.assertFalse(self.command("ask", **{**base, **bad})["ok"], bad)
        self.assertEqual(self.s.val("SELECT count(*) FROM decision"), 0)

    def run_cli(self, *args):
        """The command, with Foreman answering it at once."""
        put = cli.inbox.put

        def put_and_run(*a, **k):
            cid = put(*a, **k)
            cli.inbox.drain(self.e)
            return cid

        out = io.StringIO()
        with (
            mock.patch.object(cli.config, "load", return_value=self.cfg),
            mock.patch.object(cli.inbox, "put", put_and_run),
            contextlib.redirect_stdout(out),
        ):
            code = cli.main(["ask", *args])
        return code, out.getvalue()

    def test_the_command_says_who_decided(self):
        ask = ("Go on?", "--option", "Yes", "--option", "No", "--wait", "0")
        code, text = self.run_cli(*ask)
        self.assertEqual(code, 3, text)
        self.plan("decider", {"result": {"answer": "Yes"}})
        self.until(self.answered(1), 5)
        code, text = self.run_cli(*ask)
        self.assertEqual(code, 0, text)
        self.assertIn("Answer: Yes", text)
        self.assertIn("Decided by Foreman", text)
        code, text = self.run_cli(*ask, "--category", "spend", "--repo", "x")
        self.assertEqual(code, 1, text)
        code, text = self.run_cli("Pay?", *ask[1:], "--category", "spend")
        self.assertEqual(code, 2, text)

    def test_facts_name_the_repository(self):
        self.e.sync()
        did = self.ask(repo="demo")
        self.assertEqual(json.loads(self.decision(did)["facts_json"])["repo"], REPO)
