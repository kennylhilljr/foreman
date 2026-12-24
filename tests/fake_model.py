#!/usr/bin/env python3
"""Stands in for claude and codex. Follows the steps in $FAKE_PLAN/<role>.json, one per run."""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PLAN = Path(os.environ["FAKE_PLAN"])
SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"
ROLE = {
    "build": "builder",
    "review": "reviewer",
    "plan": "planner",
    "decision": "decider",
    "test": "tester",
}
USAGE = {"input_tokens": 1000, "output_tokens": 100}


def main():
    argv = sys.argv[1:]
    provider = os.environ["FAKE_NAME"]
    if provider == "claude":
        spec = json.loads(argv[argv.index("--json-schema") + 1])
        name = next(
            f.stem for f in SCHEMAS.glob("*.json") if json.loads(f.read_text()) == spec
        )
    else:
        name = Path(argv[argv.index("--output-schema") + 1]).stem
    role = ROLE.get(name, name)
    prompt = sys.stdin.read()
    with open(PLAN / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = PLAN / f"{role}.json"
        steps = json.loads(path.read_text()) if path.exists() else []
        step = steps.pop(0) if steps else {}
        path.write_text(json.dumps(steps))
        with open(PLAN / "calls.jsonl", "a") as f:
            f.write(
                json.dumps(
                    {
                        "provider": provider,
                        "role": role,
                        "argv": argv,
                        "prompt": prompt,
                        "env": sorted(os.environ),
                        "caches": {
                            k: v
                            for k, v in os.environ.items()
                            if k.startswith("npm_config_")
                        },
                        "cwd": os.getcwd(),
                        "pid": os.getpid(),
                    }
                )
                + "\n"
            )
    if step.get("mute"):
        time.sleep(step["mute"])
    say = lambda **e: print(json.dumps(e), flush=True)
    if step.get("nothing"):
        print(step.get("stderr", ""), file=sys.stderr)
        sys.exit(step.get("exit", 1))
    say(type="system", subtype="init", session_id="s") if provider == "claude" else say(
        type="thread.started", thread_id="t"
    )
    if step.get("child"):
        # A child in a session of its own, which a kill of the worker's group does not reach.
        p = subprocess.Popen(["sleep", "60"], start_new_session=True)
        Path(os.environ["FAKE_PLAN"], "child").write_text(str(p.pid))
    if step.get("hang"):
        time.sleep(step["hang"])
    if step.get("limit"):
        if provider == "claude":
            say(
                type="rate_limit_event",
                rate_limit_info={"status": "rejected", "resetsAt": step["limit"]},
            )
            say(
                type="result",
                subtype="error",
                is_error=True,
                result="You've hit your limit",
            )
        else:
            say(type="turn.failed", error={"message": "You've hit your usage limit."})
        sys.exit(1)
    for name, text in step.get("files", {}).items():
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(text)
    for cmd in step.get("shell", []):
        subprocess.run(cmd, shell=True, check=False, capture_output=True)
    usage = step.get("usage", USAGE)
    if step.get("error"):
        if provider == "claude":
            say(type="result", subtype="error", is_error=True, result=step["error"])
        else:
            say(type="turn.failed", error={"message": step["error"]})
        print(step["error"], file=sys.stderr)
        sys.exit(1)
    result = {**DEFAULT[role], **step.get("result", {})}
    if provider == "claude":
        say(
            type="assistant",
            message={
                "id": "m1",
                "model": "x",
                "usage": usage,
                "content": [{"type": "text", "text": "working"}],
            },
        )
        if step.get("linger"):
            time.sleep(step["linger"])
        say(
            type="result",
            subtype="success",
            is_error=False,
            structured_output=result,
            usage=usage,
        )
    else:
        say(
            type="item.completed",
            item={"type": "agent_message", "text": json.dumps(result)},
        )
        say(type="turn.completed", usage=usage)


DEFAULT = {
    "canary": {"ok": True},
    "builder": {
        "status": "done",
        "summary": "Did the work.",
        "choices": [],
        "claimed_categories": [],
        "question": None,
        "options": [],
        "recommended": None,
        "category": None,
        "extra_files": [],
    },
    "reviewer": {"verdict": "pass", "summary": "Looks right.", "findings": []},
    "triage": {
        "action": "build",
        "reason": "clear",
        "files": ["src/**", "docs/**"],
        "risk": "normal",
        "acceptance": ["test -d src"],
        "plan": "Do it.",
        "question": None,
        "options": [],
        "recommended": None,
        "category": None,
        "split": [],
    },
    "decider": {
        "answer": "",
        "reason": "Follows the repository's pattern.",
        "confidence": "high",
    },
    "doctor": {"action": "park", "diagnosis": "Cannot be fixed here.", "advice": ""},
    "planner": {
        "summary": "A plan.",
        "contradictions": [],
        "assumptions": [],
        "design": "",
        "acceptance": ["It works"],
        "issues": [],
    },
    "tester": {"verdict": "pass", "summary": "Everything works.", "issues": []},
}
if __name__ == "__main__":
    main()
