"""A Mac question window. Writes the answer to Foreman's inbox. Runs as its own process."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

NEXT = "  >  and decide these yourself next time"


def script(source, *args):
    """What the window returned, or None when it could not be shown."""
    r = subprocess.run(
        ["/usr/bin/osascript", "-e", f"on run argv\n{source}\nend run", *args],
        capture_output=True,
        text=True,
        timeout=43200,
    )
    return None if r.returncode else r.stdout.rstrip("\n")


def send(home, cmd, args):
    box = Path(home) / "inbox"
    box.mkdir(parents=True, exist_ok=True)
    cid = f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"
    (box / f".{cid}").write_text(
        json.dumps({"id": cid, "cmd": cmd, "by": "owner", "via": "popup", "args": args})
    )
    os.replace(box / f".{cid}", box / f"{cid}.json")
    return Path(home) / "replies" / f"{cid}.json"


def main():
    q = json.loads(sys.argv[1])
    choices = list(q["options"])
    prompt = "Question: " + q["question"][:900]
    if q["repo"]:
        choices += [o + NEXT for o in q["options"]]
        prompt += f"\n\nNext time: {q['rule'][:400]}"
    pick = script(
        "set q to item 1 of argv\nset d to item 2 of argv\nset c to items 3 thru -1 of argv\n"
        'if d is "" then\nset d to {}\nelse\nset d to {d}\nend if\n'
        'set r to choose from list c with title "Foreman" with prompt q default items d\n'
        'if r is false then return ""\nreturn item 1 of r',
        prompt,
        q.get("recommended") or "",  # with none, Return must not pick an option
        *choices,
    )
    if pick is None:
        return
    if not pick:
        send(q["home"], "seen", {"decision": q["id"]})
        return
    args = {"decision": q["id"], "label": pick.removesuffix(NEXT)}
    if not pick.endswith(NEXT):
        send(q["home"], "answer", args)
        return
    path = send(q["home"], "answer", {**args, "next_time": "repo"})
    # Some rules need a second yes, and until then Foreman has not saved the answer either.
    end = time.time() + q.get("wait", 600)
    while not path.exists():
        if time.time() > end:
            return
        time.sleep(0.5)
    out = json.loads(path.read_text())
    if not out.get("confirm"):
        return
    yes = script(
        'display dialog (item 1 of argv) with title "Foreman" buttons {"Only this once", "Yes, from now on"} '
        'default button "Only this once"\nreturn button returned of result',
        out["text"],
    )
    if yes == "Yes, from now on":
        args.update(next_time="repo", confirmed=True)
    send(q["home"], "answer", args)


if __name__ == "__main__":
    main()
