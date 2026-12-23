#!/usr/bin/env python3
"""The real API worker with a fake Keychain and a fake transport. Follows $FAKE_PLAN/openai.json, one step per request."""

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from foreman import api_review  # noqa: E402

# Built from pieces so that no scanner reads this file as holding a secret.
KEY = "sk-" + "proj-" + "fakekey0" * 5
USAGE = {
    "input_tokens": 1000,
    "input_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 100},
    "output_tokens": 500,
    "output_tokens_details": {"reasoning_tokens": 300},
}
# 700 uncached at 8, 200 cached at 0.40, 100 written at 10, 500 out at 40, per million.
COST = (700 * 8 + 200 * 0.4 + 100 * 10 + 500 * 40) / 1e6
PASS = {"verdict": "pass", "summary": "Looks right.", "findings": []}


def reply(result=PASS, text=None, status="completed", **extra):
    part = {"type": "output_text", "text": json.dumps(result) if text is None else text}
    return {
        "status": status,
        "output": [{"type": "reasoning"}, {"type": "message", "content": [part]}],
        "usage": USAGE,
        **extra,
    }


def plan_dir():
    return Path(os.environ["FAKE_PLAN"])


def steps():
    path = plan_dir() / "openai.json"
    return json.loads(path.read_text()) if path.exists() else []


def key():
    plan = steps()
    if plan and plan[0].get("nokey"):
        (plan_dir() / "openai.json").write_text(json.dumps(plan[1:]))
        raise api_review.NoKey()
    return KEY


def post(url, headers, body, timeout):
    plan = steps()
    step = plan.pop(0) if plan else {}
    (plan_dir() / "openai.json").write_text(json.dumps(plan))
    body = json.loads(body)
    with open(plan_dir() / "openai_calls.jsonl", "a") as f:
        row = {
            "url": url,
            "bearer_ok": headers.get("Authorization") == "Bearer " + KEY,
            "body": body,
            "env": dict(os.environ),
        }
        f.write(json.dumps(row) + "\n")
    if step.get("hang"):
        time.sleep(step["hang"])
    if step.get("raise") == "timeout":
        raise TimeoutError("timed out")
    default = (
        reply({"ok": True}) if body["text"]["format"]["name"] == "canary" else reply()
    )
    answer = step.get("body", default)
    return step.get("status", 200), step.get("headers", {}), json.dumps(answer).encode()


if __name__ == "__main__":
    sys.exit(api_review.main(sys.argv[1:], key, post, sleep=lambda s: None))
