"""Runs a job's acceptance commands in a macOS sandbox and prints JSON events. Started by Foreman, never by a worker."""

import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from foreman.workers import TOOLCHAINS, cache_env, own_folder  # noqa: E402

# Local services of the owner that a test has no business reaching: Foreman's page and the OpenClaw gateway.
PRIVATE_PORTS = (8790, 18789)
FILES = 10240
NO_EXEC = (
    "/bin/launchctl",
    "/usr/bin/osascript",
    "/usr/bin/open",
    "/usr/bin/at",
    "/usr/bin/crontab",
    "/usr/bin/security",
    "/usr/bin/automator",
    "/usr/bin/shortcuts",
)


def profile(work, own, cache, network, ports=PRIVATE_PORTS):
    """The macOS sandbox for one command: it reads the system, the toolchains and the checkout, and writes only to the
    checkout, its own temporary folder and its job's cache. With network, a setup step can also download over HTTPS."""
    home = Path.home().resolve()
    reads = " ".join(f'(subpath "{home}/{d}")' for d in TOOLCHAINS)
    mine = " ".join(f'(subpath "{p}")' for p in (work, own, cache))
    # No other Unix socket: the ssh agent and Docker listen on some.
    online = (
        '(allow network-outbound (remote tcp "*:443") (remote tcp "*:53") (remote udp "*:53")'
        ' (literal "/private/var/run/mDNSResponder"))'
    )
    net = (
        '(deny network*)(allow network* (local ip "localhost:*") (remote ip "localhost:*"))'
        + (online if network else "")
        + "".join(
            f'(deny network-outbound (remote ip "localhost:{p}"))'
            f'(deny network-bind (local ip "localhost:{p}"))'
            for p in ports
        )
        + f"(allow network* {mine})"
    )
    return (
        f"(version 1)(allow default){net}(deny file-write*)"
        f'(allow file-write* {mine} (subpath "/private/var/folders") (subpath "/private/tmp")'
        ' (literal "/dev/null") (literal "/dev/ptmx") (literal "/dev/tty") (literal "/dev/stdout") (literal "/dev/stderr") (regex #"^/dev/ttys"))'
        f'(deny file-read* (subpath "{home}"))(allow file-read* (literal "{home}") {reads} {mine})'
        f'(allow file-read-metadata (subpath "{home}"))'
        # Node looks at the package.json and node_modules of every folder above a checkout, and stops at one it can see but
        # not read. Refusing to show them gives the same error. The caches and records in there stay unreadable.
        f'(allow file-read* (literal "{home}/package.json") (subpath "{home}/node_modules"))'
        f'(deny file-read-data (regex #"^{re.escape(str(home))}/node_modules/\\."))'
        f'(deny file-write* (subpath "{work}/.git"))'
        # The folders stay what they are: a run cannot move one away and leave a link in its place.
        f'(deny file-write-create file-write-unlink (literal "{work}") (literal "{cache}"))'
        # Ways to have another, unsandboxed process act for this one.
        "(deny lsopen)(deny appleevent-send)(deny job-creation)(deny user-preference-write)"
        # lsof first asks for every process id. It still learns nothing about those outside the sandbox.
        "(deny process-info*)(allow process-info-listpids)(allow process-info* (target same-sandbox))"
        '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))'
        "(deny signal)(allow signal (target same-sandbox))"
        f"(deny process-exec {' '.join(f'(literal {json.dumps(p)})' for p in NO_EXEC)})"
        '(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd")'
        ' (global-name "com.apple.securityd.xpc") (global-name-prefix "com.apple.secd")'
        ' (global-name "com.apple.pasteboard.1"))'
    )


def say(kind, **kw):
    print(json.dumps({"type": kind, **kw}), flush=True)


def run(cmd, cwd, env, log, timeout):
    """The exit code of one command. Whatever it started in the background ends with it."""
    p = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        process_group=0,
    )
    try:
        return p.wait(timeout)
    except subprocess.TimeoutExpired:
        return 124
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # nothing is left


def tail(log, chars=6000):
    log.seek(max(0, log.seek(0, os.SEEK_END) - 4 * chars))
    return log.read().decode(errors="replace")[-chars:]


def main():
    # Foreman stops a run with SIGTERM; leaving through run() also ends the command's own group.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    # launchd gives Foreman 256 open files, which a test suite can use up. A terminal and CI give far more.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < FILES:
        most = FILES if hard == resource.RLIM_INFINITY else min(FILES, hard)
        resource.setrlimit(resource.RLIMIT_NOFILE, (most, hard))
    spec = json.loads(Path(sys.argv[1]).read_text())
    work, run_dir = Path(spec["work"]), Path(sys.argv[1]).resolve().parent
    work = work.parent.resolve() / work.name  # never where a link in its place points
    own = run_dir / "tmp"
    own.mkdir(parents=True, exist_ok=True)
    cache = own_folder(spec.get("cache") or own / "cache")
    ports = (*PRIVATE_PORTS, *spec.get("ports", ()))
    real, home = Path.home(), own / "home"
    home.mkdir(exist_ok=True)
    env = dict(
        os.environ,
        CI="1",
        # An empty home folder. The real one is hidden, and git stops when it may not read the settings there.
        HOME=str(home),
        UV_PYTHON_INSTALL_DIR=str(real / ".local/share/uv/python"),
        PLAYWRIGHT_BROWSERS_PATH=str(real / "Library/Caches/ms-playwright"),
        PYENV_ROOT=str(real / ".pyenv"),
        RUSTUP_HOME=str(real / ".rustup"),
        # A Rust build takes every core otherwise, on a Mac somebody is using.
        CARGO_BUILD_JOBS=str(max(1, (os.cpu_count() or 4) // 2)),
        TMPDIR=str(own),
        **cache_env(cache),
        # The environment outranks a checkout's .npmrc, which could otherwise name a script of its own as git.
        npm_config_git=shutil.which("git") or "/usr/bin/git",
        PYTHONDONTWRITEBYTECODE="1",
        # A Python environment made by a setup step. Outside the checkout, so it never ends up in a commit.
        UV_PROJECT_ENVIRONMENT=str(own / "venv"),
        PATH=f"{own / 'venv' / 'bin'}:{os.environ['PATH']}",
    )
    say("start")
    if not spec["commands"]:
        text = "There is no acceptance command to run."
        none = {"command": "", "code": 1, "seconds": 0, "tail": text}
        say("verify_result", ok=False, results=[none])
        return
    stop = threading.Event()

    def beat():
        while not stop.wait(20):
            say("heartbeat")

    threading.Thread(target=beat, daemon=True).start()
    results, ok = [], True
    steps = [(c, True) for c in spec.get("setup", [])] + [
        (c, False) for c in spec["commands"]
    ]
    for command, network in steps:
        cmd = ["/bin/bash", "-c", command]
        if spec["sandbox"]:
            cmd = [
                "/usr/bin/sandbox-exec",
                "-p",
                profile(work, own, cache, network, ports),
                *cmd,
            ]
        began = time.time()
        with open(run_dir / "command.log", "wb+") as log:
            code = run(cmd, work, env, log, spec["timeout"])
            end = tail(log)
        results.append(
            {
                "command": command,
                "code": code,
                "seconds": round(time.time() - began),
                "tail": end,
            }
        )
        say("command", command=command, code=code)
        if code:
            ok = False
            break
    stop.set()
    say("verify_result", ok=ok, results=results)


if __name__ == "__main__":
    main()
