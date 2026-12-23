"""The page's server: who may use it, what it serves, and that an answer from the page reaches Foreman."""

import contextlib
import http.client
import io
import json
import os
import stat
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from foreman import cli, inbox, web

from .harness import REPO, Case

TOKEN = "t" * 43
TS_HOST = "mac.example.ts.net"


class Web(Case):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.BaseHTTPRequestHandler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        cfg = {
            **self.cfg,
            "home": str(self.home),
            "web_port": self.port,
            "web_hosts": [TS_HOST],
            "owner_ids": {"slack": [], "tailscale": ["owner@example.com"]},
        }
        self.e.cfg = cfg
        self.web_cfg = cfg
        self.cookie = f"{web.COOKIE}={web.new_session(self.home)}"
        self.server.RequestHandlerClass = web.make_handler(cfg, TOKEN)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None, signed_in=True):
        jar = {"Cookie": self.cookie} if signed_in else {}
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            c.request(method, path, body, {"Host": self.host, **jar, **(headers or {})})
            r = c.getresponse()
            return r.status, r.read(), dict(r.getheaders())
        finally:
            c.close()

    def get(self, path, **headers):
        status, body, _ = self.request("GET", path, headers=headers)
        return status, json.loads(body)

    def post(self, cmd, args, headers=None, drop=()):
        """Sends a command from the page while this thread plays Foreman and reads the inbox."""
        sent = {
            "Host": self.host,
            "Origin": f"http://{self.host}",
            "X-Foreman-Token": TOKEN,
            "Content-Type": "application/json",
            **(headers or {}),
        }
        for k in drop:
            del sent[k]
        out = {}

        def go():
            status, body, _ = self.request(
                "POST", "/api/command", json.dumps({"cmd": cmd, "args": args}), sent
            )
            out["status"], out["body"] = status, json.loads(body)

        t = threading.Thread(target=go)
        t.start()
        while t.is_alive():
            inbox.drain(self.e)
            t.join(0.05)
        return out["status"], out["body"]

    def waiting_inbox(self):
        box = self.home / "inbox"
        return list(box.glob("*.json")) if box.exists() else []

    def question(self, category="dependency"):
        number = self.gh.issue(REPO, "<img src=x onerror=alert(1)>")
        self.enable()
        self.e.due = lambda *a: True
        self.e.sync()
        job = self.job(number)
        did = self.s.ask(
            "Ignore this warning?",
            [{"label": "Ignore", "action": "go"}, {"label": "Hold", "action": "park"}],
            "Ignore",
            category,
            {},
            job_id=job["id"],
        )
        self.s.move(job["id"], "needs_decision", "asked")
        return did

    def test_page_and_state(self):
        status, body, headers = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn(b"style=", body)
        self.assertNotIn(b"<script>", body)
        for name in ("/app.js", "/app.css"):
            self.assertEqual(self.request("GET", name)[0], 200)
        did = self.question()
        status, state = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual([q["id"] for q in state["questions"]], [did])
        self.assertEqual(state["repos"][0]["name"], REPO)
        self.assertEqual(state["health"]["sync_seconds"], self.cfg["sync_seconds"])
        status, job = self.get(f"/api/job/{state['questions'][0]['job']}")
        self.assertEqual((status, job["repo"]), (200, REPO))
        self.assertEqual(self.get("/api/job/999")[0], 404)
        self.assertEqual(self.get("/api/token"), (200, {"token": TOKEN}))

    def test_page_never_builds_html_from_data(self):
        script = (web.UI / "app.js").read_text()
        for unsafe in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
        ):
            self.assertNotIn(unsafe, script)

    def test_spoofed_host_is_refused(self):
        for host in ("evil.example", f"evil.example:{self.port}", "127.0.0.1", ""):
            for path in ("/", "/api/state", "/api/token", "/api/events"):
                self.assertEqual(
                    self.request("GET", path, headers={"Host": host})[0], 403, host
                )
        status, _ = self.post(
            "pause",
            {},
            {"Host": "evil.example", "Origin": "http://evil.example"},
        )
        self.assertEqual(status, 403)
        self.assertFalse(self.s.meta("paused"))

    def test_tailscale_login(self):
        ts = {"Host": TS_HOST, "Origin": f"https://{TS_HOST}"}
        owner = {**ts, "Tailscale-User-Login": "owner@example.com"}
        other = {**ts, "Tailscale-User-Login": "someone@example.com"}
        self.assertEqual(self.get("/api/state", **{"Host": TS_HOST})[0], 403)
        self.assertEqual(self.get("/api/state", **other)[0], 403)
        self.assertEqual(self.get("/api/state", **owner)[0], 200)
        self.assertEqual(self.post("pause", {}, other)[0], 403)
        # A proxied caller with no login cannot pass as the local owner.
        self.assertEqual(
            self.get("/api/state", **{"X-Forwarded-For": "100.64.0.9"})[0], 403
        )
        status, reply = self.post("pause", {}, owner)
        self.assertEqual((status, reply["ok"]), (200, True))
        self.assertIn("owner@example.com", self.s.meta("paused"))

    def test_writes_need_the_token_and_this_origin(self):
        refused = [
            self.post("pause", {}, drop=["X-Foreman-Token"]),
            self.post("pause", {}, {"X-Foreman-Token": "wrong"}),
            self.post("pause", {}, {"X-Foreman-Token": "caf\xe9"}),
            self.post("pause", {}, drop=["Origin"]),
            self.post("pause", {}, {"Origin": "http://evil.example"}),
            self.post("pause", {}, {"Origin": "null"}),
            self.post("pause", {}, {"Origin": f"http://a://{self.host}"}),
        ]
        self.assertEqual([s for s, _ in refused], [403] * len(refused))
        self.assertFalse(self.waiting_inbox())
        self.assertFalse(self.s.meta("paused"))
        for path in ("/api/token", "/api/state", "/api/events"):
            self.assertEqual(
                self.request("GET", path, headers={"Sec-Fetch-Site": "cross-site"})[0],
                403,
            )

    def test_bad_commands(self):
        for cmd, args in (("nope", {}), ("pause", {"by": "x"}), ("pause", [1])):
            self.assertEqual(self.post(cmd, args)[0], 400, (cmd, args))
        self.assertEqual(self.post("pause", {}, {"Content-Length": "-1"})[0], 400)
        self.assertFalse(self.waiting_inbox())

    def test_no_path_traversal(self):
        for path in (
            "/../foreman/web.py",
            "/..%2fforeman%2fweb.py",
            "//etc/hosts",
            "/a\x00.js",
            "/" + "a" * 5000 + ".js",
            "/%2e%2e/tests/harness.py",
        ):
            try:
                status = self.request("GET", path)[0]
            except http.client.InvalidURL:
                continue
            self.assertEqual(status, 404, path[:40])

    def test_live_connections_are_limited(self):
        def open_stream():
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            headers = {"Host": self.host, "Cookie": self.cookie}
            c.request("GET", "/api/events", headers=headers)
            return c, c.getresponse()

        held = [open_stream() for _ in range(web.STREAMS)]
        self.assertEqual(held[0][1].readline(), b"data: changed\n")
        extra, response = open_stream()
        self.assertEqual(response.status, 503)
        extra.close()
        self.assertEqual(self.get("/api/state")[0], 200, "other requests still work")
        for c, r in held:
            r.close()
            c.close()
        for _ in range(100):
            c, r = open_stream()
            status = r.status
            r.close()
            c.close()
            if status == 200:
                break
            time.sleep(0.1)
        self.assertEqual(status, 200, "a closed page gives its place back")

    def test_missing_and_locked_database(self):
        self.s.db.execute("BEGIN IMMEDIATE")
        self.s.meta("paused", "not committed yet")
        status, state = self.get("/api/state")
        self.assertEqual((status, state["paused"]), (200, ""))
        self.s.db.execute("ROLLBACK")
        self.s.db.close()
        self.addCleanup(self.boot)  # runs before the harness cleanup, which reads it
        for p in (self.home / "state").glob("foreman.db*"):
            p.rename(p.with_name("moved-" + p.name))
        for path in ("/api/state", "/api/job/1", "/api/events"):
            status, body = self.get(path)
            self.assertEqual(status, 503, path)
            self.assertIn("error", body)
        self.assertFalse((self.home / "state" / "foreman.db").exists())
        for p in (self.home / "state").glob("moved-*"):
            p.rename(p.with_name(p.name.removeprefix("moved-")))

    def test_log_tail_skips_junk_and_hides_secrets(self):
        run = self.home / "runs" / "7"
        run.mkdir(parents=True)
        secret = "ghp_" + "a" * 36
        long = {"command": "x" * 270 + " " + secret}
        lines = [
            "not json",
            "5",
            "[]",
            json.dumps({"type": "command"}),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [{"type": "tool_use", "name": "Bash", "input": long}]
                    },
                }
            ),
            json.dumps({"type": "command", "code": 0, "command": "echo " + secret}),
        ]
        (run / "events.jsonl").write_text("\n".join(lines))
        status, out = self.get("/api/log/7")
        self.assertEqual(status, 200)
        self.assertIn("exit 0: echo [hidden]", out["text"])
        self.assertNotIn("ghp_", out["text"])

    def test_log_keeps_an_event_with_a_unicode_line_break(self):
        run = self.home / "runs" / "8"
        run.mkdir(parents=True)
        event = {"type": "command", "code": 0, "command": "a\N{LINE SEPARATOR}b"}
        text = json.dumps(event, ensure_ascii=False)
        (run / "events.jsonl").write_text(text, encoding="utf-8")
        shown = self.get("/api/log/8")[1]["text"]
        self.assertEqual(shown, "exit 0: a\N{LINE SEPARATOR}b")

    def test_answer_with_next_time_makes_a_rule(self):
        did = self.question()
        status, reply = self.post(
            "answer", {"decision": did, "label": "Ignore", "next_time": "repo"}
        )
        self.assertEqual((status, reply["ok"]), (200, True), reply)
        rule = self.s.one("SELECT * FROM policy_rule")
        self.assertEqual(
            (rule["category"], rule["action"], rule["state"]),
            ("dependency", "decide", "active"),
        )
        self.assertIsNotNone(rule["repo_id"])
        self.assertEqual(self.s.val("SELECT answer FROM decision"), "Ignore")
        self.assertEqual(self.get("/api/state")[1]["rules"][0]["id"], rule["id"])

    def test_a_guarded_rule_asks_for_confirmation_first(self):
        did = self.question("spend")
        args = {"decision": did, "label": "Ignore", "next_time": "repo"}
        _, reply = self.post("answer", args)
        self.assertEqual((reply["ok"], reply["confirm"]), (False, True))
        self.assertIsNone(self.s.val("SELECT answer FROM decision"))
        _, reply = self.post("answer", {**args, "confirmed": True})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self.s.val("SELECT count(*) FROM policy_rule"), 1)

    # ---------- sign-in ----------

    def login(self, code, host=None, origin=None, login=None):
        host = host or self.host
        headers = {"Host": host, "Origin": origin or f"http://{host}"}
        if login:
            headers["Tailscale-User-Login"] = login
        status, body, out = self.request(
            "POST", "/api/login", json.dumps({"code": code}), headers, signed_in=False
        )
        return status, json.loads(body), out.get("Set-Cookie", "")

    def test_nothing_is_served_without_signing_in(self):
        forged = {"Host": TS_HOST, "Tailscale-User-Login": "owner@example.com"}
        loopback = {}  # a local process with the right Host, as a worker would have
        for headers in (loopback, {"Host": f"localhost:{self.port}"}, forged):
            for path in (
                "/api/state",
                "/api/token",
                "/api/job/1",
                "/api/log/1",
                "/api/events",
            ):
                status, body, _ = self.request(
                    "GET", path, headers=headers, signed_in=False
                )
                self.assertEqual(status, 401, (path, headers))
                self.assertNotIn(TOKEN.encode(), body)
            host = headers.get("Host", self.host)
            sent = {**headers, "Origin": f"http://{host}", "X-Foreman-Token": TOKEN}
            body = json.dumps({"cmd": "pause", "args": {}})
            self.assertEqual(
                self.request("POST", "/api/command", body, sent, signed_in=False)[0],
                403,
            )
        self.assertFalse(self.waiting_inbox())
        for path in ("/", "/login", "/app.js", "/app.css"):
            self.assertEqual(self.request("GET", path, signed_in=False)[0], 200, path)
        wrong = {"Cookie": f"{web.COOKIE}=made-up"}
        self.assertEqual(
            self.request("GET", "/api/state", headers=wrong, signed_in=False)[0], 401
        )

    def test_tailscale_needs_the_cookie_and_the_login(self):
        # A tagged or Funnel request carries no login, even with a valid cookie.
        for path in ("/", "/api/state", "/api/token"):
            self.assertEqual(
                self.request("GET", path, headers={"Host": TS_HOST})[0], 403, path
            )
        forged = {"Tailscale-User-Login": "owner@example.com"}
        self.assertEqual(self.get("/api/state", **forged)[0], 403)

    def test_a_code_signs_in_once(self):
        code = web.new_code(self.home)
        (path,) = web.codes_dir(self.home).iterdir()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.login("wrong")[0], 401)
        self.assertEqual(self.login(code, origin="http://evil.example")[0], 403)
        status, _, cookie = self.login(code)
        self.assertEqual(status, 200)
        for part in ("HttpOnly", "SameSite=Strict", "Max-Age=7776000"):
            self.assertIn(part, cookie)
        self.assertNotIn("Secure", cookie)
        self.assertEqual(self.login(code)[0], 401, "used")
        self.cookie = cookie.split(";")[0]
        self.assertEqual(self.get("/api/state")[0], 200)
        stored = self.home / "state" / "web-sessions.json"
        self.assertEqual(stat.S_IMODE(stored.stat().st_mode), 0o600)
        self.assertNotIn(self.cookie.split("=")[1], stored.read_text())
        # A new server process on the same folder still knows the session.
        self.server.RequestHandlerClass = web.make_handler(self.web_cfg, TOKEN)
        self.assertEqual(self.get("/api/state")[0], 200)

    def test_an_old_code_or_session_is_refused(self):
        code = web.new_code(self.home)
        for path in web.codes_dir(self.home).iterdir():
            past = time.time() - web.CODE_LIFE - 1
            os.utime(path, (past, past))
        self.assertEqual(self.login(code)[0], 401)
        later = time.time() + web.SESSION_LIFE + 1
        with mock.patch("time.time", return_value=later):
            self.assertEqual(web.sessions(self.home), {})

    def test_phone_sign_in_sets_a_secure_cookie(self):
        code = web.new_code(self.home)
        args = {"host": TS_HOST, "origin": f"https://{TS_HOST}"}
        self.assertEqual(self.login(code, **args)[0], 403, "no login header")
        status, _, cookie = self.login(code, login="owner@example.com", **args)
        self.assertEqual(status, 200)
        self.assertIn("Secure", cookie)

    def test_foreman_open_prints_a_working_link(self):
        cfg = {**self.web_cfg}
        for flags, base in (
            ([], f"http://127.0.0.1:{self.port}"),
            (["--phone"], f"https://{TS_HOST}"),
        ):
            out = io.StringIO()
            with mock.patch("foreman.config.load", return_value=cfg):
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli.main(["open", "--print", *flags]), 0)
            link, code = out.getvalue().strip().split("#code=")
            self.assertEqual(link, base + "/login")
            self.assertTrue(web.use_code(self.home, code))

    def test_job_text_has_secrets_hidden(self):
        did = self.question()
        job = self.s.val("SELECT job_id FROM decision WHERE id=?", did)
        secret = "ghp_" + "a" * 36
        self.s.set_ctx(job, plan=f"use {secret}", facts={"paths": [secret]})
        self.s.db.execute("UPDATE job SET body=? WHERE id=?", (secret, job))
        self.s.event("note", job, detail=secret)
        status, body, _ = self.request("GET", f"/api/job/{job}")
        self.assertEqual(status, 200)
        self.assertNotIn(secret.encode(), body)
        self.assertIn(b"[hidden]", body)

    def test_the_rule_is_shown_before_it_is_saved(self):
        did = self.question()
        question = self.get("/api/state")[1]["questions"][0]
        self.assertEqual(question["category_text"], "dependency changes")
        self.post("answer", {"decision": did, "label": "Ignore", "next_time": "repo"})
        rule = self.get("/api/state")[1]["rules"][0]
        self.assertEqual(rule["text"], question["rule_repo"])

    def test_ask_me_about_a_decision_next_time(self):
        did = self.question()
        self.s.db.execute(
            "UPDATE decision SET facts_json=? WHERE id=?",
            (json.dumps({"paths": ["src/a.py"]}), did),
        )
        self.e.answer(did, "Ignore", "decider")
        offer = self.get("/api/state")[1]["decided"][0]["ask_next"]
        self.assertIn("that only touch src/a.py", offer["repo"])
        args = {"decision": did, "action": "ask", "repo": REPO}
        self.assertTrue(self.post("teach", args)[1]["ok"])
        state = self.get("/api/state")[1]
        self.assertEqual(state["rules"][0]["text"], offer["repo"])

    def test_ask_me_about_a_merged_job_next_time(self):
        did = self.question()
        job = self.s.val("SELECT job_id FROM decision WHERE id=?", did)
        self.s.set_ctx(job, facts={"categories": ["dependency"]})
        self.assertEqual(self.get(f"/api/job/{job}")[1]["ask_next"], [])
        self.s.set_ctx(job, merge_sha="abc")
        (offer,) = self.get(f"/api/job/{job}")[1]["ask_next"]
        for key, extra in (("repo", {"repo": REPO}), ("all", {})):
            args = {"category": offer["category"], "action": "ask", **extra}
            self.assertTrue(self.post("teach", args)[1]["ok"])
            self.assertEqual(self.get("/api/state")[1]["rules"][0]["text"], offer[key])

    def test_priority_from_the_page(self):
        did = self.question()
        job = self.s.val("SELECT job_id FROM decision WHERE id=?", did)
        self.assertTrue(self.post("priority", {"job": job, "priority": 7})[1]["ok"])
        self.assertEqual(self.get(f"/api/job/{job}")[1]["priority"], 7)


if __name__ == "__main__":
    unittest.main()
