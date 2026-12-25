"""Starting model processes, reading their event streams, and stopping them."""

import datetime
import functools
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
READ_ONLY = {"reviewer", "decider", "doctor", "triage", "planner"}
# The only parts of the home folder a worker's commands may read, besides its own checkout.
TOOLCHAINS = [
    ".nvm",
    ".pyenv",
    ".rustup",
    ".cargo/bin",
    ".cargo/registry",
    ".cargo/env",
    ".bun/bin",
    ".deno/bin",
    ".local/bin",
    # Not all of .local/share/uv: uv keeps its stored credentials there too.
    ".local/share/uv/python",
    ".local/share/uv/tools",
    ".local/share/claude",
    "go/bin",
    "go/pkg",
    "Library/Caches/ms-playwright",  # the browsers that Playwright tests start
]
REGISTRIES = [
    "registry.npmjs.org",
    "nodejs.org",  # node-gyp downloads Node's headers to build native packages
    "pypi.org",
    "files.pythonhosted.org",
    "crates.io",
    "static.crates.io",
    "index.crates.io",
    "proxy.golang.org",
    "sum.golang.org",
]
USAGE = re.compile(
    r"usage limit|hit your .{0,20}limit|limit reached|out of (?:credits|usage)", re.I
)
TRY_AT = re.compile(
    r"try again at (?:([A-Z][a-z]{2}) (\d{1,2})(?:st|nd|rd|th)?,? (\d{4}) )?(\d{1,2}):(\d{2}) ?([AP]M)",
    re.I,
)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def schema(role):
    name = {
        "builder": "build",
        "reviewer": "review",
        "triage": "triage",
        "planner": "plan",
        "decider": "decision",
        "doctor": "doctor",
        "tester": "test",
        "canary": "canary",
    }[role]
    return ROOT / "schemas" / f"{name}.json"


def model_for(cfg, provider, role, risk="normal", fresh=False):
    m = cfg["models"][provider]
    if role == "builder" and (risk == "high" or fresh) and "builder_high" in m:
        return m["builder_high"]
    return m.get(role, m["default"])


def own_folder(path):
    """The folder itself, made if needed. A run can swap a folder it may write for a link, so a link is removed and
    never followed."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        path.unlink()
    path.mkdir(exist_ok=True)
    return path.parent.resolve() / path.name


def cache_env(cache):
    """Point the package tools at a folder a sandbox can write. Their usual ones are in the home folder."""
    return {
        "XDG_CACHE_HOME": str(cache),
        "npm_config_cache": str(Path(cache) / "npm"),
        "npm_config_devdir": str(Path(cache) / "node-gyp"),
        "PIP_CACHE_DIR": str(Path(cache) / "pip"),
        "UV_CACHE_DIR": str(Path(cache) / "uv"),
        "CARGO_HOME": str(Path(cache) / "cargo"),
    }


def claude_cmd(cfg, role, model, session, resume, work, cache=None):
    """User settings, plugins, hooks and MCP servers stay out. File tools reach only the checkout. Bash runs in Claude
    Code's own OS sandbox, where the home folder is hidden except for the checkout and the toolchains."""
    home = Path.home()
    work = Path(work).resolve()
    settings = {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "denyRead": [str(home)],
                "allowRead": [str(work), *(str(home / t) for t in TOOLCHAINS)],
                "denyWrite": [
                    str(work / ".git" / "config"),
                    str(work / ".git" / "hooks"),
                ],
            },
            "network": {"allowedDomains": REGISTRIES, "allowLocalBinding": True},
        },
        "permissions": {
            "blockReadsOutsideWorkingDirectories": True,
            "blockWritesOutsideWorkingDirectories": True,
        },
    }
    if cache:
        settings["sandbox"]["filesystem"]["allowRead"].append(str(cache))
        settings["sandbox"]["filesystem"]["allowWrite"] = [str(cache)]
    tools, allow = "Read,Grep,Glob", [f"Read(/{work}/**)"]
    if role == "canary":
        tools, allow = "", []
    elif role not in READ_ONLY:
        tools, allow = (
            "Read,Edit,Write,Grep,Glob,Bash",
            [*allow, f"Edit(/{work}/**)", "Bash"],
        )
    cmd = [
        cfg["bin"]["claude"],
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--effort",
        "medium",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-mode",
        "dontAsk",
        "--settings",
        json.dumps(settings),
        "--tools",
        tools,
        "--json-schema",
        json.dumps(json.loads(schema(role).read_text())),
    ]
    cmd += ["--resume", session] if resume else ["--session-id", session]
    return cmd + (["--allowedTools", *allow] if allow else [])


def codex_profile(role, cache=None):
    """A permission profile: system files and toolchains readable, the checkout writable for builders, nothing else."""
    access = "read" if role in READ_ONLY or role == "canary" else "write"
    files = {":minimal": "read", ":workspace_roots": {".": access, ".git": "read"}}
    files |= {str(Path.home() / t): "read" for t in TOOLCHAINS}
    files |= {
        p: "read"
        for p in (
            "/opt/homebrew",
            "/usr/local",
            "/Library/Frameworks",
            "/Library/Developer",
        )
    }
    if cache:
        files[str(cache)] = "write"
    net = {"enabled": access == "write", "domains": {d: "allow" for d in REGISTRIES}}
    return [
        "-c",
        'default_permissions="foreman"',
        "-c",
        "features.network_proxy=true",
        "-c",
        f"permissions.foreman.filesystem={toml(files)}",
        "-c",
        f"permissions.foreman.network={toml(net)}",
    ]


def toml(v):
    if isinstance(v, dict):
        return (
            "{" + ", ".join(f"{json.dumps(k)} = {toml(x)}" for k, x in v.items()) + "}"
        )
    return json.dumps(v)


def codex_cmd(cfg, role, model, run_dir, session, resume, high=False, cache=None):
    cmd = [
        cfg["bin"]["codex"],
        "exec",
        "--json",
        "--ignore-user-config",
        "--ignore-rules",
        "--disable",
        "multi_agent",
        "--disable",
        "multi_agent_v2",
        "--disable",
        "fast_mode",
        *codex_profile(role, cache),
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{"high" if high else "medium"}"',
        "--skip-git-repo-check",
        "--output-schema",
        str(schema(role)),
        "-o",
        str(run_dir / "last.txt"),
    ]
    if role in READ_ONLY:
        # A change must not be able to instruct its own reviewer.
        cmd += ["-c", "project_doc_max_bytes=0"]
    return cmd + (["resume", session, "-"] if resume else ["-"])


def api_cmd(spec):
    """The worker for a review through the OpenAI API. It holds no tools and reads no checkout."""
    return [sys.executable, "-I", str(ROOT / "foreman" / "api_review.py"), str(spec)]


def clean_env(cfg, extra=None):
    """A worker never sees tokens from this process."""
    keep = (
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "TERM",
        "SHELL",
        "CODEX_HOME",
        "FAKE_PLAN",
    )
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(PATH=cfg["path"], GIT_TERMINAL_PROMPT="0", CI="1", NO_COLOR="1")
    # rustup keeps cargo here, and a service's PATH does not include it.
    cargo = Path.home() / ".cargo" / "bin"
    if cargo.is_dir():
        env["PATH"] += f":{cargo}"
    # The owner's git config is out of reach inside the sandboxes.
    env.update(
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_AUTHOR_NAME="foreman",
        GIT_AUTHOR_EMAIL="foreman@localhost",
        GIT_COMMITTER_NAME="foreman",
        GIT_COMMITTER_EMAIL="foreman@localhost",
    )
    env.update(extra or {})
    return env


def spawn(cmd, cwd, run_dir, prompt, env):
    """Start a process in its own group. Its output goes to files, so a Foreman restart loses nothing."""
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "prompt.md").write_text(prompt)
    tmp = run_dir / "tmp"
    tmp.mkdir(exist_ok=True)
    env = dict(env, TMPDIR=str(tmp))
    # The CLI needs the checkout as its folder, the wrapper needs the run folder for its files.
    script = (
        'echo $$ > "$RUN_DIR/pid"; '
        'cd "$WORK_DIR" && "$@" < "$RUN_DIR/prompt.md" > "$RUN_DIR/events.jsonl" 2> "$RUN_DIR/stderr.txt"; '
        'echo $? > "$RUN_DIR/exit.tmp"; mv "$RUN_DIR/exit.tmp" "$RUN_DIR/exit"'
    )
    env.update(RUN_DIR=str(run_dir), WORK_DIR=str(cwd))
    (run_dir / "boot").write_text(boot_id())
    p = subprocess.Popen(
        ["/bin/sh", "-c", script, "worker", *cmd],
        cwd=str(run_dir),
        env=env,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return p


@functools.cache
def boot_id():
    """A name for this boot that no clock correction changes, or "" when the system will not say."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    try:
        return subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def stale(run_dir):
    """Whether the pid on file was written before this boot, so the number may now mean anything."""
    try:
        written = (run_dir / "pid").stat().st_mtime
    except OSError:
        return False
    try:
        then = (run_dir / "boot").read_text().strip()
    except OSError:
        then = ""
    if then and boot_id():
        return then != boot_id()
    # No name to compare, so go by the clock.
    # Time since boot, counting sleep: that is CLOCK_MONOTONIC on macOS and CLOCK_BOOTTIME on Linux.
    since_boot = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
    return written < time.time() - time.clock_gettime(since_boot)


def reused(pid, run_dir):
    """Whether this number now belongs to something other than the worker and what it left running."""
    if stale(run_dir):
        return True
    try:
        os.waitpid(pid, os.WNOHANG)  # reap our own finished worker first
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False  # the leader is gone; its group may still hold what it started
    except PermissionError:
        return True
    return not is_worker(pid)


def is_worker(pid):
    try:
        out = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True
        ).stdout
    except (
        OSError
    ):  # ps itself may be blocked; the pid answers, so the worker counts as alive
        return True
    return "worker" in out or not out


def alive(pid, run_dir):
    """Whether the worker's process group still runs. The run folder guards against a reused pid."""
    if not pid or (run_dir / "exit").exists() or stale(run_dir):
        return False
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done:
            return False
    except ChildProcessError:
        pass  # started by an earlier Foreman process
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return is_worker(pid)


def tree(pid):
    """(process ids, memory in MB) of a worker, everything in its group and everything those started.
    None when it could not be measured."""
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pgid=,rss="],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [[int(x) for x in line.split()] for line in out.splitlines()]
    if not rows:
        return None
    mine = {r[0] for r in rows if pid in (r[0], r[2])}
    while more := {r[0] for r in rows if r[1] in mine} - mine:
        mine |= more
    return sorted(mine), sum(r[3] for r in rows if r[0] in mine) // 1024


def kill(pid, grace=5):
    if not pid:  # killpg(0) would be Foreman's own group
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        end = time.time() + grace
        while time.time() < end:
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass  # the leader is gone; others in its group may still be ending
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                break
            time.sleep(0.05)


def orphans(work):
    """{pid: folder name} of processes whose parent is gone and that still sit in a folder under work.

    A test can start a server in a process group of its own, which killing the worker's group does not reach.
    Raises OSError or SubprocessError when the lookup fails, which is not the same as finding none."""
    rows = subprocess.run(
        ["ps", "-xo", "pid=,ppid="],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout.split("\n")
    pids = [r.split()[0] for r in rows if r.split()[1:] == ["1"]]
    if not pids:
        return {}
    # Its exit code is 1 whenever one of them has ended, so this process is asked about too, as proof of an answer.
    me = str(os.getpid())
    try:
        out = subprocess.run(
            ["/usr/sbin/lsof", "-w", "-a", "-d", "cwd", "-p", ",".join([me, *pids])]
            + ["-Fpn"],
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout
    except FileNotFoundError:
        return {}  # every Mac has it; the tests also run on Linux
    if f"p{me}" not in out.splitlines():
        raise OSError("lsof did not answer")
    root, found, pid = os.path.realpath(work) + "/", {}, None
    for line in out.splitlines():
        if line[:1] == "p":
            pid = int(line[1:])
        elif line[:1] == "n" and pid != int(me) and line[1:].startswith(root):
            found[pid] = line[1:].removeprefix(root).split("/")[0]
    return found


def reset_time(message, now):
    """Unix time named in a CLI limit message (local time), or None."""
    m = TRY_AT.search(message or "")
    if not m:
        return None
    mon, day, year, hour, minute, half = m.groups()
    base = datetime.datetime.fromtimestamp(now)
    try:
        date = (
            (int(year), MONTHS.index(mon.lower()) + 1, int(day))
            if mon
            else (base.year, base.month, base.day)
        )
        at = datetime.datetime(
            *date, int(hour) % 12 + (12 if half.upper() == "PM" else 0), int(minute)
        ).timestamp()
    except ValueError:
        return None
    if at >= now or mon:
        return at
    # Only a time of day. Long past means tomorrow. Just past means the limit is about to lift: the message
    # drops the seconds, so ask again shortly.
    return at + 86400 if now - at > 43200 else now + 300


class Stream:
    """What a run's event file says so far. Limits and errors come only from the CLI's own top-level events."""

    def __init__(self, provider):
        self.provider = provider
        self.events = 0
        self.input = self.cached = self.output = 0
        self.session = None
        self.result = None
        self.failed = None
        self.limit_until = None
        self.limited = False
        self.last = ""
        self.models = set()
        self._seen = {}
        # Only for the API worker: what it was billed for, and why it gave no result.
        self.usage = self.kind = None
        self.unbilled = False

    def feed(self, text, now):
        for line in text.split("\n"):  # splitlines would also cut inside JSON strings
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and isinstance(e.get("type"), str):
                self.events += 1
                read = {"claude": self._claude, "codex": self._codex}
                read.get(self.provider, self._openai)(e, now)
        return self

    def _add(self, u):
        self.cached += u.get("cache_read_input_tokens") or 0
        self.input += sum(
            u.get(k) or 0
            for k in (
                "input_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
        )
        self.output += u.get("output_tokens") or 0

    def _claude(self, e, now):
        kind = e["type"]
        self.session = e.get("session_id") or self.session
        if kind == "rate_limit_event":
            info = e.get("rate_limit_info") or {}
            self.limited = info.get("status") == "rejected"
            at = info.get("resetsAt")
            self.limit_until = (
                at if self.limited and isinstance(at, (int, float)) else None
            )
        elif kind == "assistant" and isinstance(e.get("message"), dict):
            m = e["message"]
            self.models.add(m.get("model"))
            if m.get("id") and m["id"] not in self._seen:
                self._seen[m["id"]] = 1
                self._add(m.get("usage") or {})
            for c in m.get("content") or []:
                if isinstance(c, dict):
                    self.last = c.get("text") or (
                        f"{c.get('name')}" if c.get("type") == "tool_use" else self.last
                    )
        elif kind == "result":
            u = e.get("usage")
            if isinstance(u, dict):
                self.input = self.cached = self.output = 0
                self._add(u)
            if e.get("is_error") or e.get("subtype") != "success":
                self.failed = str(e.get("result") or e.get("subtype"))[:500]
            else:
                self.result = e.get("structured_output")
                if self.result is None:
                    self.result = parse_json(e.get("result"))

    def _openai(self, e, now):
        kind = e["type"]
        if kind == "api.usage":
            u = self.usage = e.get("usage") or {}
            self.input = u.get("input_tokens") or 0
            self.cached = (u.get("input_tokens_details") or {}).get(
                "cached_tokens"
            ) or 0
            self.output = u.get("output_tokens") or 0
        elif kind == "api.unbilled":
            self.unbilled = True
        elif kind == "api.result":
            self.result = e.get("result")
        elif kind == "api.failed":
            self.kind, self.failed = e.get("kind"), str(e.get("why"))[:500]

    def _codex(self, e, now):
        kind = e["type"]
        if kind == "thread.started":
            self.session = e.get("thread_id")
        elif kind == "turn.completed":
            u = e.get("usage") or {}
            self.input += u.get("input_tokens") or 0
            self.cached += u.get("cached_input_tokens") or 0
            self.output += u.get("output_tokens") or 0
        elif kind in ("turn.failed", "error"):
            err = e.get("error") if isinstance(e.get("error"), dict) else e
            self.failed = str(err.get("message") or "")[:500]
            if USAGE.search(self.failed):
                self.limited = True
                self.limit_until = reset_time(self.failed, now)
        elif kind == "item.completed":
            item = e.get("item") or {}
            self.last = item.get("text") or item.get("command") or self.last
            if item.get("type") == "agent_message":
                self.failed = None
                self.result = parse_json(item.get("text"))


def parse_json(text):
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else None
    except (TypeError, ValueError):
        return None


def check_shape(value, spec):
    """A small check that value fits our own schemas, all the way down."""
    if "enum" in spec and value not in spec["enum"]:
        return False
    kinds = spec.get("type")
    ok = {
        "string": str,
        "array": list,
        "object": dict,
        "boolean": bool,
        "integer": int,
        "number": (int, float),
        "null": type(None),
    }
    if kinds and not any(
        isinstance(value, ok[t])
        for t in (kinds if isinstance(kinds, list) else [kinds])
    ):
        return False
    if isinstance(value, dict):
        return all(k in value for k in spec.get("required", [])) and all(
            check_shape(value[k], s)
            for k, s in spec.get("properties", {}).items()
            if k in value
        )
    if isinstance(value, list) and "items" in spec:
        return all(check_shape(v, spec["items"]) for v in value)
    return True


def classify(stream, exit_code, stderr):
    """(state, error_class) for a finished run."""
    if stream.limited:
        return "failed", "quota"
    tail = "\n".join((stderr or "").strip().splitlines()[-3:])
    text = f"{stream.failed or ''}\n{tail if exit_code else ''}"
    if exit_code == 0 and stream.result is not None and not stream.failed:
        return "succeeded", None
    if re.search(
        r"not logged in|please run .?/login|401|invalid api key|authentication",
        text,
        re.I,
    ):
        return "failed", "auth"
    if re.search(r"overloaded|\b5\d\d\b|connection|timed? ?out|network", text, re.I):
        return "failed", "provider"
    if stream.events == 0:
        return "failed", "start"
    return "failed", "unknown"


def new_session():
    return str(uuid.uuid4())
