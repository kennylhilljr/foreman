"""The foreman command."""

import argparse
import json
import signal
import sys
import time
import webbrowser
from pathlib import Path

from . import config, inbox, policy


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="foreman", description="Deterministic controller for autonomous builds."
    )
    p.add_argument(
        "--slack-user",
        help="the Slack user id behind this command, when a chat agent runs it",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in (
        "daemon",
        "web",
        "watch",
        "status",
        "questions",
        "rules",
        "rollout",
        "pause",
        "resume",
        "own",
        "rebuild",
    ):
        q = sub.add_parser(name)
        if name in ("pause", "resume"):
            q.add_argument("repo", nargs="?")
        if name == "rollout":
            q.add_argument(
                "--advance",
                action="store_true",
                help="move to the next phase without waiting for the gate",
            )
        if name == "status":
            q.add_argument("--json", action="store_true")
    q = sub.add_parser("goal", help="start from a short prompt or a spec file")
    q.add_argument("repo")
    q.add_argument("text", nargs="?")
    q.add_argument("--file")
    q = sub.add_parser(
        "ask",
        help="for an agent: get a question answered without waiting for the owner",
    )
    q.add_argument("question")
    q.add_argument("--option", action="append", default=[], help="repeat for each")
    q.add_argument("--recommend", default="", help="one of the options")
    q.add_argument("--category", choices=sorted(policy.CATEGORIES), default="other")
    q.add_argument("--repo")
    q.add_argument("--asker", default="an agent", help="who is asking")
    q.add_argument("--wait", type=int, default=100, help="seconds, 100 if not given")
    q = sub.add_parser("answer")
    q.add_argument("decision", type=int)
    q.add_argument("choice", help="the option's number or text")
    q.add_argument(
        "--next-time",
        choices=("repo", "all"),
        help="decide questions like this yourself from now on",
    )
    q.add_argument("--yes", action="store_true", help="confirm a guarded rule")
    q = sub.add_parser("teach")
    q.add_argument("action", choices=("decide", "ask"))
    q.add_argument("category", choices=sorted(policy.CATEGORIES))
    q.add_argument("--repo")
    q.add_argument("--guidance", default="")
    q.add_argument("--yes", action="store_true")
    q = sub.add_parser("rule")
    q.add_argument("state", choices=("active", "suspended", "remove"))
    q.add_argument("rule", type=int)
    for name in ("enable", "disable"):
        sub.add_parser(name).add_argument("repo")
    q = sub.add_parser("retry")
    q.add_argument("job", type=int)
    q.add_argument("--switch", action="store_true", help="use the other model")
    sub.add_parser("park").add_argument("job", type=int)
    sub.add_parser("stop-goal").add_argument("goal", type=int)
    sub.add_parser("canary").add_argument("provider")
    q = sub.add_parser("replay", help="run past issues again to compare a change")
    q.add_argument("--cases", help="a cases.json saved by an earlier replay")
    q.add_argument(
        "--candidate",
        action="append",
        default=[],
        help="compare with provider=claude|codex,model=NAME,prompts=FOLDER (repeatable)",
    )
    q.add_argument("--limit", type=int, default=10, help="how many cases to pick")
    q.add_argument("--yes", action="store_true", help="start the model runs")
    q = sub.add_parser("open", help="sign in to the web page")
    q.add_argument(
        "--print", action="store_true", dest="show", help="print the link only"
    )
    q.add_argument("--phone", action="store_true", help="a link for the Tailscale name")
    a = p.parse_args(argv)
    if a.cmd == "watch":
        # Before config.load: the watcher has to report a config.json that cannot be read.
        from . import watch

        found = watch.main()
        print("; ".join(found) if found else "ok")
        return 0
    cfg = config.load()
    if a.cmd in ("daemon", "web"):
        from . import daemon, web

        {"daemon": daemon.main, "web": web.main}[a.cmd]()
        return 0
    if a.cmd == "open":
        return open_page(cfg, a)
    if a.cmd == "replay":
        return replay_command(cfg, a)
    if a.cmd in ("status", "questions", "rules"):
        return show(cfg, a)
    if a.cmd == "ask":
        return ask(cfg, a)
    args = {}
    cmd = a.cmd.replace("-", "_")
    if cmd == "goal":
        args = {"repo": a.repo, "text": Path(a.file).read_text() if a.file else a.text}
        if not args["text"]:
            p.error("give the goal as text or with --file")
    elif cmd == "answer":
        args = {
            "decision": a.decision,
            "label": option(cfg, a.decision, a.choice),
            "next_time": a.next_time,
            "confirmed": a.yes,
        }
    elif cmd == "teach":
        args = {
            "action": a.action,
            "category": a.category,
            "repo": a.repo,
            "guidance": a.guidance,
            "confirmed": a.yes,
        }
    elif cmd == "rule":
        args = {"rule": a.rule, "state": "removed" if a.state == "remove" else a.state}
    elif cmd in ("enable", "disable"):
        cmd, args = "enable", {"repo": a.repo, "on": a.cmd == "enable"}
    elif cmd == "retry":
        args = {"job": a.job, "switch": a.switch}
    elif cmd == "park":
        args = {"job": a.job}
    elif cmd == "stop_goal":
        args = {"goal": a.goal}
    elif cmd == "canary":
        args = {"provider": a.provider}
    elif cmd == "rollout":
        args = {"advance": a.advance}
    elif cmd in ("pause", "resume") and a.repo:
        args = {"repo": a.repo}
    who, via = (a.slack_user, "slack") if a.slack_user else ("owner", "cli")
    # A rebuild fetches every repository that has a pull request, and its answer says what was not recovered.
    wait = 20
    if cmd == "rebuild":
        from .watch import beat_at

        if time.time() - beat_at(cfg["home"]) < 240:
            wait = 1800
            print("Rebuilding. This can take several minutes.", flush=True)
    out = inbox.reply(cfg["home"], inbox.put(cfg["home"], cmd, who, via, **args), wait)
    print(out["text"])
    return 0 if out["ok"] else 1


def replay_command(cfg, a):
    from . import replay

    # A chat agent has no permission check here, and this spends tokens.
    if a.slack_user:
        raise SystemExit("replay runs from the terminal only")

    def interrupt(*_):
        raise KeyboardInterrupt

    # Workers run in groups of their own. Ending this command has to reach them.
    old = {s: signal.signal(s, interrupt) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        return replay.main(cfg, a.cases, a.candidate, a.limit, a.yes)
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


def ask(cfg, a):
    """Exit code 0 with an answer, 2 when the owner has the question, 3 when there is no answer yet."""
    from . import asked
    from .web import Reader

    who, via = (a.slack_user, "slack") if a.slack_user else ("owner", "cli")
    cid = inbox.put(
        cfg["home"],
        "ask",
        who,
        via,
        asker=a.asker,
        question=a.question,
        options=a.option,
        recommended=a.recommend,
        category=a.category,
        repo=a.repo,
    )
    out = inbox.reply(cfg["home"], cid)
    if not out["ok"]:
        print(out["text"])
        return 3 if out.get("late") else 1
    r, end = Reader(cfg["home"]), time.time() + a.wait
    again = "Go on with other work, and run the same command later to get the answer."
    while True:
        d = r.all("SELECT * FROM decision WHERE id=?", int(out["text"]))[0]
        if d["answer"] is not None:
            by = "the owner" if d["decided_by"] == "owner" else "Foreman"
            print(f"Answer: {d['answer']}")
            if d["reason"]:
                print(f"Why: {d['reason']}")
            print(f"Decided by {by}, question {d['id']}.")
            return 0
        if not asked.with_decider(d):
            print(f"Question {d['id']} is for the owner, who has been told. {again}")
            return 2
        if time.time() >= end:
            print(f"Foreman is still deciding question {d['id']}. {again}")
            return 3
        time.sleep(2)


def open_page(cfg, a):
    from .web import new_code

    hosts = cfg.get("web_hosts", [])
    if a.phone and not hosts:
        raise SystemExit("set web_hosts in config.json to the Tailscale name first")
    base = f"https://{hosts[0]}" if a.phone else f"http://127.0.0.1:{cfg['web_port']}"
    link = f"{base}/login#code={new_code(cfg['home'])}"
    if a.show or not webbrowser.open(link):
        print(link)
    return 0


def option(cfg, did, choice):
    from .web import Reader

    r = Reader(cfg["home"])
    raw = r.val("SELECT options_json FROM decision WHERE id=?", did)
    if raw is None:
        raise SystemExit(f"there is no question {did}")
    labels = [o["label"] for o in json.loads(raw)]
    if choice.isdigit() and 1 <= int(choice) <= len(labels):
        return labels[int(choice) - 1]
    return next((x for x in labels if x.lower() == choice.lower()), choice)


def show(cfg, a):
    from .web import state

    st = state(cfg)
    if a.cmd == "status" and a.json:
        print(json.dumps(st))
        return 0
    if a.cmd == "rules":
        for r in st["rules"] or [
            {"id": 0, "state": "", "text": "No rules yet.", "used_count": 0}
        ]:
            print(
                f"{r['id']:>3} {r['state']:<9} {r['text']} Used {r['used_count']} times."
            )
        return 0
    if a.cmd == "questions" or st["questions"]:
        for q in st["questions"]:
            print(f"Question {q['id']} ({q['repo']}): {q['question']}")
            for i, o in enumerate(q["options"], 1):
                print(f"   {i}. {o}{' (recommended)' if o == q['recommended'] else ''}")
        if a.cmd == "questions":
            print("" if st["questions"] else "No questions.")
            return 0
    age = st["now"] - st["health"]["last_tick"]
    print(
        f"Phase {st['stage']['n']}: {st['stage']['name']}. Main loop ran {age} s ago."
        + (f" Paused {st['paused']}." if st["paused"] else "")
    )
    if st["standby"]:
        print(
            f"This Mac is only watching: {st['standby']}. To run Foreman here: foreman own"
        )
    for j in st["jobs"]:
        if j["attempt"] or (j["enabled"] and j["state"] != "ready"):
            t = j["attempt"]
            print(
                f"  {j['repo'].split('/')[1]} #{j['issue_number']} {j['state']}"
                + (f" {t['provider']} {t['role']}" if t else "")
                + f"  {j['title'][:60]}"
            )
    ready = sum(j["state"] == "ready" for j in st["jobs"])
    print(
        f"{ready} jobs ready, {len(st['repos'])} repositories, {sum(r['enabled'] for r in st['repos'])} run by Foreman."
    )
    for p in st["providers"]:
        money = (
            f", ${p['spent_usd']:.2f} of ${p['cap_usd']} this period"
            if "cap_usd" in p
            else ""
        )
        print(
            f"  {p['name']}: {p['breaker']}, {p['used'] / 1e6:.1f}M of {p['daily_token_cap'] / 1e6:.0f}M tokens today{money}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
