"""The OpenAI API as a review-only provider. The Keychain and the transport are always fake."""

import contextlib
import datetime
import email.utils
import io
import json
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from foreman import api_review, budgets, cli, config, rollout, web, workers
from foreman.engine import Engine
from foreman.git import GitError, Repo
from foreman.store import Store

from . import fake_openai
from .fake_openai import COST, KEY, reply
from .harness import HERE, REPO, Case

BUILD = {"files": {"src/a.txt": "two\n"}}
SPEC = {
    "model": "gpt-6.3-astra",
    "effort": "medium",
    "max_output_tokens": 32000,
    "timeout": 900,
    "schema": str(workers.schema("reviewer")),
}
CREDIT = (
    "credit_balance_exhausted",
    "insufficient_quota",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "api_key_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
)
ON = {"providers": {"openai": {"enabled": True}}}


def local(*args):
    return datetime.datetime(*args).timestamp()


def error(status, code="", headers=None):
    # The message echoes the key, as an API might. It must never be written down.
    body = {"error": {"code": code, "message": f"bad key {KEY}"}}
    return {"status": status, "headers": headers or {}, "body": body}


class Worker(unittest.TestCase):
    def call(self, *steps, key=lambda: KEY, text="the text"):
        self.sent, self.waits, out = [], [], []
        queue = list(steps)

        def post(url, headers, body, timeout):
            self.sent.append((url, headers, json.loads(body), timeout))
            step = queue.pop(0) if queue else {}
            if isinstance(step, BaseException):
                raise step
            return (
                step.get("status", 200),
                step.get("headers", {}),
                json.dumps(step.get("body", reply())).encode(),
            )

        code = api_review.run(
            SPEC, text, key, post, self.waits.append, lambda: 1000.0, out.append
        )
        self.assertNotIn(KEY, json.dumps(out))
        got = {e["type"]: e for e in out}
        self.assertEqual(out[0]["type"], "api.start")
        return code, got

    def test_the_request(self):
        code, got = self.call({})
        self.assertEqual(code, 0)
        self.assertEqual(got["api.result"]["result"]["verdict"], "pass")
        url, headers, body, _ = self.sent[0]
        self.assertEqual(url, "https://api.openai.com/v1/responses")
        self.assertEqual(headers["Authorization"], "Bearer " + KEY)
        self.assertEqual(
            body,
            {
                "model": "gpt-6.3-astra",
                "input": "the text",
                "reasoning": {"effort": "medium"},
                "max_output_tokens": 32000,
                "store": False,
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "review",
                        "strict": True,
                        "schema": json.loads(workers.schema("reviewer").read_text()),
                    }
                },
            },
        )
        self.assertEqual(got["api.usage"]["usage"]["output_tokens"], 500)

    def test_errors_that_are_not_retried(self):
        cases = [(401, "", "auth"), (403, "", "auth"), (404, "", "auth")]
        cases += [(429, c, "credit") for c in CREDIT]
        cases += [(400, "context_length_exceeded", "rejected"), (302, "", "rejected")]
        for status, code, kind in cases:
            with self.subTest(status=status, code=code):
                exit_code, got = self.call(error(status, code))
                self.assertNotEqual(exit_code, 0)
                self.assertEqual(got["api.failed"]["kind"], kind)
                self.assertEqual(len(self.sent), 1)
                self.assertIn("api.unbilled", got, "an error status is not billed")

    def test_rate_limits_and_overload_are_retried_a_few_times(self):
        date = email.utils.formatdate(1007, usegmt=True)
        overloaded = "server_is_overloaded"
        ms = {"Retry-After-Ms": "1500", "Retry-After": "9"}
        for step, wait in [
            (error(429, "rate_limit_exceeded", {"Retry-After": "5"}), 5),
            (error(429, "slow_down", {"retry-after": date}), 7),
            (error(503, overloaded, ms), 1.5),
            (error(429), 2),
        ]:
            with self.subTest(step=step["headers"]):
                code, got = self.call(step, {})
                self.assertEqual((code, self.waits), (0, [wait]))
        code, got = self.call(*[error(503, overloaded)] * 9)
        self.assertEqual((len(self.sent), got["api.failed"]["kind"]), (3, "provider"))
        self.assertIn("api.unbilled", got)

    def test_when_not_to_retry(self):
        for step in (
            error(429, "rate_limit_exceeded", {"x-should-retry": "false"}),
            error(429, "rate_limit_exceeded", {"Retry-After": "3600"}),
            error(429, "something_new"),
        ):
            code, got = self.call(step)
            self.assertEqual((len(self.sent), self.waits), (1, []))
            self.assertEqual(got["api.failed"]["kind"], "provider")

    def test_an_unknown_outcome_is_never_sent_twice(self):
        steps = [TimeoutError(KEY), ConnectionResetError()]
        steps += [error(status) for status in (408, 500, 502, 503, 504)]
        steps.append(error(503, "slow_down"))
        for step in steps:
            with self.subTest(step=step):
                code, got = self.call(step)
                self.assertNotEqual(code, 0)
                self.assertEqual(len(self.sent), 1)
                # Neither a cost nor "unbilled", so the reservation stands.
                self.assertNotIn("api.usage", got)
                self.assertNotIn("api.unbilled", got)

    def test_a_connection_never_made_costs_nothing(self):
        for step in (ConnectionRefusedError(), ssl.SSLCertVerificationError()):
            code, got = self.call(step)
            self.assertIn("api.unbilled", got)

    def test_only_whole_usage_is_reported(self):
        good = fake_openai.USAGE
        details = good["input_tokens_details"]
        bad = [
            None,
            {},
            "lots",
            {"input_tokens": 5, "output_tokens": 5},
            {**good, "input_tokens": "1000"},
            {**good, "output_tokens": -1},
            {**good, "output_tokens": True},
            {**good, "output_tokens": None},
            {**good, "input_tokens_details": {"cached_tokens": 0}},
            {**good, "input_tokens_details": {**details, "cached_tokens": 1.5}},
            {**good, "input_tokens": 250},
            {**good, "input_tokens": 10**19},
            {**good, "output_tokens": 10_000_001},
        ]
        for usage in bad:
            with self.subTest(usage=usage):
                code, got = self.call({"body": {**reply(), "usage": usage}})
                self.assertEqual(code, 0, "the review itself is good")
                self.assertNotIn("api.usage", got)
                self.assertNotIn("api.unbilled", got)
        code, got = self.call({"body": {**reply(), "usage": {**good, "more": KEY}}})
        self.assertEqual(
            got["api.usage"]["usage"],
            {
                "input_tokens": 1000,
                "input_tokens_details": details,
                "output_tokens": 500,
            },
        )

    def test_the_key_is_never_part_of_the_request_body(self):
        code, got = self.call(text=f"a file that holds {KEY}")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.sent, [])
        self.assertIn("api.unbilled", got)
        self.assertEqual(got["api.failed"]["kind"], "rejected")

    def test_the_server_cannot_echo_the_key_into_the_events(self):
        for reason in (KEY, "words from the server", {"a": KEY}):
            body = reply(status="incomplete", incomplete_details={"reason": reason})
            code, got = self.call({"body": body})
            self.assertEqual(got["api.failed"]["kind"], "incomplete")
            self.assertNotIn("words", got["api.failed"]["why"])
        said = {"verdict": "pass", "summary": f"I saw {KEY}", "findings": []}
        code, got = self.call({"body": reply(said)})
        self.assertNotEqual(code, 0)
        self.assertNotIn("api.result", got)
        self.assertEqual(got["api.failed"]["kind"], "bad_output")

    def test_answers_that_are_no_verdict(self):
        refusal = reply()
        refusal["output"][1]["content"] = [{"type": "refusal", "refusal": "no"}]
        cut = reply(
            status="incomplete", incomplete_details={"reason": "max_output_tokens"}
        )
        finding = {"verdict": "pass", "summary": "", "findings": [{"priority": "P9"}]}
        for body, kind in [
            (refusal, "refusal"),
            (cut, "incomplete"),
            (reply(text="not json"), "bad_output"),
            (reply({"verdict": "pass"}), "bad_output"),
            (reply(finding), "bad_output"),
            ({"status": "completed", "output": []}, "bad_output"),
        ]:
            with self.subTest(kind=kind):
                code, got = self.call({"body": body})
                self.assertNotEqual(code, 0)
                self.assertNotIn("api.result", got)
                self.assertEqual(got["api.failed"]["kind"], kind)

    def test_no_key(self):
        def key():
            raise api_review.NoKey()

        code, got = self.call(key=key)
        self.assertEqual(got["api.failed"]["kind"], "key")
        self.assertEqual(self.sent, [])

    def test_the_key_comes_from_the_keychain(self):
        done = mock.Mock(returncode=0, stdout=KEY + "\n")
        with mock.patch.object(api_review.subprocess, "run", return_value=done) as run:
            self.assertEqual(api_review.keychain_key(), KEY)
        self.assertEqual(
            run.call_args.args[0],
            ["/usr/bin/security", "find-generic-password", "-a", "foreman"]
            + ["-s", "foreman-openai-api-key", "-w"],
        )
        for bad in (
            mock.Mock(returncode=44, stdout=""),
            mock.Mock(returncode=0, stdout="two\nlines\n"),
        ):
            with mock.patch.object(api_review.subprocess, "run", return_value=bad):
                self.assertRaises(api_review.NoKey, api_review.keychain_key)

    def test_https_checks_certificates_and_follows_nothing(self):
        with mock.patch.object(api_review.http.client, "HTTPSConnection") as https:
            answer = https.return_value.getresponse.return_value
            answer.status, answer.read.return_value = 307, b""
            answer.getheaders.return_value = [("Location", "https://elsewhere.test")]
            status, *_ = api_review.https_post(
                api_review.URL, {"Authorization": "x"}, b"{}", 5
            )
        self.assertEqual(status, 307)
        self.assertEqual(https.call_count, 1)
        self.assertEqual(https.call_args.args, ("api.openai.com",))
        context = https.call_args.kwargs["context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)


class Money(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = local(2026, 12, 22, 12)
        self.cfg = config.merge(config.DEFAULTS, ON)
        self.s = Store(Path(tmp.name) / "f.db", lambda: self.now)
        budgets.seed(self.s, self.cfg)

    def attempt(self, job=None):
        aid, _ = self.s.start_attempt("canary", "openai", "m", "h", 60)
        return aid

    def test_off_by_default(self):
        self.assertFalse(config.DEFAULTS["providers"]["openai"]["enabled"])
        self.assertNotIn("openai", config.DEFAULTS["prefer"])
        budgets.seed(self.s, config.DEFAULTS)
        names = [p["name"] for p in self.s.all("SELECT name FROM provider")]
        self.assertEqual(sorted(names), ["claude", "codex"])
        self.assertEqual(
            budgets.pick(self.s, config.DEFAULTS, "reviewer"), ("claude", None)
        )

    def test_reviews_only(self):
        self.assertEqual(
            budgets.pick(self.s, self.cfg, "reviewer", avoid="claude"), ("openai", None)
        )
        for name in ("claude", "codex"):
            budgets.open_breaker(self.s, name, self.now + 999, "x")
        for role in ("builder", "triage", "planner", "decider", "doctor", "tester"):
            with self.subTest(role=role):
                provider, why = budgets.pick(self.s, self.cfg, role, prefer="openai")
                self.assertIsNone(provider)
                self.assertNotIn("openai", why)
                self.assertIsNotNone(budgets.available(self.s, "openai", role))
        self.assertEqual(budgets.next_reset(self.s), self.now + 999)

    def test_prefer_cannot_add_it(self):
        self.cfg["prefer"] = ["openai", "claude"]
        self.assertEqual(budgets.pick(self.s, self.cfg, "builder")[0], "claude")

    def test_unavailable_falls_back_without_a_word(self):
        budgets.open_breaker(self.s, "openai", self.now + 999, "x")
        self.assertEqual(budgets.pick(self.s, self.cfg, "reviewer")[0], "claude")
        budgets.open_breaker(self.s, "claude", self.now + 99999, "x")
        budgets.open_breaker(self.s, "codex", self.now + 99999, "x")
        _, why = budgets.pick(self.s, self.cfg, "reviewer")
        self.assertEqual(sorted(why), ["claude", "codex"])

    def test_the_period_runs_from_the_13th(self):
        for now, start, end in [
            ((2026, 12, 22), (2026, 12, 13), (2027, 1, 13)),
            ((2027, 1, 12, 23), (2026, 12, 13), (2027, 1, 13)),
            ((2027, 1, 13), (2027, 1, 13), (2027, 2, 13)),
        ]:
            self.assertEqual(
                budgets.period(13, local(*now)), (local(*start), local(*end))
            )

    def test_a_late_period_day_stops_at_the_end_of_a_short_month(self):
        for day, now, start, end in [
            (31, (2027, 1, 31), (2027, 1, 31), (2027, 2, 28)),
            (31, (2027, 2, 27), (2027, 1, 31), (2027, 2, 28)),
            (31, (2027, 2, 28), (2027, 2, 28), (2027, 3, 31)),
            (31, (2027, 4, 30), (2027, 4, 30), (2027, 5, 31)),
            (30, (2026, 12, 31), (2026, 12, 30), (2027, 1, 30)),
            (29, (2028, 2, 29), (2028, 2, 29), (2028, 3, 29)),
        ]:
            with self.subTest(day=day, now=now):
                self.assertEqual(
                    budgets.period(day, local(*now)), (local(*start), local(*end))
                )

    def test_the_worst_case_is_a_bound(self):
        # No token is less than a byte, so a token for every byte covers any text, plus the schema.
        schema = len(workers.schema("reviewer").read_bytes())
        self.assertGreater(budgets.OVERHEAD, 2 * schema)
        for size in (1_000, 250_000, 600_000):
            usage = {
                "input_tokens": size + 2 * schema,
                "input_tokens_details": {
                    "cached_tokens": 0,
                    "cache_write_tokens": size + 2 * schema,
                },
                "output_tokens": 32_000,
            }
            api = self.cfg["providers"]["openai"]
            self.assertGreaterEqual(
                budgets.worst(self.cfg, "x" * size), budgets.cost(api, usage)
            )

    def test_long_context_prices(self):
        self.assertAlmostEqual(
            budgets.worst(self.cfg, "x" * 250_000),
            (254_000 * 10 + 32_000 * 40) / 1e6,
        )
        self.assertAlmostEqual(
            budgets.worst(self.cfg, "x" * 300_000),
            (304_000 * 20 + 32_000 * 60) / 1e6,
        )
        usage = {
            "input_tokens": 300_000,
            "input_tokens_details": {
                "cached_tokens": 0,
                "cache_write_tokens": 299_000,
            },
            "output_tokens": 1_000,
        }
        self.assertAlmostEqual(
            budgets.cost(self.cfg["providers"]["openai"], usage),
            (1_000 * 16 + 299_000 * 20 + 1_000 * 60) / 1e6,
        )

    def test_cost(self):
        api = self.cfg["providers"]["openai"]
        self.assertAlmostEqual(budgets.cost(api, fake_openai.USAGE), COST)

    def test_calls_in_progress_and_unknown_usage_count_at_their_worst(self):
        text = "x" * 100_000
        worst = (104_000 * 10 + 32_000 * 40) / 1e6
        self.cfg["providers"]["openai"]["cap_usd"] = worst * 1.5
        self.assertTrue(budgets.room(self.s, self.cfg, text))
        first = self.attempt()
        budgets.reserve(self.s, self.cfg, first, text)
        self.assertAlmostEqual(budgets.spent(self.s, self.cfg), worst)
        self.assertFalse(budgets.room(self.s, self.cfg, text), "one is in progress")
        budgets.settle(self.s, self.cfg, first, fake_openai.USAGE)
        self.assertAlmostEqual(budgets.spent(self.s, self.cfg), COST)
        self.assertTrue(budgets.room(self.s, self.cfg, text))
        self.s.finish_attempt(first, 1, "succeeded")
        self.now = local(2027, 1, 13, 1)
        self.assertEqual(budgets.spent(self.s, self.cfg), 0)

    def test_a_call_in_progress_at_the_reset_counts_in_the_new_period(self):
        self.now = local(2027, 1, 12, 23, 59)
        aid = self.attempt()
        budgets.reserve(self.s, self.cfg, aid, "text")
        self.now = local(2027, 1, 13, 0, 5)
        self.assertAlmostEqual(
            budgets.spent(self.s, self.cfg), budgets.worst(self.cfg, "text")
        )
        budgets.settle(self.s, self.cfg, aid, fake_openai.USAGE)
        self.s.finish_attempt(aid, 1, "succeeded")
        self.assertAlmostEqual(budgets.spent(self.s, self.cfg), COST)

    def test_at_the_cap_the_others_review(self):
        self.cfg["providers"]["openai"]["cap_usd"] = 1
        self.assertEqual(budgets.pick(self.s, self.cfg, "reviewer")[0], "claude")


class Upgrade(unittest.TestCase):
    def test_an_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "f.db"
            old = Store(path)
            budgets.seed(old, config.DEFAULTS)
            old.db.execute("DROP TABLE api_spend")
            budgets.open_breaker(old, "codex", old.now() + 999, "x")
            old.db.close()
            new = Store(path)
            cfg = config.merge(config.DEFAULTS, ON)
            budgets.seed(new, cfg)
            rows = {p["name"]: p for p in new.all("SELECT * FROM provider")}
            self.assertEqual(rows["codex"]["breaker"], "open")
            self.assertEqual(rows["openai"]["auth_mode"], "api")
            self.assertEqual(budgets.spent(new, cfg), 0)


class Reviews(Case):
    config = ON

    def setUp(self):
        cmd = lambda spec: [sys.executable, str(HERE / "fake_openai.py"), str(spec)]
        patch = mock.patch.object(workers, "api_cmd", cmd)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def api_calls(self):
        f = self.plan_dir / "openai_calls.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def build(self, files=None, main=None):
        if main:
            self.gh.commit(REPO, main)
        n = self.gh.issue(REPO, "Change it")
        self.enable()
        self.plan("builder", {"files": files or BUILD["files"]})
        return n

    def done(self, n):
        self.until(self.state_is(n, "done"))

    def providers(self, role="reviewer"):
        return [
            a["provider"]
            for a in self.s.all(
                "SELECT provider FROM attempt WHERE role=? ORDER BY id", role
            )
        ]

    def breaker(self):
        return self.s.one("SELECT * FROM provider WHERE name='openai'")

    def notices(self):
        return [
            r
            for r in self.s.all("SELECT * FROM outbox WHERE target='notify'")
            if "OpenAI" in r["payload_json"]
        ]

    def everything_written(self):
        self.s.db.execute("PRAGMA wal_checkpoint")
        return b"".join(p.read_bytes() for p in self.home.rglob("*") if p.is_file())

    def test_a_review_from_start_to_merge(self):
        n = self.build(
            {"src/a.txt": "two\n", "src/new.py": "print('whole file')\n"},
            main={"AGENTS.md": "house rules\n", "CLAUDE.md": "more rules\n"},
        )
        self.done(n)
        self.assertEqual(self.providers(), ["openai"])
        for role in ("triage", "builder"):
            self.assertNotIn("openai", self.providers(role))
        [call] = self.api_calls()
        self.assertTrue(call["bearer_ok"])
        self.assertNotIn(KEY, json.dumps(call["env"]))
        text = call["body"]["input"]
        for part in ("house rules", "more rules", "print('whole file')", "+two"):
            self.assertIn(part, text)
        self.assertNotIn("You can read the repository", text)
        self.assertIn("You cannot open the repository", text)
        [comment] = [c for c in self.gh.posted if c["body"].startswith("Review of")]
        self.assertIn("by gpt-6.3-astra: no blocking findings.", comment["body"])
        self.assertNotIn("stand-in", comment["body"])
        self.assertAlmostEqual(budgets.spent(self.s, self.cfg), COST)
        self.assertNotIn(KEY.encode(), self.everything_written())

    def test_claude_and_codex_are_still_told_they_can_read(self):
        self.cfg["providers"]["openai"]["cap_usd"] = 0
        self.done(self.build())
        self.assertIn(
            "You can read the repository in the current folder",
            self.calls("reviewer")[0]["prompt"],
        )
        self.assertEqual((self.api_calls(), self.providers()), ([], ["codex"]))

    def falls_back(self, *steps):
        self.plan("openai", *steps)
        self.done(self.build())
        self.assertEqual(self.providers(), ["openai", "codex"])
        self.assertEqual(self.events("late") + self.errors(), [])
        self.assertIsNone(self.job()["ctx"].get("tries"))
        self.assertEqual(self.providers("doctor"), [])
        self.assertNotIn(KEY.encode(), self.everything_written())

    def test_out_of_credit_stops_until_the_next_period(self):
        self.falls_back(error(429, "insufficient_quota"))
        self.assertEqual(self.breaker()["breaker"], "open")
        self.assertEqual(
            self.breaker()["open_until"], budgets.period(13, self.clock())[1]
        )
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(budgets.spent(self.s, self.cfg), 0)

    def test_refused_sign_in(self):
        self.falls_back(error(401))
        self.assertEqual(self.breaker()["breaker"], "open")
        self.assertEqual(len(self.notices()), 1)

    def test_a_missing_key_is_told_once(self):
        self.falls_back({"nokey": True})
        self.assertEqual(self.api_calls(), [])
        self.assertEqual(self.breaker()["breaker"], "open")
        self.plan("openai", {"nokey": True})
        self.clock.t += 21600
        self.until(lambda: len(self.providers("canary")) == 1 and not self.live())
        self.step()
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("README.md", self.notices()[0]["payload_json"])

    def test_a_canary_brings_it_back(self):
        self.falls_back(error(403))
        self.clock.t += 21600
        self.until(lambda: self.breaker()["breaker"] == "closed")
        self.assertEqual(self.providers("canary"), ["openai"])

    def test_an_overloaded_server(self):
        self.falls_back(*[error(503, "server_is_overloaded")] * 3)
        self.assertEqual(len(self.api_calls()), 3)
        self.assertEqual(budgets.spent(self.s, self.cfg), 0)

    def test_a_server_error_counts_at_its_worst(self):
        self.falls_back(error(502))
        self.assertEqual(len(self.api_calls()), 1)
        self.assertGreater(budgets.spent(self.s, self.cfg), 1)

    def test_bad_usage_keeps_the_reservation(self):
        usage = {"input_tokens": "1000", "output_tokens": 500}
        self.plan("openai", {"body": {**reply(), "usage": usage}})
        self.done(self.build())
        self.assertEqual((self.providers(), self.errors()), (["openai"], []))
        self.assertGreater(budgets.spent(self.s, self.cfg), 1)

    def while_gathering(self, git):
        """Put git(real, repo, *args) in place of Repo.m while an API review is assembled, and only then."""
        real, gather = Repo.m, Engine.api_review

        def wrapped(engine, *args):
            fake = lambda repo, *a, **kw: git(real, repo, *a, **kw)
            with mock.patch.object(Repo, "m", fake):
                return gather(engine, *args)

        patch = mock.patch.object(Engine, "api_review", wrapped)
        patch.start()
        self.addCleanup(patch.stop)

    def reads(self, *paths):
        """Which of these files were loaded."""
        seen = set()

        def spy(real, repo, *args, **kw):
            if args[0] == "show":
                seen.update(p for p in paths if args[1].endswith(":" + p))
            return real(repo, *args, **kw)

        self.while_gathering(spy)
        return seen

    def test_files_that_cannot_be_read_go_to_the_others(self):
        def broken(real, repo, *args, **kw):
            if args[0] == "show" and args[1].endswith(":AGENTS.md"):
                raise GitError(f"git show: no answer {KEY}")
            return real(repo, *args, **kw)

        self.while_gathering(broken)
        self.done(self.build(main={"AGENTS.md": "house rules\n"}))
        self.assertEqual((self.api_calls(), self.providers()), ([], ["codex"]))
        self.assertEqual(self.errors(), [])
        [event] = self.events("api_skipped")
        self.assertEqual(event["why"], "could not gather the change: GitError")

    def test_a_timeout_counts_at_its_worst(self):
        self.falls_back({"raise": "timeout"})
        self.assertGreater(budgets.spent(self.s, self.cfg), 1)

    def test_refusal(self):
        body = reply()
        body["output"][1]["content"] = [{"type": "refusal", "refusal": "no"}]
        self.falls_back({"body": body})
        self.assertAlmostEqual(budgets.spent(self.s, self.cfg), COST)

    def test_incomplete(self):
        self.falls_back({"body": reply(status="incomplete")})

    def test_changes_with_nothing_named(self):
        empty = {"verdict": "changes", "summary": "no", "findings": []}
        self.falls_back({"body": reply(empty)})

    def test_a_failed_read_is_not_taken_for_a_missing_file(self):
        def broken(real, repo, *args, **kw):
            if args[0] == "show" and args[1].endswith(":src/a.txt"):
                args = ("show", args[1] + ".unreadable")  # git really fails
            return real(repo, *args, **kw)

        self.while_gathering(broken)
        self.done(self.build())
        self.assertEqual((self.api_calls(), self.providers()), ([], ["codex"]))
        [event] = self.events("api_skipped")
        self.assertEqual(event["why"], "could not gather the change: GitError")

    def test_pass_with_a_serious_finding_is_changes(self):
        finding = dict.fromkeys(("file", "problem", "example", "fix"), "x")
        finding.update(priority="P2", line=1)
        said = {"verdict": "pass", "summary": "ok", "findings": [finding]}
        self.plan("openai", {"body": reply(said)})
        n = self.gh.issue(REPO, "Change it")
        self.enable()
        self.plan("builder", BUILD, {"files": {"src/a.txt": "three\n"}})
        self.done(n)
        self.assertEqual(len(self.providers("builder")), 2)
        self.assertEqual(self.providers(), ["openai", "openai"])
        self.assertIn("follow-up review", self.api_calls()[1]["body"]["input"])

    def test_a_killed_call_counts_at_its_worst(self):
        self.plan("openai", {"hang": 60})
        n = self.build()
        self.until(self.state_is(n, "reviewing"))
        self.e.tick()
        self.assertEqual([a["provider"] for a in self.live()], ["openai"])
        # In steps: one long jump looks like the Mac slept, and gives workers their time back.
        while self.breaker() and self.live():
            self.clock.t += 250
            self.e.tick()
            if [a["provider"] for a in self.live()] != ["openai"]:
                break
        self.done(n)
        self.assertEqual(self.providers(), ["openai", "codex"])
        self.assertGreater(budgets.spent(self.s, self.cfg), 1)

    def test_a_secret_is_never_sent(self):
        token = "ghp_" + "a1B2" * 9
        n = self.gh.issue(REPO, "Change it", body=f"Use {token} to test.")
        self.enable()
        self.plan("builder", BUILD)
        self.done(n)
        self.assertEqual((self.api_calls(), self.providers()), ([], ["codex"]))
        [event] = self.events("api_skipped")
        self.assertIn("a GitHub token", event["why"])
        self.assertNotIn(token, json.dumps(event))

    def test_a_secret_elsewhere_in_a_changed_file_is_never_sent(self):
        key = "-----BEGIN " + "PRIVATE " + "KEY-----"
        body = key + "\n" + "line\n" * 20
        self.done(self.build({"src/a.txt": body + "new\n"}, {"src/a.txt": body}))
        self.assertEqual(self.api_calls(), [])

    def test_large_files_are_left_out_largest_first(self):
        self.cfg["providers"]["openai"]["max_input_chars"] = 9000
        big = "".join(f"big line {i}\n" for i in range(2000))
        seen = self.reads("src/big.txt", "src/small.txt")
        self.done(
            self.build(
                {"src/big.txt": big + "changed\n", "src/small.txt": "small file\n"},
                main={"src/big.txt": big},
            )
        )
        self.assertEqual(seen, {"src/small.txt"}, "a file too big is never loaded")
        text = self.api_calls()[0]["body"]["input"]
        self.assertLessEqual(len(text.encode()), 9000)
        self.assertNotIn("big line 1000", text)
        self.assertIn("small file", text)
        self.assertRegex(text, r"left out(.|\n)*src/big.txt")

    def test_a_diff_that_does_not_fit_goes_to_the_others(self):
        self.cfg["providers"]["openai"]["max_input_chars"] = 3000
        seen = self.reads("src/a.txt")
        self.done(self.build({"src/a.txt": "new line\n" * 1000}))
        self.assertEqual(seen, set(), "no file is gathered for a diff that is too big")
        self.assertEqual((self.api_calls(), self.providers()), ([], ["codex"]))

    def test_the_spend_is_shown(self):
        self.done(self.build())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.show(self.cfg, mock.Mock(cmd="status", json=False))
        self.assertIn(f"${COST:.2f} of $130 this period", out.getvalue())
        rows = {p["name"]: p for p in web.state(self.cfg)["providers"]}
        self.assertEqual(rows["openai"]["cap_usd"], 130)
        self.assertNotIn("cap_usd", rows["claude"])

    def test_the_review_token_gate_counts_it(self):
        self.done(self.build())
        checks = {c["name"]: c for c in rollout.quality(self.s, 0)}
        self.assertTrue(checks["median tokens per review"]["ok"])
        self.assertEqual(checks["median tokens per review"]["have"], 1500)


if __name__ == "__main__":
    unittest.main()
