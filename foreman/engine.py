"""The control loop. Code decides every transition; models only do the work inside an attempt."""

import contextlib
import functools
import json
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import asked, budgets, goals, marker, policy, prompts, rebuild, workers
from .git import MAIL, Conflict, GitError, Repo, Unreachable, remove_tree, slug
from .github import GitHubError
from .store import ACTIVE, WORK, BadMove

BACKOFF = (60, 300, 900)
OWNER_A_DAY = 3  # questions one job may put to the owner in a day
# Waits before asking GitHub to run cut-short CI again; the last one repeats, and reaching it tells the owner.
CI_WAITS = (60, 300, 900, 1800, 3600, 7200)
# Fetches Node's headers while the network is on, so native parts can be built with it off. npm's own node-gyp,
# never one the repository installed.
NODE_HEADERS = (
    'node "$(dirname "$(command -v node)")/../lib/node_modules/npm/node_modules/node-gyp/bin/node-gyp.js"'
    " install --ensure || true"
)
# Python packages go to an environment in the run's own temporary folder, which verify_run.py puts first on PATH.
# Online only ready-made wheels are fetched, because building a package runs its code. The last step also saves the
# usual build tools, so that the project itself can be built with the network off.
UV_ONLINE = [
    "uv sync --frozen --all-extras --no-install-project --no-build || true",
    'uv pip install -q --only-binary :all: --target "$TMPDIR/build-tools" '
    "setuptools wheel hatchling editables uv_build || true",
]
UV_OFFLINE = ["uv sync --frozen --all-extras --offline || true"]
# --only-binary does not cover a local folder, so "." or "-e ." in a requirements file would be built, and run, with the
# network on. Only requirements named from an index are passed on; the rest is installed by the offline step.
PIP_FILTER = r"""
import codecs, contextlib, io, re, sys
from pathlib import Path

# Only what a version and a marker are written with. A "$" above all: pip puts a variable's value in place of ${NAME}.
VERSION = r"(===?|[<>!~]=|[<>])[\w.*+!,<>=~\s-]*"
PLAIN = re.compile(
    r"[A-Za-z0-9][\w.-]*\s*(\[[\w., -]*\])?\s*"
    rf"({VERSION}|\(\s*{VERSION}\)\s*)?(;[\w.*+!,<>=~\s'\"()-]*)?", re.A
)
ARCHIVE = tuple(".zip .whl .tar .tgz .gz .bz2 .tbz .xz .txz .lz .tlz .lzma".split())
HASH = r"--hash[= ](?:sha256|sha384|sha512):[0-9A-Fa-f]+"
LOCAL = re.compile(r"([^\[\];:@\s-][^\[\];:@\s]*)\s*(?:\[([\w., -]*)\])?\s*(?:;[^/\\]*)?")
# These say where packages must not come from. Without them pip would ask pypi.org for the names of private ones.
SOURCE = re.compile(r"-i|--(?:i|py|no-i)[a-z-]*")
# pip also takes the long option cut short.
EDITABLE = re.compile(r"(?:-e|--ed(?:itable|itabl|itab|ita|it|i)?(?=[= ]))[= ]*")
plain, hashed, pins, indexes, local, build = [], [], [], [], [], []
seen = set()
require = False
closed = None  # the option that keeps this file off the online install
projects = {}  # local projects by name, each with the function that adds the extras asked for
BROKEN = (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError)


def named(text):
    # Whether this asks an index for a package and nothing else.
    name = re.match(r"[\w.-]*", text)[0].lower()
    # pip takes everything before the marker, extras aside, for a file name when it ends like one: foo>=1.tar.gz.
    whole = re.sub(r"\s*\[[^\]]*\]$", "", text.split(";")[0].strip(" \t)")).lower()
    plain = PLAIN.fullmatch(text) and not re.search(r"\s-", text)
    return bool(plain) and not name.endswith(ARCHIVE) and not whole.endswith(ARCHIVE)


def usable(dep):
    # Whether an entry from a project's own file can go on a line of its own in a requirements file.
    dep = dep.strip()
    return len(dep) < 500 and dep.isprintable() and named(dep)


def norm(name):
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def items(value):
    if not isinstance(value, list):
        raise TypeError
    return value


def project(folder, extras, where):
    # The build tools and static dependencies of a project in the checkout, read as data. Nothing of it is run, and the file is the
    # change's own, so it may hold anything.

    def note(why):
        print(f"foreman setup: {where}: {why}", file=sys.stderr)

    try:
        import tomllib  # here, so that an older python3 still filters the rest
    except ImportError:
        why = "python3 is older than 3.11, so pyproject.toml cannot be read"
        return note(why + " and the dependencies are not installed")

    try:
        root = Path.cwd().resolve()
        path = (root / folder / "pyproject.toml").resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return note("no pyproject.toml in the checkout for this project, so its dependencies are not installed")
        with path.open("rb") as f:
            raw = f.read(1_000_001)
        if len(raw) > 1_000_000:
            return note("pyproject.toml is too large to read, so the dependencies are not installed")
        table = tomllib.loads(raw.decode())
        for dep in items(table.get("build-system", {}).get("requires", [])):
            if usable(dep):
                build.append(dep.strip())
            else:
                note("a build tool that is not a plain package from an index is not installed")
        table = table["project"]
        dynamic = items(table.get("dynamic", []))
        optional = {norm(k): items(v) for k, v in table.get("optional-dependencies", {}).items()}
        own, queue, done = norm(table.get("name", "")), list(items(table.get("dependencies", []))), set()

        def want(names):
            for extra in filter(None, map(norm, names)):
                if extra in optional and extra not in done:
                    done.add(extra)
                    queue.extend(optional[extra])
                elif extra not in done:
                    note("an extra that was asked for is not a static list, so it is not installed")

        if "dependencies" in dynamic:
            note("the dependencies are dynamic, so only running the project could list them: they are not installed")

        def follow(names):
            want(names)
            while queue:
                dep = queue.pop(0).strip()
                if usable(dep):
                    local.append(dep)
                else:
                    note("a dependency that is not a plain package from an index is not installed")

        projects[own] = follow
        follow(extras)
    except BROKEN:
        note("pyproject.toml has no readable [project] table, so the dependencies are not installed")


def decoded(raw):
    # As pip does. The marks of UTF-32 come first, because one of them starts with one of UTF-16's.
    for marks, name in (
        ((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), "utf-32"),
        ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), "utf-16"),
    ):
        if raw.startswith(marks):
            return raw.decode(name, "replace")
    return raw.decode("utf-8-sig", "replace")


def walk(path, constraint):
    global require, closed
    if (path, constraint) in seen or not path.is_file():
        return
    seen.add((path, constraint))
    text = "\n".join(decoded(path.read_bytes()).splitlines()).replace("\\\n", " ")
    for number, line in enumerate(text.splitlines(), 1):
        line = re.split(r"(?:^|\s)#", line)[0].strip()
        hashes = re.findall(HASH, line)
        line = re.sub(r"\s+" + HASH, "", line).strip()
        more = re.match(r"(-r|--requirement|-c|--constraint)[= ]*(\S+)$", line)
        if not line:
            continue
        if more:
            if "://" not in more[2] and (path.parent / more[2]).is_file():
                walk(path.parent / more[2], constraint or more[1] in ("-c", "--constraint"))
            else:
                why = "a remote file" if "://" in more[2] else "a missing file"
                print(f"left out of the online install: {path.name} line {number}: {more[1]} ({why})", file=sys.stderr)
        elif re.match(r"(--index-url|--extra-index-url|-i)[= ]\s*https://[^\s$]+$", line):
            indexes.append(line)
        elif line == "--require-hashes":
            require = True
        elif named(line):
            (pins if constraint else hashed if hashes else plain).append(" ".join([line, *hashes]))
        else:
            # Never the whole line: an address can hold a password.
            what = "a requirement naming a file or address"
            if line.startswith("-"):
                what = re.split(r"[= ]", line)[0] if line.startswith("--") else line[:2]
            if source := SOURCE.match(line):
                closed = what = source[0]
            print(f"left out of the online install: {path.name} line {number}: {what}", file=sys.stderr)
            edit = EDITABLE.match(line)
            # Without the options after it, and the quotes pip would take off as a shell does.
            target = re.split(r"\s+--", line[edit.end() :] if edit else line)[0]
            target = re.sub(r"^([\"'])(.*?)\1", r"\2", target)
            target, url = re.subn(r"^file:(?!//)", "", target)
            here = None if constraint else LOCAL.fullmatch(target)
            # After -e or file: a bare name is a folder. On its own it is a package from the index.
            if here and (edit or url or here[1].startswith(".") or "/" in here[1]):
                # pip reads such a path from the folder it runs in, not from the file's.
                project(here[1], (here[2] or "").split(","), f"{path.name} line {number}")


def from_index(rows):
    # Without the local projects: the index may have a stranger's package of that name, or none and fail the install.
    kept = []
    for dep in rows:  # it grows while the extras of a project are followed
        name, extras = re.match(r"([\w.-]+)\s*(?:\[([\w., -]*)\])?", dep).groups()
        if norm(name) not in projects:
            kept.append(dep)
            continue
        try:
            projects[norm(name)]((extras or "").split(","))
        except BROKEN:
            print(f"foreman setup: an extra of the local project {name} cannot be read", file=sys.stderr)
    return kept


# The other files are read only for the names of the local projects in them.
for path in sorted(Path().glob("requirements*.txt")):
    with contextlib.redirect_stderr(io.StringIO()):
        walk(path, False)
for rows in (plain, hashed, pins, indexes, local, build, seen):
    rows.clear()
require, closed = False, None
walk(Path(sys.argv[1]), False)
plain, build = from_index(plain), from_index(build)
local = from_index(local)
if require:
    plain, hashed = [], hashed + plain
# After the above: a project's own dependencies carry no hashes.
plain += [dep for dep in dict.fromkeys(local) if dep not in plain]
build = list(dict.fromkeys(build))
if closed:
    plain, hashed, build = [], [], []
    why = f"{closed} in {sys.argv[1]} cannot be used as it is written"
    print(f"foreman setup: {why}, so nothing from that file is installed online", file=sys.stderr)
for name, rows in (("build", build), ("wheels", plain), ("hashed", hashed), ("constraints", pins)):
    head = indexes if rows and name != "constraints" else []
    Path(sys.argv[2], name + ".txt").write_text("".join(row + "\n" for row in head + rows))
"""
PIP_WHEELS = (
    '"$TMPDIR/venv/bin/pip" install -q --only-binary :all: -c "$TMPDIR/constraints.txt"'
)
PIP_ONLINE = (
    'python3 -m venv "$TMPDIR/venv" && { "$TMPDIR/venv/bin/pip" install -q --only-binary :all: '
    "setuptools wheel hatchling editables || true; for f in requirements*.txt; do "
    f'python3 -I -c {shlex.quote(PIP_FILTER)} "$f" "$TMPDIR" || continue; '
    # First and on their own, so that a clash with the project's own packages costs neither.
    '[ ! -s "$TMPDIR/build.txt" ] || "$TMPDIR/venv/bin/pip" install -q --only-binary :all: '
    '-r "$TMPDIR/build.txt" || true; '
    # Apart, because one hash in an install makes pip demand one for everything in it.
    f'[ ! -s "$TMPDIR/hashed.txt" ] || {PIP_WHEELS} --require-hashes -r "$TMPDIR/hashed.txt" || true; '
    f'[ ! -s "$TMPDIR/wheels.txt" ] || {PIP_WHEELS} -r "$TMPDIR/wheels.txt" || true; done; }}'
)
PIP_OFFLINE = (
    'for f in requirements*.txt; do "$TMPDIR/venv/bin/pip" install -q --no-index --no-build-isolation '
    # A failure here does not stop the run, so it is said, for on_verify to pass on.
    '-r "$f" || echo "foreman setup: the offline install of $f failed"; done'
)
# Downloads Rust packages without building any. Run from outside the checkout, because cargo and rustup would
# otherwise read settings there that can name programs to run.
CARGO_ONLINE = 'at="$PWD"; cd "$TMPDIR" && cargo fetch --locked --manifest-path "$at"/{manifest} || true'
BROKE = "the default branch broke after a merge"
# Changed files of these kinds may be binary. Any other binary file goes back to the builder.
BINARY_NAMES = tuple(
    ".png .jpg .jpeg .gif .webp .avif .bmp .ico .icns .pdf .woff .woff2 .ttf .otf .eot .zip .gz .tgz .bz2 .xz .7z "
    ".jar .wasm .mp3 .mp4 .mov .webm .wav .ogg .sqlite .db .bin .npy .npz .parquet .xlsx .docx .pptx".split()
)
REOPENED = "the issue was reopened"
AGAIN = (3600, 21600, 86400)  # waits before a parked job is tried again by itself
MAX_REDO = 2  # times that work which broke the default branch is built again
FIRST_REVIEW = "This is the first review. It covers the whole change."
CAN_READ = "You can read the repository in the current folder at the reviewed commit."
SEES_ONLY = (
    "You cannot open the repository or run anything. You see only what is in this message: the diff and, below it, "
    "the full text of some files at the reviewed commit. Never say or imply that you checked anything else. Where a "
    "finding would depend on code you cannot see, leave it out or say what you could not check in the summary."
)
ASKED = "an earlier question to you is still open on this issue"
BUSY = "another bot may still be working on this"
BEHIND_PARKED = ", which is parked"
# Labels that keep Foreman off an issue. bot:no-code marks steps only the owner can take.
HANDS_OFF = {"bot:stop", "bot:no-code", "wontfix", "question"}
OLD_BOT = {
    "bot:skip",
    "bot:queued",
    "bot:planned",
    "bot:approved",
    "bot:in-progress",
}


def atomic(method):
    """Everything a method writes happens together, so a crash cannot leave half of it."""

    @functools.wraps(method)
    def run(self, *args, **kw):
        with self.s.tx():
            return method(self, *args, **kw)

    return run


class Engine:
    def __init__(self, store, gh, cfg, clock=time.time):
        self.s, self.gh, self.cfg, self.clock = store, gh, cfg, clock
        self.home = Path(cfg["home"])
        runs = (d.name for d in self.home.glob("runs/*"))
        store.last_run = max((int(n) for n in runs if n.isdecimal()), default=0)
        self.host = socket.gethostname().split(".")[0]
        self.streams = {}
        self.stuck = set()  # folders that could not be deleted
        self.offsets = {}
        self.poll_at = {}
        self.repos = {}
        self.snap = None
        self.spike = None
        self.owner = False
        self.noted = {}  # what the last marker checks found
        self.unsure = (
            False  # the marker could not be read, and an earlier answer still counts
        )
        self.leaving = ""  # why this Mac has to stop its workers, until it has
        self.machine = marker.machine(cfg)
        budgets.seed(store, cfg)
        gh.beat = self.beat  # git calls report progress through it

    # ---------- the loop ----------

    def tick(self):
        s = self.s
        self.after_gap()
        steps = (
            self.commands,
            self.apply_pending,
            self.sync,
            self.watch_attempts,
            self.wake,
            self.advance,
            self.limits,
            self.tidy,
            self.leftovers,
            self.revisit,
            self.start_work,
        )
        watching = (self.commands, self.sync)
        for step in steps:
            # Asked before each step: a tick can last longer than the wait of a Mac that takes over.
            if step not in watching and not self.owns():
                continue
            try:
                step()
            except GitHubError as e:
                self.gh_error(step.__name__, e)
            except (
                GitError,
                OSError,
                subprocess.SubprocessError,
                ValueError,
                KeyError,
                BadMove,
            ) as e:
                s.event(
                    "step_error",
                    step=step.__name__,
                    error=f"{type(e).__name__}: {e}"[:500],
                )
            except sqlite3.OperationalError:
                raise  # the database is the problem, so the round ends
            except Exception as e:  # the later steps still run
                s.event(
                    "step_error",
                    step=step.__name__,
                    error=f"{type(e).__name__}: {e}"[:500],
                )
            self.beat()

    def owns(self):
        return marker.owns(self)

    def hold(self):
        """Called right before a push, a merge or a new worker: stop if another Mac took over meanwhile."""
        if self.unsure:
            self.poll_at.pop("marker", None)
        if not self.owns() or self.unsure:
            raise GitHubError("it is not certain that this Mac holds the owner marker")

    def beat(self):
        """Tell the watcher the loop is moving, without waiting for the tick to end."""
        self.after_gap()
        self.s.meta("last_tick", self.s.now())
        # A copy outside the database: the watcher cannot see the line above while a transaction is open.
        with contextlib.suppress(OSError):
            new = self.home / "state" / "beat.new"
            new.write_text(str(self.s.now()))
            os.replace(new, new.with_name("beat"))

    def gh_error(self, where, e):
        if getattr(e, "secret", None):
            self.s.event("security", what=f"outgoing text contains {e.secret}")
        self.s.event("github_error", where=where, error=str(e)[:300], status=e.status)
        self.s.meta("github_error", f"{self.s.now()} {e}"[:300])
        if e.retry_at:
            self.s.meta("github_pause", int(e.retry_at))

    def gh_ok(self):
        return self.s.now() >= int(self.s.meta("github_pause") or 0)

    def after_gap(self):
        """After sleep or downtime, give live work its time back before any limit is checked."""
        s, now = self.s, self.s.now()
        gap = now - int(s.meta("last_tick") or now)
        if gap <= 300:
            return
        with s.tx():
            s.db.execute(
                "UPDATE attempt SET lease_until=lease_until+?, last_event_at=last_event_at+?, "
                "started_at=started_at+CASE WHEN state='starting' THEN ? ELSE 0 END WHERE state IN ('starting','running')",
                (gap, gap, gap),
            )
            s.db.execute(
                f"UPDATE job SET state_since=state_since+? WHERE state IN ({','.join('?' * len(WORK))})",
                (gap, *WORK),
            )
            s.meta("last_tick", now)

    def due(self, key, seconds):
        if self.clock() < self.poll_at.get(key, 0):
            return False
        self.poll_at[key] = self.clock() + seconds
        return True

    def repo(self, job):
        name = job["full_name"]
        repo, moved = self.repos.get(name), self.s.meta(f"refetch:{name}")
        if not repo or moved or repo.default != job["default_branch"]:
            repo = Repo(self.cfg, self.gh, name, job["default_branch"])
            # After a rename the mirror lacks the new branch, or is missing under the new name. A fetch that fails
            # leaves nothing behind here, so the next call tries again.
            # One left by the last repository of this name has a branch, but the wrong one.
            if moved or not repo.has(repo.default):
                repo.fetch()
                self.s.db.execute("DELETE FROM meta WHERE k=?", (f"refetch:{name}",))
            self.repos[name] = repo
        return repo

    def high_risk(self, name):
        return self.repo_cfg(name).get("risk") == "high"

    def repo_cfg(self, name):
        return self.cfg["repos"].get(self.cfg_entry(name), {})

    def cfg_entry(self, name):
        """The name of the entry under repos in config.json that applies to a repository, or None."""
        repos, s = self.cfg["repos"], self.s
        # A renamed repository keeps its old entry until config.json gets one for the new name. An entry that another
        # repository of that name left behind does not count until the owner changes it.
        old = s.meta(f"cfg:{name}")
        left = name in repos and s.meta(f"cfg-left:{name}") == as_text(repos[name])
        if old in repos and (left or not repos.get(name)):
            return old
        return None if left else name

    # ---------- commands from the CLI, web page and chat ----------

    def commands(self):
        from . import inbox

        inbox.drain(self)

    # ---------- GitHub to jobs ----------

    def sync(self):
        """Returns the repositories that could not be read, as {name: error}."""
        if not self.gh_ok() or not self.due("sync", self.cfg["sync_seconds"]):
            return {}
        snap = self.snap = self.gh.snapshot()
        s = self.s
        path = self.home / "state" / "snapshot.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        slim = [
            {
                **r,
                "issues": [
                    {
                        k: i[k]
                        for k in ("number", "title", "labels", "created", "author")
                    }
                    for i in r["issues"]
                ],
                "prs": [
                    {
                        k: p[k]
                        for k in (
                            "number",
                            "title",
                            "labels",
                            "created",
                            "updated",
                            "author",
                            "ci",
                            "draft",
                            "branch",
                            "sha",
                        )
                    }
                    for p in r["prs"]
                ],
            }
            for r in snap["repos"]
        ]
        tmp.write_text(
            json.dumps(
                {"at": s.now(), "remaining": snap.get("remaining"), "repos": slim}
            )
        )
        tmp.replace(path)
        with s.tx():
            # All of them first: a new repository may already have the old name of a renamed one.
            self.renamed(
                {r["id"]: r["full_name"] for r in snap["repos"] if r.get("id")}
            )
        failed = {}
        for r in snap["repos"]:
            name = r["full_name"]
            closed, error = self.sync_step(name, self.sync_repo, r)
            # Each on its own: ending one stops its worker, which a later failure could not undo.
            for jid in closed or ():
                _, x = self.sync_step(name, self.issue_closed, s.job(jid))
                error = error or x
            self.unread(name, error)
            if error:
                failed[name] = error
        s.meta("last_sync", s.now())
        if not any(isinstance(x, GitHubError) for x in failed.values()):
            s.meta("github_error", "")
        self.compare(snap)
        return failed

    def sync_step(self, name, step, arg):
        """(result, error) of one step in its own transaction, so that a failure stops nothing else."""
        try:
            with self.s.tx():
                return step(arg), None
        except sqlite3.OperationalError:
            raise
        except GitHubError as x:
            if x.retry_at:
                raise
            self.gh_error("sync", x)
            return None, x
        except Exception as x:
            why = f"{type(x).__name__}: {x}"[:500]
            self.s.event("step_error", step="sync", repo=name, error=why)
            return None, x

    def unread(self, name, error):
        """Tell the owner once when one repository has failed for an hour. The others keep last_sync fresh, so the
        watcher does not see it."""
        s, key = self.s, f"unread:{name}"
        if not error:
            s.db.execute("DELETE FROM meta WHERE k=?", (key,))
            return
        first = int(s.meta(key) or s.now())
        s.meta(key, first)
        if s.now() - first >= 3600:
            why = f"{type(error).__name__}: {error}"[:300]
            s.send(
                f"unread-{name}-{first}",
                "notify",
                text=f"Reading {name} has failed for an hour, so I may miss its new, closed or labeled issues. {why}",
            )

    def sync_repo(self, r):
        """Returns the unfinished jobs whose issue was closed."""
        s = self.s
        risk = self.repo_cfg(r["full_name"]).get("risk", "normal")
        s.db.execute(
            "INSERT INTO repo(full_name,default_branch,risk,max_active) VALUES(?,?,?,?) ON CONFLICT(full_name) "
            "DO UPDATE SET default_branch=excluded.default_branch, risk=excluded.risk",
            (r["full_name"], r["default_branch"], risk, self.cfg["repo_max_active"]),
        )
        repo = s.one("SELECT * FROM repo WHERE full_name=?", r["full_name"])
        s.update(
            "repo",
            repo["id"],
            main_sha=r["main_sha"],
            main_ci=r["main_ci"],
            synced_at=s.now(),
        )
        if r["main_ci"] == "success":
            s.db.execute("DELETE FROM meta WHERE k=?", (f"red:{r['full_name']}",))
        # When Foreman first read this repository as its own, for the handoff from the old pipelines.
        key, owned = f"owned_at:{r['full_name']}", None
        if repo["enabled"]:
            owned = int(s.meta(key) or s.now())
            s.meta(key, owned)
        else:
            s.db.execute("DELETE FROM meta WHERE k=?", (key,))
        seen = set()
        trusted = {self.cfg["owner"], *self.cfg["trusted_openers"]}
        for i in r["issues"]:
            seen.add(i["number"])
            job = s.one(
                "SELECT * FROM job WHERE repo_id=? AND issue_number=?",
                repo["id"],
                i["number"],
            )
            labels = set(i["labels"])
            if labels & HANDS_OFF:
                if job:
                    self.drop(job, labels & HANDS_OFF)
                goal = s.val(
                    "SELECT id FROM goal WHERE repo_id=? AND source=? AND state NOT IN ('done','parked')",
                    repo["id"],
                    f"issue:{i['number']}",
                )
                if goal:
                    why = f"labeled {', '.join(sorted(labels & HANDS_OFF))} on GitHub"
                    goals.stop(self, goal, why)
                continue
            if i["author"] not in trusted:
                continue
            if "build:goal" in labels:
                if job:  # synced before the label: the planner takes it over
                    self.drop(job, {"build:goal"})
                goals.from_issue(self, repo, i)
                # Keeps the old pipeline from building the goal as one issue.
                if repo["enabled"]:
                    s.send(
                        f"claim-goal-{repo['id']}-{i['number']}",
                        "claim",
                        repo=repo["full_name"],
                        number=i["number"],
                    )
                continue
            if job:
                if job["state"] == "done":
                    self.reopened(s.job(job["id"]), i)
                if job["state"] in ("ready", "waiting", "parked"):
                    s.update("job", job["id"], **as_written(job, i))
                self.take(job["id"], repo, i, r, owned)
                continue
            jid = s.insert(
                "job",
                repo_id=repo["id"],
                issue_number=i["number"],
                title=policy.readable(i["title"]),
                body=policy.readable(i["body"]),
                risk="normal",
                state="ready",
                state_since=s.now(),
                priority=30
                if labels & {"security", "high", "severity:high", "P0", "P1"}
                else repo["priority"],
            )
            s.event("job_new", jid, issue=i["number"])
            self.take(jid, repo, i, r, owned)
        if r["issue_count"] > len(r["issues"]):
            return []
        # Seen closed: if one of these shows up again, someone reopened it.
        for job in s.all(
            "SELECT id, issue_number FROM job WHERE repo_id=? AND issue_number IS NOT NULL AND state='done'",
            repo["id"],
        ):
            if job["issue_number"] not in seen:
                s.set_ctx(job["id"], closed=True)
        left = s.all(
            "SELECT id, issue_number FROM job WHERE repo_id=? AND issue_number IS NOT NULL AND state!='done'",
            repo["id"],
        )
        return [j["id"] for j in left if j["issue_number"] not in seen]

    def renamed(self, now):
        """now is {GitHub id: name}. A renamed repository keeps its row, and so the owner's enable or disable. All of
        them move together, since one may take the name another gives up."""
        s, repos = self.s, self.cfg["repos"]
        moves, said, new = [], {}, []
        # Ids missing from this sync, by the name they had: deleted, archived or renamed out of sight.
        missing = {
            r["v"]: r["k"]
            for r in s.all("SELECT k, v FROM meta WHERE k LIKE 'ghid:%'")
            if r["k"].removeprefix("ghid:") not in {str(gid) for gid in now}
        }
        for gid, name in now.items():
            old = s.meta(f"ghid:{gid}")
            if old and old != name:
                moves.append((old, name))
                said[old] = f"{old} is now called {name}."
            elif not old:
                new.append(name)
            elif (
                name in missing
            ):  # the row is this one's, so the other may not come back for it
                s.db.execute("DELETE FROM meta WHERE k=?", (missing[name],))
            s.meta(f"ghid:{gid}", name)
        left = {old for old, _ in moves}
        used = {r["full_name"] for r in s.all("SELECT full_name FROM repo")}
        for old, name in [*moves, *((None, name) for name in new if name in missing)]:
            row = s.val("SELECT id FROM repo WHERE full_name=?", name)
            if row and name not in left:
                # GitHub gave the name away, so this row's own repository is gone, or missing from this sync.
                aside = f"{name}.gone{row}"
                moves.append((name, aside))
                if name in missing:
                    s.meta(missing[name], aside)
                if old:
                    said[old] += (
                        f" Another repository had that name before. Its jobs are now listed under {aside}."
                    )
        self.gh.forget({name for move in moves for name in move})
        kept = {}
        for old, _ in moves:
            notes = [
                (kind, r["k"].removeprefix(f"{kind}:{old}"), r["v"])
                for kind, end in (
                    ("off", ""),
                    ("owned_at", ""),
                    ("red", ""),
                    ("unread", ""),
                    ("dep", "#"),
                    ("dep-skipped", "#"),
                    ("cut", "@"),
                )
                for r in s.all(
                    "SELECT k, v FROM meta WHERE k=? OR (?!='' AND substr(k,1,length(?))=?)",
                    f"{kind}:{old}",
                    end,
                    *[f"{kind}:{old}{end}"] * 2,
                )
            ]
            kept[old] = (notes, self.cfg_entry(old))
            self.move_name(old, f"moving:{old}")
            for k in (
                f"cfg:{old}",
                f"cfg-left:{old}",
                *(f"{kind}:{old}{rest}" for kind, rest, _ in notes),
            ):
                s.db.execute("DELETE FROM meta WHERE k=?", (k,))
        for name in new:
            if name in kept:
                text = (
                    f"{name} is a new repository under a name another one had. The jobs of that one are now listed "
                    f"under {dict(moves)[name]}. The new one starts turned off. To turn it on: foreman enable {name}"
                )
                if name in repos:
                    s.meta(f"cfg-left:{name}", as_text(repos[name]))
                    text += (
                        f" The settings under repos.{name} in config.json were for the other one, so they do not "
                        "apply until you change them."
                    )
                s.meta(f"refetch:{name}", 1)
                s.send(f"replaced-{name}-{s.now()}", "notify", text=text)
        for old, name in moves:
            notes, entry = kept[old]
            s.meta(f"refetch:{name}", 1)
            self.move_name(f"moving:{old}", name)
            for kind, rest, v in notes:
                s.meta(f"{kind}:{name}{rest}", v)
            more = ""
            if entry in repos and entry != name:
                more = f" The settings under repos.{entry} in config.json still apply."
                if name not in repos:
                    s.meta(f"cfg:{name}", entry)
                    more += f" They stop if you remove that entry before adding repos.{name}."
                elif name in used:
                    s.meta(f"cfg:{name}", entry)
                    s.meta(f"cfg-left:{name}", as_text(repos[name]))
                    more += (
                        f" Those under repos.{name} were for the repository that had the name before, so they do not "
                        "apply until you change them."
                    )
                else:  # added ahead of the rename
                    more = ""
            elif entry != name and name in repos and name in used:
                s.meta(f"cfg-left:{name}", as_text(repos[name]))
                more = (
                    f" The settings under repos.{name} in config.json were for the repository that had the name "
                    "before, so they do not apply until you change them."
                )
            if old in said:
                s.send(f"renamed-{old}-{s.now()}", "notify", text=said[old] + more)

    def move_name(self, old, new):
        """The row of a repository, and the writes to GitHub that still wait."""
        s = self.s
        s.db.execute("UPDATE repo SET full_name=? WHERE full_name=?", (new, old))
        s.db.execute(
            "UPDATE outbox SET payload_json=json_set(payload_json,'$.repo',?) "
            "WHERE confirmed_at IS NULL AND json_extract(payload_json,'$.repo')=?",
            (new, old),
        )

    def issue_closed(self, job):
        """The issue of an unfinished job was closed, so its work stops."""
        s, jid, pr = self.s, job["id"], None
        if job["pr_number"]:
            try:
                pr = self.gh.pr(job["full_name"], job["pr_number"])
            except GitHubError as x:
                # Gone, as when the repository was deleted and made again. It would fail at every sync.
                if x.status != 404:
                    raise
        # First, whether the job's own merge closed the issue or a person did.
        goals.kill_attempts(self, "job_id", jid, "the issue was closed on GitHub")
        goals.drop_split(self, jid, "its issue was closed")
        s.db.execute(
            "UPDATE decision SET answer='closed elsewhere', decided_by='github', answered_at=? "
            "WHERE job_id=? AND answer IS NULL",
            (s.now(), jid),
        )
        s.set_ctx(jid, pending=None)
        if pr and pr.get("merged"):
            self.merged(job, pr.get("merge_commit_sha"))
            return
        s.set_ctx(jid, closed=True)
        s.move(jid, "done", "the issue was closed on GitHub")
        if pr and pr["state"] == "open":
            s.send(
                f"closed-{jid}-{job['pr_number']}",
                "notify",
                text=f"I stopped {short(job)} because its issue was closed. PR #{job['pr_number']} is still open.",
            )

    def key(self, job, name):
        """An outbox key. A reopened job sends its messages again, so each round has its own."""
        again = job["ctx"].get("round")
        return f"{name}-{job['id']}" + (f"-{again}" if again else "")

    def reopened(self, job, issue):
        """An open issue whose job is finished. Start over if it was closed in between, else tell the owner."""
        s, jid = self.s, job["id"]
        if not job["ctx"].get("closed"):
            # GitHub closes a merged issue at once; one still open an hour later was not closed, or not for long.
            if s.now() - job["state_since"] > 3600:
                s.send(
                    f"still-open-{jid}-{job['state_since']}",
                    "notify",
                    text=f"{job['full_name']} #{job['issue_number']} is still open although its job is finished. "
                    "Close it, or close and reopen it to have it built again.",
                )
            return
        # The revert check needs what the reset below forgets.
        key = f"revert:{jid}"
        try:
            self.check_revert(job)
        except (GitError, GitHubError, OSError, subprocess.SubprocessError) as x:
            if getattr(x, "retry_at", None):
                raise
            # Tried again at each sync for an hour. It must not hold up the rest of the repository.
            first = int(s.meta(key) or s.now())
            s.meta(key, first)
            s.event("step_error", jid, step="check_revert", error=str(x)[:400])
            if s.now() - first < 3600:
                return
            s.send(
                f"{key}-{first}",
                "notify",
                text=f"{short(job)} was reopened. A rule let its PR #{job['pr_number']} merge, and I could not check "
                f"whether that was reverted: {str(x)[:200]} If it was, turn the rule off.",
            )
        s.db.execute("DELETE FROM meta WHERE k=?", (key,))
        goals.kill_attempts(self, "job_id", jid, "the issue was reopened")
        self.withdraw(jid)
        note = "This issue was closed and then reopened, so the earlier work was not enough."
        s.move(jid, "ready", REOPENED)
        s.update(
            "job",
            jid,
            **as_written(job, issue),
            risk="normal",
            fix_rounds=0,
            pr_number=None,
            head_sha=None,
            # A new name, so nothing left over from the first round can collide with it.
            branch=f"foreman/{job['issue_number']}-again-{s.now()}",
            base_sha=None,
            acceptance_json="[]",
            files_json="[]",
            ctx_json=json.dumps(
                {"notes": note, "round": job["ctx"].get("round", 0) + 1}
            ),
        )
        self.drop_folders(jid)

    def drop(self, job, labels):
        """Someone labeled an issue as not for Foreman after its job was made."""
        s, why = self.s, f"labeled {', '.join(sorted(labels))} on GitHub"
        if job["state"] in ("parked", "done"):
            return
        started = s.val(
            "SELECT 1 FROM attempt WHERE job_id=? UNION SELECT 1 FROM decision WHERE job_id=? "
            "UNION SELECT 1 FROM job_dep WHERE ? IN (job_id, needs_job_id)",
            job["id"],
            job["id"],
            job["id"],
        )
        # A part of a plan still being filed has no job_dep rows yet, but others may need it.
        if started or s.job(job["id"])["ctx"].get("held"):
            goals.kill_job(self, job["id"], why)
        else:  # taking the label off makes a new job
            s.db.execute("DELETE FROM job WHERE id=?", (job["id"],))
            s.event("job_dropped", job["id"], issue=job["issue_number"], why=why)

    def take(self, job_id, repo, issue, r, owned):
        sql = "SELECT * FROM job WHERE id=?"
        if owned is not None and self.hand_off(self.s.job(job_id), repo, issue, owned):
            return
        self.other_owner(self.s.one(sql, job_id), repo, issue, r)

    def hand_off(self, job, repo, issue, owned):
        """Claim an issue from the old pipelines. True while it still has to wait for them or for the owner."""
        s, now, labels = self.s, self.s.now(), set(issue["labels"])
        if job["state"] == "done":
            return False
        hold = None
        if labels & {"bot:needs-kenny", "bot:needs-info"}:
            hold = (ASKED, now + 3600)
        elif (
            not job["goal_id"]
            and "foreman" not in labels
            and labels & OLD_BOT
            and now < owned + 4 * 3600
        ):
            hold = (BUSY, owned + 4 * 3600)
        waiting = job["state"] == "waiting"
        if hold:
            why, wake = hold
            # Only work that has not started is held. The wake time moves with each sync, so it never flaps.
            if job["state"] == "ready":
                s.move(job["id"], "waiting", why, wake_at=wake)
            elif waiting and job["ctx"].get("resume_state", "ready") == "ready":
                s.update("job", job["id"], wait_reason=why, wake_at=wake)
            return True
        if waiting and job["wait_reason"] in (ASKED, BUSY):
            s.move(job["id"], "ready", "the reason to wait is gone")
        s.send(
            self.key(s.job(job["id"]), "claim"),
            "claim",
            repo=repo["full_name"],
            number=issue["number"],
        )
        return False

    def other_owner(self, job, repo, issue, r):
        """Leave work alone that another bot or a person already has in a pull request."""
        rx = re.compile(
            rf"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#{issue['number']}\b",
            re.I,
        )
        other = next(
            (
                p
                for p in r["prs"]
                if not p["branch"].startswith("foreman/")
                and (
                    rx.search(p["body"])
                    or re.match(rf"(?:ops|bot)/{issue['number']}-", p["branch"])
                )
            ),
            None,
        )
        s = self.s
        if other and job["state"] in ("ready", "waiting"):
            why = f"PR #{other['number']} by {other['author']} already covers this"
            if job["state"] == "ready":
                s.move(job["id"], "waiting", why, wake_at=s.now() + 3600)
            else:
                s.update("job", job["id"], wake_at=s.now() + 3600, wait_reason=why)
        elif (
            job["state"] == "waiting"
            and "already covers this" in (job["wait_reason"] or "")
            and not other
        ):
            s.move(job["id"], "ready", "the other pull request is gone")

    def compare(self, snap):
        """Hourly check that the database agrees with GitHub. The shadow gate reads these events."""
        if not self.due("compare", 3600):
            return
        s, bad = self.s, []
        trusted = {self.cfg["owner"], *self.cfg["trusted_openers"]}
        skip = HANDS_OFF | {"build:goal"}
        for r in snap["repos"]:
            want = {
                i["number"]
                for i in r["issues"]
                if i["author"] in trusted and not skip & set(i["labels"])
            }
            have = {
                j["issue_number"]
                for j in s.all(
                    "SELECT issue_number FROM job JOIN repo ON repo.id=repo_id WHERE full_name=? AND state!='done' "
                    "AND issue_number IS NOT NULL",
                    r["full_name"],
                )
            }
            done = {
                j["issue_number"]
                for j in s.all(
                    "SELECT issue_number FROM job JOIN repo ON repo.id=repo_id WHERE "
                    "full_name=? AND state='done'",
                    r["full_name"],
                )
            }
            missing = want - have - done
            extra = (
                have - {i["number"] for i in r["issues"]}
                if r["issue_count"] <= len(r["issues"])
                else set()
            )
            if missing or extra:
                bad.append(
                    {
                        "repo": r["full_name"],
                        "missing": sorted(missing),
                        "extra": sorted(extra),
                    }
                )
        s.event("compare", ok=not bad, repos=len(snap["repos"]), differences=bad[:10])

    # ---------- attempts ----------

    def run_dir(self, attempt_id):
        return self.home / "runs" / str(attempt_id)

    def work_dir(self, job_id):
        return self.home / "work" / f"job-{job_id}"

    def job_cache(self, job_id):
        return self.home / "cache" / "jobs" / str(job_id)

    def verify_cache(self, job_id):
        """Apart from the builder's cache and from other jobs', so that neither can plant what the tests run."""
        return self.home / "cache" / "verify" / str(job_id)

    def drop_checks(self, job_id):
        self.remove(self.home.glob(f"work/check-{job_id}-*"))

    def remove(self, folders):
        """Delete job folders, test clones and caches, after what still runs in those under work: once a folder is
        gone, nothing says who was in it. One that cannot be deleted is recorded once and then left alone until the
        daemon starts again."""
        found = {}
        for d in folders:
            with contextlib.suppress(FileNotFoundError):
                # By inode too: a new folder under the same name is not the one that stayed.
                key = (d, os.lstat(d).st_ino)
                if key not in self.stuck:
                    found[d] = key
        running = {d.name for d in found if d.parent == self.home / "work"}
        try:
            if running:
                self.kill_orphans(running.__contains__)
        except (OSError, subprocess.SubprocessError) as e:
            # Not known who is in them, so they stay for a later tick.
            self.s.event("step_error", step="remove", error=f"{type(e).__name__}: {e}")
            found = {d: k for d, k in found.items() if d.name not in running}
        for d, key in found.items():
            if not remove_tree(d):
                self.stuck.add(key)
                n = re.match(r"(?:job-|check-)?(\d+)", d.name)
                job = n and self.s.val("SELECT id FROM job WHERE id=?", int(n[1]))
                self.s.event("stuck_folder", job, folder=str(d.relative_to(self.home)))

    def kill_orphans(self, doomed):
        """Kill the detached processes in the folders under work whose name doomed() accepts.

        Raises when they cannot be looked up: the caller must not go on as if there were none."""
        dead = {}
        # Again after a kill: what a detached server had started is an orphan only once the server is gone.
        for _ in range(3):
            found = {
                pid: where
                for pid, where in workers.orphans(self.home / "work").items()
                if pid not in dead and doomed(where)
            }
            if not found:
                break
            for pid in found:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
            dead |= found
        if dead:
            self.s.event(
                "leftovers", killed=len(dead), folders=sorted(set(dead.values()))
            )

    def drop_folders(self, job_id):
        checks = self.home.glob(f"work/check-{job_id}-*")
        own = (self.work_dir, self.job_cache, self.verify_cache)
        self.remove([*checks, *(d(job_id) for d in own)])

    def tidy(self):
        """Remove a test clone once its run is over, and everything a finished job left, however either ended."""
        live = self.s.all(
            "SELECT job_id, role FROM attempt WHERE state IN ('starting','running')"
        )
        testing = {a["job_id"] for a in live if a["role"] == "verify"}
        done = {r["id"] for r in self.s.all("SELECT id FROM job WHERE state='done'")}
        done -= {a["job_id"] for a in live}
        folders = [
            d
            for d in self.home.glob("work/check-*")
            if int(d.name.split("-")[1]) not in testing
        ]
        if not testing:
            # The caches that all tests of a repository shared, before each job had its own.
            folders += self.home.glob("cache/*__*")
        for pattern in ("work/job-*", "cache/jobs/*", "cache/verify/*"):
            for d in self.home.glob(pattern):
                n = d.name.removeprefix("job-")
                if n.isdecimal() and int(n) in done:
                    folders.append(d)
        self.remove(folders)

    def launch(
        self,
        role,
        provider,
        prompt,
        cwd,
        job=None,
        goal=None,
        session=None,
        resume=False,
        risk="normal",
        fresh=False,
        cap=None,
        local=None,
    ):
        """Start one attempt. The row exists before the process, so a crash here can't lose a worker."""
        self.hold()
        s = self.s
        model = (
            "local"
            if local
            else workers.model_for(self.cfg, provider, role, risk, fresh)
        )
        aid, fence = s.start_attempt(
            role,
            provider,
            model,
            self.host,
            self.cfg["role_timeout"][role],
            job_id=job["id"] if job else None,
            goal_id=goal["id"] if goal else None,
        )
        rd = self.run_dir(aid)
        cache = None
        if job and role == "builder":
            # One per job: what one job's builder leaves here never reaches another's.
            cache = workers.own_folder(self.job_cache(job["id"]))
        env = workers.clean_env(self.cfg, workers.cache_env(cache) if cache else None)
        if local:
            cmd = local(rd)
        elif provider == budgets.API:
            cmd = self.api_worker(aid, role, model, rd, prompt)
        elif provider == "claude":
            session = session or workers.new_session()
            cmd = workers.claude_cmd(self.cfg, role, model, session, resume, cwd, cache)
        else:
            cmd = workers.codex_cmd(
                self.cfg,
                role,
                model,
                rd,
                session,
                resume and session,
                high=risk == "high",
                cache=cache,
            )
        # Before the process exists, so a worker found again after a crash still has its cap.
        s.meta(f"cap:{aid}", cap or self.cfg["token_cap"].get(role, 0))
        try:
            p = workers.spawn(cmd, cwd, rd, prompt, env)
        except OSError as e:
            if provider == budgets.API:
                budgets.release(s, aid)
            with s.tx():
                if s.finish_attempt(
                    aid, fence, "failed", "start", {"error": str(e)[:300]}
                ):
                    self.failed(
                        s.one("SELECT * FROM attempt WHERE id=?", aid), "start", e
                    )
            return None
        s.update("attempt", aid, pid=p.pid, log_path=str(rd))
        if job and role == "builder":
            # The session is saved once the worker reports it; one named here may never come to exist.
            if job["ctx"].get("provider") != provider:
                s.set_ctx(job["id"], session=None)
            s.set_ctx(job["id"], provider=provider)
        return aid

    def api_worker(self, aid, role, model, rd, prompt):
        """Count the call's worst case against the cap, then say what to send. No key goes through here."""
        budgets.reserve(self.s, self.cfg, aid, prompt)
        api = self.cfg["providers"][budgets.API]
        rd.mkdir(parents=True, exist_ok=True)
        spec = {
            "model": model,
            "effort": api["effort"],
            "max_output_tokens": budgets.max_output(self.cfg),
            "timeout": api["timeout"],
            "schema": str(workers.schema(role)),
        }
        (rd / "api.json").write_text(json.dumps(spec))
        return workers.api_cmd(rd / "api.json")

    def api_review(self, job, repo, fields, diff):
        """The whole input for a review by a model that cannot open the repository, or None to use another one."""
        head = job["ctx"]["head"]
        limit = self.cfg["providers"][budgets.API]["max_input_chars"]
        files, left = {}, []

        def build():
            parts = [
                prompts.render(
                    "reviewer",
                    **fields,
                    access=SEES_ONLY,
                    diff=prompts.fence("diff", diff),
                ),
                "Full text of files at the reviewed commit follows.",
                *files.values(),
            ]
            if left:
                parts.append(
                    "These files were left out, for size or because they are not text. You have not seen them in "
                    "full:\n" + prompts.fence("left out", "\n".join(left))
                )
            return "\n\n".join(parts)

        text = build()
        # A diff that is too large on its own needs no files gathered.
        room = limit - len(text.encode())
        if room >= 0:
            # Every file at the commit with its size. A path not listed does not exist there, so any failure to
            # read one that is listed raises and sends the review to another model.
            stored = {}
            for entry in repo.m("ls-tree", "-r", "-l", "-z", head).split("\0"):
                if entry:
                    info, path = entry.split("\t", 1)
                    _, kind, _, size = info.split()
                    if kind == "blob":
                        stored[path] = int(size)
            paths = [p for p, _ in repo.changed(repo.default, head)]
            wanted = [
                p
                for p in dict.fromkeys(["AGENTS.md", "CLAUDE.md", *paths])
                if p in stored
            ]
            load = set()
            # Smallest first, so the largest are the ones left out, and those are never loaded.
            for path in sorted(wanted, key=stored.get):
                if stored[path] <= room:
                    load.add(path)
                    room -= stored[path]
            for path in wanted:
                content = repo.m("show", f"{head}:{path}") if path in load else None
                if content is None or "\0" in content:
                    left.append(path)
                else:
                    files[path] = prompts.fence("file", f"{path}\n\n{content}")
        sizes = {p: len(t.encode()) for p, t in files.items()}
        text = build()
        while files and len(text.encode()) > limit:
            over = len(text.encode()) - limit
            while files and over > 0:
                path = max(files, key=sizes.get)
                over -= sizes[path]
                del files[path]
                left.append(path)
            text = build()
        # Only the kind of secret is recorded, never the text that matched.
        secret = policy.leaked_secret(text)
        if len(text.encode()) > limit:
            why = "the diff is too large to send"
        elif secret:
            why = f"the text holds what looks like {secret}"
        elif not budgets.room(self.s, self.cfg, text):
            why = "this call could pass the spending cap"
        else:
            return text
        self.s.event("api_skipped", job["id"], why=why)
        return None

    def save_session(self, a, st):
        if a["role"] != "builder" or not a["job_id"] or not st.session:
            return
        ctx = self.s.job(a["job_id"])["ctx"]
        if ctx.get("provider") == a["provider"] and ctx.get("session") != st.session:
            self.s.set_ctx(a["job_id"], session=st.session)

    def read_stream(self, a):
        """Feed only new, complete lines from the run's event file."""
        aid = a["id"]
        st = self.streams.setdefault(
            aid,
            workers.Stream(
                a["provider"] if a["provider"] in ("codex", budgets.API) else "claude"
            ),
        )
        path = self.run_dir(aid) / "events.jsonl"
        # Looked at before reading: a worker that exits during the read must not have its last line cut in two.
        ended = (self.run_dir(aid) / "exit").exists()
        if not path.exists():
            return st, False
        with open(path, "rb") as f:
            f.seek(self.offsets.get(aid, 0))
            chunk = f.read()
        cut = chunk.rfind(b"\n") + 1
        if ended:
            cut = len(chunk)
        if not cut:
            return st, False
        self.offsets[aid] = self.offsets.get(aid, 0) + cut
        text = chunk[:cut].decode(errors="replace")
        if a["provider"] == "local":
            for line in text.splitlines():
                e = workers.parse_json(line) or {}
                st.events += bool(e.get("type"))
                if e.get("type") == "verify_result":
                    st.result = e
        else:
            st.feed(text, self.clock())
            if st.usage is not None:
                budgets.settle(self.s, self.cfg, aid, st.usage)
            elif st.unbilled:
                budgets.release(self.s, aid)
        return st, True

    def watch_attempts(self):
        s, now = self.s, self.s.now()
        for a in s.all(
            "SELECT * FROM attempt WHERE state IN ('starting','running') ORDER BY id"
        ):
            if not self.owns():
                return  # lost while the last result was applied, and owns() stopped the other workers
            try:
                self.watch(a, now)
            except sqlite3.OperationalError:
                raise
            except (GitHubError, GitError, OSError, subprocess.SubprocessError) as e:
                # Passing trouble: looked at again next tick, and the other workers are still watched.
                s.event(
                    "step_error",
                    a["job_id"],
                    a["id"],
                    step="watch",
                    error=str(e)[:400],
                )
            except Exception as e:
                self.give_up(a, e)

    def watch(self, a, now):
        s = self.s
        st, fresh = self.read_stream(a)
        changes = {}
        if fresh:
            changes = {
                "last_event_at": now,
                "input_tokens": st.input,
                "cached_tokens": st.cached,
                "output_tokens": st.output,
            }
        self.save_session(a, st)
        if st.events and a["state"] == "starting":
            changes.update(state="running", first_event_at=now)
        if changes:
            s.update("attempt", a["id"], **changes)
            a.update(changes)
        rd = self.run_dir(a["id"])
        if not a["pid"] and (pid := saved_pid(rd)):
            # Foreman stopped between starting this worker and saving its pid.
            a["pid"] = pid
            s.update("attempt", a["id"], pid=pid)
        if not workers.alive(a["pid"], rd):
            self.read_stream(a)
            self.finished(a, st, rd)
            return
        cap = int(s.meta(f"cap:{a['id']}") or 0)
        quiet = now - (a["last_event_at"] or a["started_at"])
        if (
            a["state"] == "starting"
            and now - a["started_at"] > self.cfg["start_timeout"]
        ):
            self.stop(a, "start", "no event within the start limit")
        elif a["state"] == "running" and quiet > self.cfg["silence_timeout"]:
            self.stop(a, "silent", f"no event for {quiet} s")
        elif now > a["lease_until"]:
            self.stop(a, "timeout", "ran past its time limit")
        elif over := self.too_big(a):
            self.stop(a, "memory", *over)
        elif cap and st.input + st.output > cap:
            self.stop(
                a,
                "budget",
                f"used {st.input + st.output:,} tokens, over its cap of {cap:,}",
            )

    def give_up(self, a, error):
        """A bug or a value nothing can use: this attempt's job or goal stops, and the rest carry on."""
        s = self.s
        why = f"the {a['role']} result could not be used: {type(error).__name__}: {error}"[
            :500
        ]
        s.event("step_error", a["job_id"], a["id"], step="watch", error=why)
        live = a["pid"] and workers.alive(a["pid"], self.run_dir(a["id"]))
        if live:
            workers.kill(a["pid"])
        with s.tx():
            if live:
                budgets.estimate_killed(s, self.cfg, a)
            if not s.finish_attempt(a["id"], a["fence"], "failed", "unknown"):
                return
            if a["role"] == "canary":  # else the next one starts at once
                budgets.open_breaker(s, a["provider"], s.now() + 1800, why)
            elif a["goal_id"]:
                goals.park(self, goals.goal_row(s, a["goal_id"]), why)
            elif a["job_id"]:
                job = s.job(a["job_id"])
                if job["state"] not in ("done", "parked"):
                    self.park(job, why)
            else:
                asked.failure(self, a, "unknown")

    def too_big(self, a):
        """(why, process ids) if a worker has to stop for the memory it and its children hold, or None."""
        limit = self.cfg["worker_max_mb"]
        if not limit or not self.due(f"memory{a['id']}", 10):
            return None
        found = workers.tree(a["pid"])
        if not found:
            if self.due("memory_unknown", 3600):
                self.s.event("memory_unknown", a["job_id"], a["id"])
            return None
        pids, mb = found
        if mb <= limit:
            return None
        return f"used {mb:,} MB of memory, over {limit:,}", pids

    def stop(self, a, cls, why, pids=()):
        """pids are children that may have left the worker's group, so a kill of the group misses them."""
        workers.kill(a["pid"])
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        with self.s.tx():
            budgets.estimate_killed(self.s, self.cfg, a)
            if self.s.finish_attempt(a["id"], a["fence"], "killed", cls, {"why": why}):
                self.failed(a, cls, why)

    def finished(self, a, st, rd):
        code_file = rd / "exit"
        s = self.s
        sweep(a["pid"], rd)
        self.save_session(a, st)
        s.update(
            "attempt",
            a["id"],
            input_tokens=st.input,
            cached_tokens=st.cached,
            output_tokens=st.output,
        )
        if not code_file.exists():
            with s.tx():
                budgets.estimate_killed(s, self.cfg, {**a, "input_tokens": st.input})
                if s.finish_attempt(a["id"], a["fence"], "lost", "lost"):
                    self.failed(a, "lost", "the process disappeared")
            return
        code = int(code_file.read_text().strip() or 1)
        err = (
            (rd / "stderr.txt").read_text(errors="replace")[-4000:]
            if (rd / "stderr.txt").exists()
            else ""
        )
        if a["provider"] == "local":
            state, cls = ("succeeded", None) if st.result else ("failed", "unknown")
        else:
            state, cls = workers.classify(st, code, err)
            if a["provider"] == budgets.API and state == "failed":
                cls = {"key": "auth", "credit": "quota"}.get(st.kind, st.kind or cls)
            if state == "succeeded" and not workers.check_shape(
                st.result, json.loads(workers.schema(a["role"]).read_text())
            ):
                state, cls = "failed", "bad_output"
        # The result is marked unapplied in the same transaction, so a crash here cannot lose it.
        with s.tx():
            if not s.finish_attempt(
                a["id"],
                a["fence"],
                state,
                cls,
                st.result or {"error": (st.failed or err)[-600:]},
            ):
                return
            if state == "succeeded":
                s.meta(f"apply:{a['id']}", 0)
                s.meta(f"starts:{a['provider']}", 0)
            else:
                self.failed(a, cls, st.failed or err[-600:], st.limit_until)
        self.streams.pop(a["id"], None)
        # A canary's result touches only its provider, so a GitHub pause does not hold it.
        if state == "succeeded" and (self.gh_ok() or a["role"] == "canary"):
            self.apply(a["id"])

    def apply_pending(self):
        if not self.gh_ok():
            return
        for m in self.s.all("SELECT k FROM meta WHERE k LIKE 'apply:%'"):
            aid = int(m["k"].split(":")[1])
            if self.due(f"apply{aid}", 30):
                self.apply(aid)

    def apply(self, aid):
        """Act on a finished worker's result, all or nothing. Outside writes in here are safe to repeat."""
        s = self.s
        a = s.one("SELECT * FROM attempt WHERE id=?", aid)
        owner = "goal" if a["goal_id"] else "job"
        if a[f"{owner}_id"] and not s.val(
            f"SELECT enabled FROM repo JOIN {owner} ON repo.id=repo_id WHERE {owner}.id=?",
            a[f"{owner}_id"],
        ):
            return  # disabled: nothing is pushed or filed until it is enabled again
        try:
            with s.tx():
                s.db.execute("DELETE FROM meta WHERE k=?", (f"apply:{aid}",))
                self.succeeded(a, json.loads(a["result_json"]))
        except sqlite3.OperationalError:
            raise
        except Exception as e:
            refused = isinstance(e, GitHubError) and (
                400 <= e.status < 500 and not e.retry_at
            )
            if isinstance(e, GitHubError):
                self.gh_error("apply", e)
            else:
                s.event(
                    "step_error",
                    a["job_id"],
                    aid,
                    step="apply",
                    error=f"{type(e).__name__}: {e}"[:500],
                )
            # An outage is waited out. A refusal or a bug is tried five times, then handed to the owner.
            if isinstance(e, (GitHubError, OSError, Unreachable)) and not refused:
                if a["job_id"]:
                    s.update(
                        "job",
                        a["job_id"],
                        wait_reason=f"GitHub is not answering: {e}"[:500],
                    )
                return
            n = int(s.meta(f"apply:{aid}") or 0) + 1
            s.meta(f"apply:{aid}", n)
            if n < 5:
                return
            with s.tx():
                s.db.execute("DELETE FROM meta WHERE k=?", (f"apply:{aid}",))
                why = f"the {a['role']} result could not be used: {e}"[:500]
                if a["goal_id"]:
                    goals.park(self, goals.goal_row(s, a["goal_id"]), why)
                elif not a["job_id"]:
                    asked.failure(self, a, "unknown")
                elif s.job(a["job_id"])["state"] not in ("done", "parked"):
                    self.park(s.job(a["job_id"]), why)

    def working(self, job_id=None, goal_id=None):
        """True while a worker runs or its result still has to be applied."""
        col, key = ("job_id", job_id) if job_id else ("goal_id", goal_id)
        return bool(
            self.s.val(
                f"SELECT 1 FROM attempt WHERE {col}=? AND (state IN ('starting','running') OR "
                "EXISTS (SELECT 1 FROM meta WHERE k='apply:'||attempt.id))",
                key,
            )
        )

    # ---------- results ----------

    def succeeded(self, a, result):
        role = a["role"]
        if role == "canary":
            budgets.close_breaker(self.s, a["provider"])
            return
        if a["goal_id"]:
            goals.result(self, a, result)
            return
        if not a["job_id"]:
            asked.result(self, a, result)
            return
        job = self.s.job(a["job_id"])
        if job["state"] in ("done", "parked"):
            return
        # Checked before the failure count is cleared, so a second useless answer is not retried forever.
        if why := useless(role, result):
            self.failed(a, "bad_output", why)
            return
        self.s.set_ctx(job["id"], tries=None, bad=None)
        getattr(self, "on_" + role)(self.s.job(job["id"]), a, result)

    def on_triage(self, job, a, r):
        s = self.s
        # A new plan replaces a half-filed split. A split takes up again the parts it still names.
        goals.drop_split(self, job["id"], "triage made a new plan")
        if r["action"] == "build" and r["acceptance"]:
            s.update(
                "job",
                job["id"],
                acceptance_json=json.dumps(r["acceptance"]),
                files_json=json.dumps(r["files"]),
                # A worker may raise the risk already recorded, never lower it.
                risk=max(job["risk"], r["risk"], key=("low", "normal", "high").index),
            )
            s.set_ctx(job["id"], plan=r["plan"])
        elif r["action"] == "split" and r["split"]:
            # Filed outside this transaction, one issue at a time, so a restart cannot file one twice.
            s.set_ctx(
                job["id"],
                pending="split",
                parts=r["split"],
                split=goals.still_named(s, job["id"], r["split"]),
            )
        elif r["action"] == "close":
            self.ask(
                job,
                f"Close {short(job)}? Triage says the work is not needed: {r['reason'][:300]}",
                [("Close it", "close"), ("Build it anyway", "force")],
                "Close it",
                "ambiguous",
                {"decider_ok": True},
            )
        elif r["action"] == "leave" and not self.last_answers(job, 1):
            self.ask(
                job,
                f"Leave {short(job)} open without a code change? {r['reason'][:300]}",
                [("Leave it open", "park"), ("Build it anyway", "force")],
                "Leave it open",
                "ambiguous",
                {"decider_ok": True},
            )
        elif r["action"] == "leave":
            self.park(
                job, f"Left open, no code needed: {r['reason'][:300]}", again=False
            )
        elif self.last_answers(job, 2) in [[o, o] for o in r["options"]]:
            # The same answer twice, and triage offers it once more: asking again would go on forever.
            said = self.last_answers(job, 1)[0]
            self.park(job, f"Already answered twice: {said[:300]}", again=False)
        else:
            opts = [(o, "answer") for o in r["options"][:4]] or [
                ("Go ahead", "answer"),
                ("Skip it", "park"),
            ]
            self.ask(
                job,
                r["question"],
                opts,
                r["recommended"],
                r["category"] or "ambiguous",
                {},
            )

    def last_answers(self, job, n):
        """The newest answers people or the decider gave to this job's questions, newest first."""
        rows = self.s.all(
            "SELECT answer FROM decision WHERE job_id=? AND answer IS NOT NULL AND decided_by!='foreman' "
            "ORDER BY id DESC LIMIT ?",
            job["id"],
            n,
        )
        return [r["answer"] for r in rows]

    def on_builder(self, job, a, r):
        s = self.s
        # What a worker ever claimed stays claimed: a later round cannot lower the risk.
        claimed = sorted({*job["ctx"].get("claimed", ()), *r["claimed_categories"]})
        s.set_ctx(job["id"], claimed=claimed)
        if r["status"] == "needs_decision" and r["question"]:
            opts = [(o, "answer") for o in r["options"][:4]] or [
                ("Go ahead", "answer"),
                ("Stop this job", "park"),
            ]
            # Every risk the builder claims counts when deciding who answers.
            cats = job["ctx"].get("facts", {}).get("categories", [])
            self.ask(
                job,
                r["question"],
                opts,
                r["recommended"],
                r["category"] or "ambiguous",
                {"categories": sorted({*cats, *claimed} & set(policy.CATEGORIES))},
            )
            return
        if r["status"] == "blocked":
            self.doctor(job, "blocked", r["summary"])
            return
        repo, ctx = self.repo(job), job["ctx"]
        head = ctx.get("head")
        parents = [head or job["base_sha"]] + (
            [ctx["merge_parent"]] if ctx.get("merge_parent") else []
        )
        message = f"{policy.neutral(job['title'])}\n\n{policy.neutral(r['summary'][:1500])}\n\nBuilt by {a['model']}."
        try:
            merge = ctx.get("merge_parent")
            prepared, conflicts, _ = (
                repo.conflicted(parents[0], merge) if merge else (None, [], "")
            )
            # Dated by the attempt, so applying the same result again makes the same commit.
            sha = repo.collect(
                self.work_dir(job["id"]),
                parents,
                message,
                date=a["ended_at"],
                base=prepared,
            )
            lost = self.lost_merge(repo, parents[0], prepared, conflicts, sha)
        except GitError as e:
            # The page shows only the first line of what the builder is told.
            s.event("files_refused", job["id"], a["id"], error=str(e)[:500])
            # It can name a path or quote git, both the repository's text.
            self.fix(
                job,
                "The controller could not accept the files:\n"
                + prompts.fence("git", str(e), limit=1000),
                why=f"The controller could not accept the files: {e}",
            )
            return
        if lost:
            # The folder is made again, with the default branch's changes back in it.
            s.set_ctx(job["id"], checkout=None)
            self.fix(
                job,
                "The merge of the default branch is not complete. These files still hold conflict markers or lost "
                "what the default branch changed:\n"
                + prompts.fence("files", "\n".join(lost)),
                why=f"The merge of the default branch is not complete: {', '.join(lost)}",
            )
            return
        if not sha and ctx.get("open_review") and ctx["open_review"] == head:
            # The builder disputes the review and changed nothing, so the reviewer decides.
            rows = repo.changed(repo.default, head)
            facts = policy.facts(
                job["full_name"],
                [p for p, _ in rows],
                sum(n for _, n in rows),
                self.repo_cfg(job["full_name"]).get("protected", ()),
                "high" if self.high_risk(job["full_name"]) else job["risk"],
                claimed,
            )
            s.set_ctx(
                job["id"],
                facts=facts,
                dispute=r["summary"][:4000],
                open_review=None,
                feedback=None,
            )
            s.move(job["id"], "verifying", "the builder disputes the review")
            return
        if not sha:
            self.doctor(
                job,
                "no_change",
                "the builder finished without changing any file: " + r["summary"][:500],
            )
            return
        rows = repo.changed(repo.default, sha)
        paths = [p for p, _ in rows]
        f = policy.facts(
            job["full_name"],
            paths,
            sum(n for _, n in rows),
            self.repo_cfg(job["full_name"]).get("protected", ()),
            "high" if self.high_risk(job["full_name"]) else job["risk"],
            claimed,
        )
        said = [r["summary"], *(f"{c['choice']} {c['why']}" for c in r["choices"])]
        leak = self.new_secret(repo, sha, paths, said)
        if leak:
            s.event("security", job["id"], a["id"], what=f"the change contains {leak}")
            self.fix(
                job,
                f"The change contains what looks like {leak}. Remove it. Use a fake value in tests that no scanner "
                "would match.",
                drop=True,
            )
            return
        # A diff shows such a file only as "Binary files differ", so a reviewer would pass it unread.
        hidden = [
            p
            for p in repo.binary(repo.default, sha)
            if not p.lower().endswith(BINARY_NAMES)
        ]
        if hidden:
            self.fix(
                job,
                "Git reads these files as binary, so no reviewer can see what changed. Remove the NUL bytes, or any "
                "attribute that marks them binary:\n"
                + prompts.fence("files", "\n".join(hidden[:20])),
                drop=True,
                why=f"Git reads these files as binary: {', '.join(hidden[:20])}",
            )
            return
        workflows = [p for p in paths if p.startswith(".github/workflows/")]
        if workflows:
            # The App may not push these, so the work goes ahead without them.
            self.fix(
                job,
                "Foreman cannot push workflow files. Undo your changes to "
                + ", ".join(workflows[:20])
                + " and finish the rest of the job without them. In summary, give the exact workflow lines that are "
                "still needed.",
                drop=True,
            )
            return
        outside = [p for p in paths if not declared(p, job["files"] + r["extra_files"])]
        if outside and not ctx.get("scope_warned"):
            s.set_ctx(job["id"], scope_warned=True)
            self.fix(
                job,
                "These files are outside the plan. Undo them, or list each in extra_files with the reason in summary "
                "if the job needs it.\n"
                + prompts.fence("files", "\n".join(outside[:20])),
                count=False,
                drop=True,
                why=f"These files are outside the plan: {', '.join(outside[:20])}",
            )
            return
        note = "\n".join(f"- {c['choice']}: {c['why']}" for c in r["choices"][:12])
        s.set_ctx(
            job["id"],
            facts=f,
            built_by=a["provider"],
            built_model=a["model"],
            summary=r["summary"][:4000],
            choices=note,
            merge_parent=None,
            feedback=None,
            outside=outside[:20] or None,
            # A review or an approval is carried over a merge of the default branch only, never over a builder's commit.
            reviewed_patch=None,
            approved_patch=None,
        )
        self.publish(s.job(job["id"]), sha)

    def on_earlier_push(self, repo, branch, sha):
        """A push that was never recorded may be on the branch already. Go on top of it, so no force is needed.
        None when it holds work from the default branch that sha lacks: replacing it would undo that work."""
        repo.fetch()
        if not repo.has(f"refs/heads/{branch}"):
            return sha
        tip = repo.rev(f"refs/heads/{branch}")
        if repo.contains(tip, sha):
            return sha
        if repo.m("log", "-1", "--format=%ce", tip).strip() != MAIL:
            return sha  # someone else's commit: the push is refused
        tree = repo.m("rev-parse", f"{sha}^{{tree}}").strip()
        if (
            repo.contains(sha, tip)
            and tree == repo.m("rev-parse", f"{tip}^{{tree}}").strip()
        ):
            return tip
        for base in repo.m("merge-base", "--all", repo.default, tip).split():
            if not repo.contains(base, sha):
                return None
        return repo.m(
            "commit-tree", tree, "-p", sha, "-p", tip, "-m", "Replace an earlier try"
        ).strip()

    def redo_on(self, job, tip):
        """Nothing is pushed. The branch's commit becomes the job's, and the builder makes its change again on it."""
        s = self.s
        s.set_ctx(job["id"], head=tip, verified=None, pushing=None, merge_parent=None)
        s.update("job", job["id"], head_sha=tip)
        s.event("redo_on_branch", job["id"], sha=tip)
        self.fix(
            s.job(job["id"]),
            "Your change was not pushed: the work branch already holds newer work from the default branch. Your "
            "folder now starts from the branch as it is. Make your change again there, keeping what is in it.",
            count=False,
        )

    def publish(self, job, sha):
        s, repo = self.s, self.repo(job)
        new = self.on_earlier_push(repo, job["branch"], sha)
        if new is None:
            self.redo_on(job, repo.rev(f"refs/heads/{job['branch']}"))
            return
        sha = new
        self.hold()
        repo.push(sha, job["branch"])
        s.set_ctx(job["id"], head=sha, verified=None, ci_since=s.now())
        s.update("job", job["id"], head_sha=sha)
        if not job["pr_number"]:
            n = self.gh.create_pr(
                job["full_name"],
                job["branch"],
                repo.default,
                policy.neutral(job["title"]),
                self.pr_body(job),
            )
            s.update("job", job["id"], pr_number=n)
            s.event("pr_open", job["id"], pr=n)
        s.move(job["id"], "verifying", "pushed")

    def lost_merge(self, repo, head, prepared, conflicts, sha):
        """Files where a merge commit of this result would claim more of the default branch than it holds."""
        if not prepared:
            return []
        # Changed by the default branch, yet the same as before the merge.
        lost = repo.paths_between(head, prepared) - set(conflicts)
        lost -= repo.paths_between(head, sha)
        for path in conflicts:
            text = repo.m("show", f"{sha}:{path}", check=False).stdout
            if re.search(r"^<{7} ", text, re.M):
                lost.add(path)
        return sorted(lost)[:20]

    def new_secret(self, repo, sha, paths, said):
        """What kind of secret a change adds: in an added line, a whole changed file or the text posted with it."""
        diff = repo.diff(repo.default, sha, limit=None, text=True)
        added = [x[1:] for x in diff.splitlines() if x.startswith("+")]
        leak = policy.leaked_secret("\n".join(added + said))
        for path in () if leak else paths:
            now, before = (
                repo.m("show", f"{ref}:{path}", check=False).stdout
                for ref in (sha, repo.default)
            )
            leak = policy.leaked_secret(now)
            if leak and leak != policy.leaked_secret(before):
                return leak
            leak = None
        return leak

    def pr_body(self, job):
        c = job["ctx"]
        out = [policy.neutral(c.get("summary", ""))]
        if c.get("choices"):
            out.append("Choices made without asking:\n" + policy.neutral(c["choices"]))
        if c.get("outside"):
            out.append(
                "Files outside the original plan: "
                + policy.neutral(", ".join(c["outside"]))
            )
        out.append(
            "Checks the controller runs:\n"
            + "\n".join(f"- `{policy.neutral(a)}`" for a in job["acceptance"])
        )
        if job["issue_number"]:
            out.append(f"Closes #{job['issue_number']}")
        out.append(f"Built by {c.get('built_model')} under Foreman.")
        out.append(rebuild.hidden(job["acceptance"]))
        return "\n\n".join(x for x in out if x)

    def on_verify(self, job, a, r):
        if r["ok"]:
            self.s.set_ctx(job["id"], verified=job["ctx"]["head"])
            return
        bad = r["results"][-1]
        tail = bad["tail"][-4000:]
        # What a setup step could not install would otherwise look like a fault in the change.
        earlier = [x["tail"].splitlines() for x in r["results"][:-1]]
        setup = ""
        if any(line.startswith("foreman setup:") for step in earlier for line in step):
            setup = "\n".join(
                line
                for step in earlier
                for line in step
                if line.startswith(("foreman setup:", "ERROR:"))
            )
        # Looked for before this is cut further, since a pattern needs the start of the secret.
        if policy.leaked_secret(f"{setup}\n{bad['tail']}"):
            # It would go on to the builder's model provider.
            setup, tail = "", "(left out: it held what looks like a secret)"
        self.fix(
            job,
            f"A command failed with exit code {bad['code']} when the controller ran it.\n"
            + prompts.fence("command", bad["command"], limit=1000)
            + "\nEnd of its output:\n"
            + prompts.fence("test output", tail)
            + (
                "\nThe setup before it did not install everything, which the change may not have caused:\n"
                + prompts.fence("setup output", setup[-2000:])
                if setup
                else ""
            ),
            why=f"`{bad['command'][:200]}` failed with exit code {bad['code']}",
        )

    def on_reviewer(self, job, a, r):
        s, ctx, repo = self.s, job["ctx"], self.repo(job)
        block = blocking(r)
        verdict = "changes" if block else "pass"
        s.db.execute(
            "INSERT OR REPLACE INTO review(job_id,head_sha,base_sha,verdict,findings_json,attempt_id) VALUES(?,?,?,?,?,?)",
            (
                job["id"],
                ctx["head"],
                repo.rev(repo.default),
                verdict,
                json.dumps(r["findings"]),
                a["id"],
            ),
        )
        stand_in = (
            " This is a stand-in review by the model that wrote the change."
            if a["provider"] == ctx.get("built_by")
            else ""
        )
        lines = [
            f"- **{f['priority']}** `{f['file']}:{f['line']}` {f['problem']} Example: {f['example']} Fix: {f['fix']}"
            for f in r["findings"]
        ]
        s.send(
            # A disputed commit is reviewed twice, and both verdicts are posted.
            f"review-{job['id']}-{ctx['head']}-{a['id']}",
            "comment",
            repo=job["full_name"],
            number=job["pr_number"],
            body=f"Review of {ctx['head'][:10]} by {a['model']}: {'changes needed' if block else 'no blocking findings'}.{stand_in}\n\n"
            + policy.neutral(
                r["summary"] + ("\n\n" + "\n".join(lines) if lines else "")
            ),
        )
        s.set_ctx(
            job["id"],
            reviewed=ctx["head"],
            reviewed_patch=repo.patch_id(repo.default, ctx["head"]),
            dispute=None,
        )
        if block:
            self.fix(
                job,
                "The reviewer found problems. Fix each one and add a test that shows it, or explain in summary why it "
                "is wrong:\n"
                + prompts.fence("review", json.dumps(block, indent=1), limit=11_000),
                why=f"The reviewer found a problem in {block[0]['file']}: {block[0]['problem']}",
            )
            s.set_ctx(job["id"], open_review=ctx["head"])
        else:
            s.move(job["id"], "merging", "review passed")

    def on_decider(self, job, a, r):
        d = self.s.one(
            "SELECT * FROM decision WHERE job_id=? AND answer IS NULL ORDER BY id DESC",
            job["id"],
        )
        self.s.set_ctx(job["id"], pending=None)
        if not d:
            return
        labels = [o["label"] for o in json.loads(d["options_json"])]
        if r["answer"] not in labels:
            self.to_owner(job, d["id"], d["question"])
            return
        # Routed again: a rule may have been removed or suspended since the question was handed over.
        f = json.loads(d["facts_json"])
        cats = policy.deciding(self.s, d["category"], f, job["repo_id"])
        if policy.route(self.s, cats, f, job["repo_id"])[0] == "ask" or (
            f.get("strict") and not policy.all_decide(self.s, cats, f, job["repo_id"])
        ):
            self.to_owner(job, d["id"], d["question"])
            return
        # A deploy goes ahead only on a sure yes. Anything else is the owner's call.
        if "production_deploy" in cats and (
            r["answer"] != d["recommended"] or r["confidence"] == "low"
        ):
            self.to_owner(job, d["id"], d["question"])
            return
        # Every rule that lets this through, so that a bad merge suspends each of them.
        rules = [policy.find_rule(self.s, c, f, job["repo_id"]) for c in cats]
        self.s.set_ctx(
            job["id"],
            rule_ids=sorted(
                {*job["ctx"].get("rule_ids", ()), *(x["id"] for x in rules if x)}
            ),
        )
        self.answer(
            d["id"],
            r["answer"],
            "decider",
            r["reason"]
            + (" (low confidence, safer option)" if r["confidence"] == "low" else ""),
        )

    def on_doctor(self, job, a, r):
        s = self.s
        s.set_ctx(job["id"], pending=None, diagnosis=r["diagnosis"])
        s.event(
            "diagnosis", job["id"], a["id"], text=r["diagnosis"], action=r["action"]
        )
        if r["action"] == "park":
            self.park(job, r["diagnosis"])
        elif r["action"] == "retry":
            self.withdraw(job["id"])  # a question the decider was to answer
            s.set_ctx(job["id"], feedback=r["advice"])
        else:
            self.restart(
                job,
                r["advice"][:12000],
                switch=r["action"] == "switch",
                from_base=True,
            )

    # ---------- failures ----------

    def failed(self, a, cls, why, until=None):
        s, now, p = self.s, self.s.now(), a["provider"]
        s.event("failure", a["job_id"], a["id"], error_class=cls, why=str(why)[:500])
        if p == budgets.API:
            self.api_failed(a, cls, str(why))
            return
        if p != "local":
            if cls == "quota":
                budgets.open_breaker(
                    s, p, max(until or now + 3600, now + 60), "usage limit"
                )
            elif cls == "auth":
                budgets.open_breaker(s, p, now + 21600, "sign-in failed")
                s.send(
                    f"auth-{p}-{now // 21600}",
                    "notify",
                    urgent=True,
                    text=f"{p} is not signed in on {self.host}. Sign in once in a terminal; I will test it again in 6 hours or "
                    "when you press Run canary.",
                )
            elif cls in ("start", "lost") and a["role"] != "canary":
                n = int(s.meta(f"starts:{p}") or 0) + 1
                s.meta(f"starts:{p}", n)
                if n >= 3:
                    budgets.open_breaker(
                        s, p, now + 900, "three workers in a row did not start"
                    )
        if a["role"] == "canary":
            if cls not in ("quota", "auth"):
                budgets.open_breaker(s, p, now + 1800, f"canary failed: {cls}")
            return
        if a["goal_id"]:
            goals.failure(self, a, cls, why)
            return
        if not a["job_id"]:
            asked.failure(self, a, cls)
            return
        job = s.job(a["job_id"])
        if job["state"] in ("done", "parked", "needs_decision", "waiting") or cls in (
            "quota",
            "auth",
        ):
            return
        tries = dict(job["ctx"].get("tries") or {})
        tries[cls] = tries.get(cls, 0) + 1
        s.set_ctx(job["id"], tries=tries)
        if cls == "provider":
            n = tries[cls]
            if n <= len(BACKOFF):
                s.move(
                    job["id"],
                    "waiting",
                    "the model provider had an error",
                    wake_at=now + BACKOFF[n - 1],
                )
            elif f"tripped:{p}" not in tries:
                s.set_ctx(job["id"], tries={**tries, f"tripped:{p}": 1})
                budgets.open_breaker(s, p, now + 1800, "repeated provider errors")
            # This job tripped the breaker before, a canary has passed since, and it still fails: it is the job.
            elif a["role"] == "doctor":
                self.park(job, f"{cls}: {str(why)[:300]}")
            else:
                self.doctor(job, cls, str(why)[:3000])
        elif (
            cls in ("start", "lost", "silent", "timeout", "memory", "bad_output")
            and tries[cls] < 2
        ):
            pass  # the next tick tries once more
        elif a["role"] == "doctor":
            self.park(job, f"{cls}: {str(why)[:300]}")
        else:
            self.doctor(job, cls, str(why)[:3000])

    def api_failed(self, a, cls, why):
        """No verdict from the API. Another model reviews this commit at once, and nothing counts against the job."""
        s, now, p = self.s, self.s.now(), a["provider"]
        start, end = budgets.period(self.cfg["providers"][p]["period_day"], now)
        if cls in ("auth", "quota"):
            # Out of credit lasts until the period ends. A sign-in or setup problem is tried again in 6 hours.
            budgets.open_breaker(s, p, end if cls == "quota" else now + 21600, why)
            fix = " README.md shows how to add the key." if "Keychain" in why else ""
            s.send(
                f"openai-{cls}-{int(start)}",
                "notify",
                text=f"{why}. Claude or Codex will review until this is fixed. Run: foreman canary {p}.{fix}",
            )
        elif a["role"] == "canary":
            budgets.open_breaker(s, p, now + 1800, f"canary failed: {cls}")
        if a["job_id"]:
            job = s.job(a["job_id"])
            s.set_ctx(job["id"], no_api=job["ctx"].get("head"))

    def doctor(self, job, failure, evidence):
        n = job["ctx"].get("doctored", 0)
        if n >= 2:
            self.park(job, f"{failure}: {evidence[:300]}")
            return
        self.s.set_ctx(
            job["id"],
            pending="doctor",
            doctored=n + 1,
            failure=failure,
            evidence=evidence[:6000],
        )

    def withdraw(self, job_id):
        self.s.db.execute(
            "UPDATE decision SET answer='withdrawn', decided_by='foreman', answered_at=? "
            "WHERE job_id=? AND answer IS NULL",
            (self.s.now(), job_id),
        )

    @atomic
    def park(self, job, why, again=True):
        """Stop a job. again: nobody chose this, so revisit tries it later, a few times."""
        s = self.s
        n = job["ctx"].get("revisits", 0)
        later = again and n < len(AGAIN)
        s.set_ctx(
            job["id"], pending=None, again_at=s.now() + AGAIN[n] if later else None
        )
        if again and not later:
            s.send(
                f"gave-up-{job['id']}-{job['state_since']}",
                "notify",
                text=f"I stopped working on job {job['id']} in {job['full_name']} ({job['title'][:100]}) after "
                f"{n + 1} tries: {why[:300]}",
            )
        self.withdraw(job["id"])
        goals.drop_split(self, job["id"], "the job it was split from stopped")
        if job["ctx"].get("revert"):
            s.send(
                # state_since differs each time it parks, so a second stop is told too.
                f"revert-parked-{job['id']}-{job['state_since']}",
                "notify",
                urgent=True,
                text=f"The revert in {job['full_name']} stopped, so merges there stay paused: {why[:300]}",
            )
        s.move(job["id"], "parked", why[:500])

    @atomic
    def fix(self, job, feedback, count=True, drop=False, why=None):
        """Send the job back to its builder. After the last round, one fresh builder on the other provider.
        why is the reason shown to people, where the first line of the feedback does not say it."""
        s = self.s
        why = why or feedback.splitlines()[0]
        rounds = job["fix_rounds"] + (1 if count else 0)
        s.update("job", job["id"], fix_rounds=rounds)
        s.set_ctx(
            job["id"],
            # Not cut here: cutting fenced text would drop its closing tag. Each part is cut before it is fenced.
            feedback=feedback,
            keep_files=drop or None,
            open_review=None,
        )
        # A round that does not count must not be the one that parks the job.
        if count and rounds > self.cfg["max_fix_rounds"]:
            if job["ctx"].get("fresh_used"):
                self.park(job, "still failing after a fresh builder: " + why[:300])
                return
            s.set_ctx(job["id"], fresh_used=True)
            self.restart(s.job(job["id"]), feedback, switch=True)
            return
        if job["state"] == "building" and not job["pr_number"]:
            return
        s.move(job["id"], "fixing", why[:200])

    @atomic
    def restart(self, job, advice, switch=False, from_base=False):
        s = self.s
        old = job["ctx"].get("provider")
        s.set_ctx(
            job["id"],
            session=None,
            provider=None,
            avoid=old if switch else None,
            feedback=advice,
            fresh=True,
            keep_files=None,
        )
        if from_base and not job["pr_number"]:
            # Forgotten first: a removal cut off halfway must not leave a folder that counts as checked out.
            s.set_ctx(job["id"], checkout=None)
            self.remove([self.work_dir(job["id"])])
        # A question about the old attempt would be handed back in place of any new one.
        self.withdraw(job["id"])
        # A job never triaged has nothing to verify it with, so it goes back to triage. One with a pull request was
        # triaged before a rebuild, and is tested with the repository's own checks.
        if not job["acceptance"] and not job["pr_number"]:
            s.move(job["id"], "ready", "triage first")
        elif job["state"] not in ("ready", "building", "fixing"):
            s.move(
                job["id"], "fixing" if job["pr_number"] else "building", "fresh builder"
            )

    # ---------- questions ----------

    @atomic
    def to_owner(self, job, did, question):
        s = self.s
        s.set_ctx(job["id"], pending=None)
        # The last guard against a job that goes round in circles, whichever step it asks from.
        retried = s.val(
            "SELECT max(at) FROM event WHERE job_id=? AND kind='state' "
            "AND json_extract(data_json,'$.reason') LIKE 'retried by %' "
            "AND json_extract(data_json,'$.reason')!='retried by foreman'",
            job["id"],
        )
        answered = s.val(
            "SELECT count(*) FROM decision WHERE job_id=? AND decided_by='owner' AND asked_at>=?",
            job["id"],
            max(s.now() - 86400, retried or 0),
        )
        if answered >= OWNER_A_DAY:
            s.send(
                f"asks-too-much-{did}",
                "notify",
                text=f"I stopped job {job['id']} in {job['full_name']} ({job['title'][:100]}), because it wanted to ask "
                f"you a question again after {answered} answers in a day. It does nothing more until you retry it. "
                f"Its last question was: {question[:300]}",
            )
            self.park(job, f"asked the owner {answered} times in a day", again=False)
            return
        # The owner's answer is not a rule's, even if a rule had this question with the decider.
        s.update("decision", did, rule_id=None)
        s.move(job["id"], "needs_decision", question[:300])
        s.send(f"question-{did}", "question", decision=did)

    @atomic
    def ask(
        self,
        job,
        question,
        options,
        recommended,
        category,
        facts,
        owner_only=False,
        strict=False,
    ):
        """Route a question to the decider or the owner, following the learned rules."""
        s = self.s
        category = category if category in policy.CATEGORIES else "other"
        # A model that keeps asking is stopped here: after four answers by the decider, the owner gets the next one.
        if (
            s.val(
                "SELECT count(*) FROM decision WHERE job_id=? AND decided_by='decider'",
                job["id"],
            )
            >= 4
        ):
            owner_only = True
        f = {**job["ctx"].get("facts", {}), "repo": job["full_name"], **facts}
        cats = policy.deciding(s, category, f, job["repo_id"])
        action, cat, rule = policy.route(s, cats, f, job["repo_id"])
        if strict:
            # A high-risk merge needs a rule for every risky category; risk from the plan alone has none.
            f["strict"] = True
            if not policy.all_decide(s, cats, f, job["repo_id"]):
                action, rule = "ask", None
                cat = next(
                    (
                        c
                        for c in cats
                        if not policy.all_decide(s, [c], f, job["repo_id"])
                        and c in policy.ASK
                    ),
                    category,
                )
        opts = [{"label": l, "action": a} for l, a in options]
        # A model's recommendation is only ever one of the options. Anything else is none, not a guess at one.
        if recommended not in [o["label"] for o in opts]:
            recommended = ""
        if owner_only:
            f["owner_only"] = (
                True  # a rule taught later must not hand it to the decider
            )
        did = s.ask(
            question,
            opts,
            recommended,
            cat if action == "ask" else category,
            f,
            job_id=job["id"],
        )
        if action == "decide" and not owner_only:
            if rule:
                s.update("decision", did, rule_id=rule["id"])
                s.db.execute(
                    "UPDATE policy_rule SET used_count=used_count+1 WHERE id=?",
                    (rule["id"],),
                )
            s.set_ctx(job["id"], pending="decider")
            return did
        self.to_owner(job, did, question)
        return did

    def answer(self, did, label, by, reason=""):
        """Record an answer and act on it. A second answer to the same question is ignored.
        Both callers, a command and a decider result, hold a transaction, so the two happen together."""
        s = self.s
        with s.tx():
            d = s.one("SELECT * FROM decision WHERE id=?", did)
            if not d or d["answer"] is not None:
                return False
            opt = next(
                (o for o in json.loads(d["options_json"]) if o["label"] == label), None
            )
            if not opt:
                raise ValueError(f"question {did} has no option called {label!r}")
            s.update(
                "decision",
                did,
                answer=label,
                decided_by=by,
                reason=reason,
                answered_at=s.now(),
            )
            s.event("answer", d["job_id"], decision=did, answer=label, by=by)
        act = opt["action"]
        if not d["job_id"]:
            self.answer_repo(d, act)
            return True
        job = s.job(d["job_id"])
        if job["state"] == "done":
            return True
        back = (
            job["ctx"].get("resume_state", "building")
            if job["state"] == "needs_decision"
            else job["state"]
        )
        s.set_ctx(
            job["id"], pending=None, rule_id=d["rule_id"] or job["ctx"].get("rule_id")
        )
        if act == "park":
            self.park(job, f"{d['question'][:200]} Answer: {label}", again=False)
        elif act == "close":
            if job["issue_number"]:
                self.gh.close_issue(job["full_name"], job["issue_number"])
            s.move(job["id"], "done", "closed: " + label)
        elif act == "merge":
            head = job["ctx"].get("head")
            repo = self.repo(job)
            s.set_ctx(
                job["id"],
                approved=head,
                # The change itself, so bringing in the default branch does not ask again.
                approved_patch=head and repo.patch_id(repo.default, head),
            )
            if job["state"] == "needs_decision":
                s.move(job["id"], "merging", "approved")
        else:
            # The question, the options and a decider's reason are model and issue text, so they are fenced.
            said = reason if by == "owner" else prompts.fence("reason", reason, 1000)
            text = (
                "Question:\n"
                + prompts.fence("question", d["question"], 1500)
                + "\nDecision:\n"
                + prompts.fence("chosen option", label, 500)
                + f"\n{said}"
            )
            if act == "force":
                text = (
                    "The owner wants this built even though triage thought it was unnecessary."
                    if by == "owner"
                    else f"The {by} chose to build this although triage thought it unnecessary.\n{said}"
                )
            # The oldest notes go first, each one whole: cutting inside one would break its tags.
            notes = notes_of(job["ctx"]) + [text]
            while len(notes) > 1 and len("\n".join(notes)) > 8000:
                del notes[0]
            s.set_ctx(job["id"], feedback=text, notes=notes)
            if job["state"] == "needs_decision":
                s.move(
                    job["id"],
                    "fixing"
                    if job["pr_number"] and back not in ("ready", "building")
                    else back,
                    "answered",
                )
        return True

    def answer_repo(self, d, act):
        s = self.s
        repo = (
            s.one("SELECT * FROM repo WHERE id=?", d["repo_id"])
            if d["repo_id"]
            else None
        )
        if act == "resume_repo":
            self.unbreak(repo["id"])
        elif act.startswith("rule_on:"):
            s.update("policy_rule", int(act.split(":")[1]), state="active")
        elif act.startswith("merge_pr:"):
            if s.meta("paused"):
                raise ValueError("Foreman is paused. Resume it, then answer again.")
            _, n, sha = act.split(":")
            pr = self.gh.pr(repo["full_name"], int(n))
            # Only the commit the question was about, and only while its CI still passes.
            same = pr["state"] == "open" and pr["head"]["sha"] == sha
            if same and self.gh.ci(repo["full_name"], sha)[0] == "success":
                self.hold()
                self.gh.merge(repo["full_name"], int(n), sha, pr["title"])
                return
            if pr.get("merged") and pr["head"]["sha"] == sha:
                # An earlier try merged it and the reply was lost.
                s.event("dependency_merged", repo=repo["full_name"], pr=int(n))
                return
            if pr["state"] == "open":
                # Forget that it was asked, so it gets a new question once CI passes.
                s.db.execute(
                    "DELETE FROM meta WHERE k=?", (f"dep:{repo['full_name']}#{n}",)
                )
                why = "CI no longer passes" if same else "it changed after I asked"
                why += ". I will ask again once CI passes"
            else:
                why = "it is already closed"
            s.send(
                f"dep-stale-{d['id']}",
                "notify",
                text=f"I did not merge {repo['full_name']} PR #{n}: {why}.",
            )
        elif act.startswith("revert:"):
            sha = act.split(":")[1]
            jid = s.insert(
                "job",
                repo_id=repo["id"],
                title=f"Revert {sha[:10]}",
                risk="normal",
                state="ready",
                state_since=s.now(),
                priority=1,
                body=f"Commit {sha} broke the default branch. Undo exactly that commit's changes with git "
                f"revert --no-commit or by hand, and keep everything merged after it.",
            )
            s.set_ctx(jid, revert=sha)
            s.event("job_new", jid, revert=sha)

    # ---------- moving jobs forward ----------

    def wake(self):
        s = self.s
        budgets.refresh(s)
        # A job behind a parked one wakes as soon as nothing it needs is parked, not only when its hour is up.
        for j in s.all(
            "SELECT id FROM job WHERE state='waiting' AND (wake_at<=? OR (wait_reason LIKE ? AND NOT EXISTS "
            "(SELECT 1 FROM job_dep JOIN job d ON d.id=needs_job_id WHERE job_id=job.id AND d.state='parked')))",
            s.now(),
            "%" + BEHIND_PARKED,
        ):
            job = s.job(j["id"])
            s.move(j["id"], job["ctx"].get("resume_state", "ready"), "wait is over")

    def advance(self):
        s = self.s
        if not self.gh_ok():
            return
        busy = set()
        for j in s.all(
            "SELECT job.id FROM job JOIN repo ON repo.id=repo_id WHERE state IN ('verifying','reviewing','merging') "
            "AND enabled=1 ORDER BY job.priority, job.id"
        ):
            self.beat()
            self.hold()
            job = s.job(j["id"])
            if job["ctx"].get("pending") or self.working(job["id"]):
                continue
            try:
                if job["state"] == "verifying":
                    self.check_ci(job)
                elif job["state"] == "reviewing":
                    self.check_review(job)
                elif job["paused"] and not job["ctx"].get("revert"):
                    s.update(
                        "job",
                        job["id"],
                        wait_reason=f"repository paused: {job['paused']}",
                    )
                elif job["repo_id"] not in busy and not s.meta("paused"):
                    busy.add(job["repo_id"])
                    self.try_merge(job)
            except GitHubError as e:
                self.gh_error("advance", e)
                if e.retry_at:
                    return
            except (
                GitError,
                OSError,
                subprocess.SubprocessError,
                ValueError,
                KeyError,
                BadMove,
            ) as e:
                s.event("step_error", job["id"], step="advance", error=str(e)[:400])
            except sqlite3.OperationalError:
                raise
            except Exception as e:  # this job stops, and the others move on
                why = f"could not move on: {type(e).__name__}: {e}"[:500]
                s.event("step_error", job["id"], step="advance", error=why)
                self.park(s.job(job["id"]), why)
        self.watch_main()
        self.dependency_prs()

    def check_ci(self, job):
        ctx = job["ctx"]
        if ctx.get("verified") != ctx["head"] or not self.due(f"ci{job['id']}", 30):
            return
        s, repo, name = self.s, self.repo(job), job["full_name"]
        state, bad = self.gh.ci(name, ctx["head"])
        cut = f"cut:{name}@{ctx['head']}"
        if state in ("success", "skipped", "failure"):
            s.db.execute("DELETE FROM meta WHERE k=?", (cut,))
        if state == "none" and repo.has_ci():
            # A run that is being started again may not show for a moment.
            if not s.meta(cut):
                self.no_ci(job)
        elif state == "pending":
            return
        elif state == "cancelled":
            # Says nothing about the code: no builder, no fix round, no doctor.
            names = ", ".join(sorted({n for n, _ in bad}))
            s.update(
                "job",
                job["id"],
                wait_reason=f"CI was cut short, so GitHub is asked to run it again: {names}"[
                    :500
                ],
            )
            self.cut_short(name, ctx["head"], bad, job["id"])
        elif state == "failure":
            main_state, main_bad = self.gh.ci(name, repo.rev(repo.default))
            names = {n for n, _ in bad}
            if main_state == "failure" and names <= {n for n, _ in main_bad}:
                self.red_main(name, {n for n, _ in main_bad})
                s.move(
                    job["id"],
                    "waiting",
                    f"the default branch fails the same checks: {', '.join(sorted(names))[:200]}",
                    wake_at=s.now() + 3600,
                )
                return
            log = self.gh.failed_log(name, bad[0][1] or "")
            tries = f"nolog:{job['id']}:{ctx['head']}"
            if not log:
                n = int(s.meta(tries) or 0) + 1
                s.meta(tries, n)
                if n < 4:
                    self.poll_at[f"ci{job['id']}"] = self.clock() + 60 * n
                    return
                log = (
                    "GitHub did not return the log. Run the tests to find the failure."
                )
            s.db.execute("DELETE FROM meta WHERE k=?", (tries,))
            self.fix(
                job,
                "CI failed:\n"
                + prompts.fence("checks", ", ".join(sorted(names)), limit=300)
                + "\n\n"
                + prompts.fence("ci log", log[-5000:]),
                why=f"CI failed: {', '.join(sorted(names))[:300]}",
            )
        else:
            s.move(
                job["id"],
                "reviewing",
                {
                    "success": "tests and CI passed",
                    "skipped": "tests passed; CI skipped every check",
                }.get(state, "tests passed; the repository has no CI"),
            )

    def red_main(self, name, checks):
        """Tell the owner once when jobs have waited hours behind the same red default branch."""
        s, now, key = self.s, self.s.now(), f"red:{name}"
        first, last, before = json.loads(s.meta(key) or "[0, 0, []]")
        # Jobs look hourly, so a longer quiet means a new spell. So do other failing checks.
        if now - last > 7200 or not checks & set(before):
            first = now
        s.meta(key, json.dumps([first, now, sorted(checks)]))
        if now - first >= 14400:
            s.send(
                f"red-main-{name}-{first}",
                "notify",
                text=f"{name}: the default branch has failed {', '.join(sorted(checks))[:200]} for "
                f"{(now - first) // 3600} hours, and jobs there are waiting for it.",
            )

    def no_ci(self, job):
        """No CI has appeared. GitHub runs none on a pull request that conflicts with the default branch."""
        s, ctx, repo = self.s, job["ctx"], self.repo(job)
        waited = s.now() - ctx.get("ci_since", 0)
        if waited < 120:
            return
        pr = self.our_pr(job)
        if (
            not pr or pr.get("mergeable", True) is None
        ):  # GitHub is still working it out
            return
        main = repo.fetch()
        if not repo.contains(main, ctx["head"]) and (
            pr.get("mergeable") is False or waited >= 900
        ):
            # A paused repository or Foreman takes nothing from the default branch.
            if not (s.meta("paused") or job["paused"] and not ctx.get("revert")):
                self.bring_in(job, main)
        elif waited >= 900:
            self.doctor(
                job,
                "ci_missing",
                "the repository has CI for pull requests, but none ran on this commit in 15 minutes",
            )

    def cut_short(self, name, sha, bad, job_id=None):
        """CI on a commit was cancelled before it said anything. Ask GitHub to run it again, waiting longer each
        time, for as long as it takes. The owner hears once."""
        s, key = self.s, f"cut:{name}@{sha}"
        c = json.loads(s.meta(key) or '{"n": 0}')
        if not c.get("at"):
            c["at"] = s.now() + CI_WAITS[min(c["n"], len(CI_WAITS) - 1)]
            s.meta(key, json.dumps(c))
            return
        if s.now() < c["at"]:
            return
        try:
            asked = self.gh.rerun(name, [url for _, url in bad])
            s.event("ci_rerun", job_id, repo=name, sha=sha, runs=asked)
        except GitHubError as e:
            if e.retry_at:
                raise
            self.gh_error("rerun", e)
        c = {"n": c["n"] + 1}
        s.meta(key, json.dumps(c))
        if c["n"] >= len(CI_WAITS) - 1:
            s.send(
                f"cut-{name}-{sha}",
                "notify",
                text=f"CI in {name} keeps being cancelled before it finishes, on commit {sha[:10]}. GitHub may have "
                "no free runner, or refuse to start jobs until a bill is paid or the spending limit is raised. "
                "I will keep asking it to run again, less often.",
            )

    def check_review(self, job):
        ctx, repo = job["ctx"], self.repo(job)
        if ctx.get("facts") and policy.skip_review(ctx["facts"]):
            self.s.move(job["id"], "merging", "documentation only")
        elif ctx.get("reviewed_patch") and ctx["reviewed_patch"] == repo.patch_id(
            repo.default, ctx["head"]
        ):
            last = self.s.val(
                "SELECT verdict FROM review WHERE job_id=? AND head_sha=?",
                job["id"],
                ctx["reviewed"],
            )
            if last == "pass":
                self.s.move(job["id"], "merging", "the reviewed change is the same")

    def try_merge(self, job):
        if not self.due(f"merge{job['id']}", 20):
            return
        s, ctx, repo, name = self.s, job["ctx"], self.repo(job), job["full_name"]
        if not self.our_pr(job):
            return
        main = repo.fetch()
        if not repo.contains(main, ctx["head"]):
            self.bring_in(job, main)
            return
        f = ctx.get("facts") or {}
        # "Always ask me" covers every category of the change, whatever its risk.
        asked = [
            c
            for c in f.get("categories", [])
            if (rule := policy.find_rule(s, c, f, job["repo_id"]))
            and rule["action"] == "ask"
        ]
        if (
            (f.get("risk") == "high" or asked)
            and ctx.get("approved") != ctx["head"]
            and not ctx.get("approved_patch") == repo.patch_id(main, ctx["head"])
        ):
            risky = [c for c in f.get("categories", []) if c in policy.ASK]
            cats = list(dict.fromkeys(asked + risky)) or ["other"]
            what = (
                "work marked high risk"
                if cats == ["other"]
                else ", ".join(policy.CATEGORIES[c] for c in cats)
            )
            self.ask(
                job,
                f"Merge {short(job)} (PR #{job['pr_number']})? It includes {what}. Tests, CI and review passed.",
                [("Merge it", "merge"), ("Do not merge", "park")],
                "Merge it",
                cats[0],
                f,
                strict=True,
            )
            return
        if f.get("risk") == "high" or asked:
            s.set_ctx(job["id"], approved_patch=repo.patch_id(main, ctx["head"]))
        state = self.gh.ci(name, ctx["head"])[0]
        if state in ("pending", "failure", "cancelled") or (
            state == "none" and repo.has_ci()
        ):
            s.move(job["id"], "verifying", "CI changed after the review")
            return
        self.hold()
        s.event("merge_try", job["id"], sha=ctx["head"])
        try:
            sha = self.gh.merge(
                name,
                job["pr_number"],
                ctx["head"],
                policy.neutral(job["title"]),
                self.merge_message(repo, ctx["head"]),
            )
        except GitHubError as e:
            if e.status in (405, 409, 422):
                n = ctx.get("merge_tries", 0) + 1
                s.set_ctx(job["id"], merge_tries=n)
                if n >= 5:
                    self.doctor(job, "merge_refused", str(e))
                return
            raise
        self.merged(job, sha)

    def our_pr(self, job):
        """The job's pull request while it is open at the commit Foreman knows. Otherwise deal with it, and None."""
        ctx = job["ctx"]
        pr = self.gh.pr(job["full_name"], job["pr_number"])
        if pr.get("merged"):
            self.merged(job, pr.get("merge_commit_sha"))
        elif pr["state"] != "open":
            self.park(job, "someone closed the pull request", again=False)
        elif pr["head"]["sha"] == ctx.get("pushing") != ctx["head"]:
            # Foreman pushed this merge of the default branch and stopped before recording it.
            self.brought_in(job, ctx["pushing"])
        elif pr["head"]["sha"] != ctx["head"]:
            self.park(job, "someone else pushed to the branch", again=False)
        elif (pr.get("base") or {}).get("ref") != job["default_branch"]:
            # A rename retargets open pull requests before the next sync learns the new name. Wait for that sync.
            base = (pr.get("base") or {}).get("ref")
            if base != self.gh.default_branch(job["full_name"]):
                self.park(
                    job,
                    "the pull request no longer targets the default branch",
                    again=False,
                )
        else:
            return pr
        return None

    def bring_in(self, job, main):
        """Merge the default branch into the work branch, or send the builder the conflicts."""
        s, ctx, repo = self.s, job["ctx"], self.repo(job)
        try:
            new = repo.merge_main(ctx["head"])
        except Conflict:
            _, files, notes = repo.conflicted(ctx["head"], main)
            n = ctx.get("conflicts", 0) + 1
            s.set_ctx(job["id"], conflicts=n, merge_parent=main)
            if n > 3:
                self.park(job, "four merge conflicts in a row")
            else:
                self.fix(
                    job,
                    "The default branch changed and conflicts with this work. The controller has already merged it "
                    "into your folder, so do not run git to merge. Resolve every conflict in these files, keep both "
                    "sides' behavior, remove all conflict markers, and run the tests.\n"
                    + prompts.fence(
                        "files", "\n".join(files) + "\n\n" + notes, limit=11_000
                    ),
                    count=False,
                )
            return
        self.hold()
        s.set_ctx(job["id"], pushing=new)
        repo.push(new, job["branch"])
        self.brought_in(job, new)

    def brought_in(self, job, sha):
        s = self.s
        with s.tx():
            s.set_ctx(
                job["id"], head=sha, verified=None, pushing=None, ci_since=s.now()
            )
            s.update("job", job["id"], head_sha=sha)
            s.move(job["id"], "verifying", "brought in the default branch")

    def merged(self, job, sha):
        with self.s.tx():
            self._merged(job, sha)
        self.drop_folders(job["id"])

    def _merged(self, job, sha):
        s = self.s
        if job["ctx"].get("revert"):
            self.unbreak(job["repo_id"])
            self.rebuild(job["repo_id"], job["ctx"]["revert"])
        s.set_ctx(job["id"], merge_sha=sha, watch_until=s.now() + 7200, pending=None)
        s.move(job["id"], "done", "merged")
        s.event(
            "merged",
            job["id"],
            sha=sha,
            pr=job["pr_number"],
            repo=job["full_name"],
            rule=job["ctx"].get("rule_id"),
        )
        s.send(
            self.key(job, "branch"),
            "delete_branch",
            repo=job["full_name"],
            branch=job["branch"],
        )

    def watch_main(self):
        """If a merge breaks the default branch, pause the repository and ask."""
        s = self.s
        self.watch_reverts()
        if not self.due("main", 60):
            return
        # A watch whose time ran out while the Mac slept or was off is still looked at once, for a week.
        for j in s.all(
            "SELECT id FROM job WHERE state='done' AND json_extract(ctx_json,'$.watch_until')>?",
            s.now() - 7 * 86400,
        ):
            try:
                self.check_merge(s.job(j["id"]))
            except GitHubError as e:
                if e.retry_at:
                    raise
                # One repository GitHub no longer serves must not hide the others.
                self.gh_error("watch_main", e)
                self.missed_look(s.job(j["id"]), e)
            except (GitError, OSError, subprocess.SubprocessError, ValueError) as e:
                s.event("step_error", j["id"], step="watch_main", error=str(e)[:400])
                self.missed_look(s.job(j["id"]), e)

    def missed_look(self, job, error):
        """A look that failed. Once the watch is over, a few more are tried, since the network may only just be back
        after sleep, and then the owner is told."""
        if self.s.now() < job["ctx"].get("watch_until", float("inf")):
            return
        n = job["ctx"].get("watch_misses", 0) + 1
        self.s.set_ctx(job["id"], watch_misses=n)
        if n >= 5:
            bad = job["ctx"].get("watch_failed")
            self.stop_watching(
                job,
                (
                    f"failed ({bad}), and I could not read"
                    if bad
                    else "could not be read, nor"
                )
                + f" whether the default branch is broken now: {str(error)[:200]}. I did not pause merges",
            )

    def stop_watching(self, job, what="had no result after two hours"):
        self.s.set_ctx(job["id"], watch_until=None)
        self.s.send(
            f"unwatched-{job['id']}",
            "notify",
            text=f"CI on the merge of {job['full_name']} PR #{job['pr_number']} {what}. I stopped watching it. "
            "Check the default branch.",
        )

    def check_merge(self, job):
        """One look at a watched merge commit's CI."""
        s = self.s
        if s.now() < job["ctx"].get("recheck_at", 0):
            return  # GitHub may still show the result from before the second run
        state, bad = self.gh.ci(job["full_name"], job["ctx"]["merge_sha"])
        if state == "cancelled":
            state, bad = self.later_run(job)
        if state in ("success", "skipped"):
            s.set_ctx(job["id"], watch_until=None)
        elif state == "failure":
            s.set_ctx(job["id"], watch_failed=", ".join(n for n, _ in bad)[:120])
            # A failed read must leave the job watched.
            before_state, before = self.gh.ci(
                job["full_name"],
                self.gh.parent(job["full_name"], job["ctx"]["merge_sha"]),
            )
            known = {n for n, _ in before} if before_state == "failure" else set()
            if {n for n, _ in bad} <= known:
                s.set_ctx(job["id"], watch_until=None)
                return
            if self.run_twice(job, bad):
                return
            if self.main_rule(job):
                self.keep_log(job, bad)
            # Before the next read, which can fail: that this merge broke the branch is certain by now.
            self.blame(job)
            fixed = s.now() >= job["ctx"]["watch_until"] and self.fixed_since(job, bad)
            self.broke_main(job, bad, fixed)
        elif s.now() >= job["ctx"]["watch_until"]:
            # "none" is a repository that runs nothing on its default branch.
            if state == "none":
                s.set_ctx(job["id"], watch_until=None)
            else:
                self.stop_watching(job)

    def main_rule(self, job):
        """The owner's rule that lets Foreman deal with this repository's broken default branch, or None."""
        f = {"repo": job["full_name"], "paths": []}
        rule = policy.find_rule(self.s, "main_broken", f, job["repo_id"])
        return rule if rule and rule["action"] == "decide" else None

    def run_twice(self, job, bad):
        """With no owner to ask, a failed check is run once more, since it may only be flaky. True when it was."""
        s = self.s
        if job["ctx"].get("recheck_at") or not self.main_rule(job):
            return False
        try:
            asked = self.gh.rerun(job["full_name"], [url for _, url in bad])
        except GitHubError as e:
            if e.retry_at:
                raise
            self.gh_error("rerun", e)
            return False
        if not asked:
            return False
        s.event("main_rerun", job["id"], sha=job["ctx"]["merge_sha"], runs=asked)
        s.set_ctx(
            job["id"],
            recheck_at=s.now() + 180,
            watch_until=max(job["ctx"]["watch_until"], s.now() + 7200),
        )
        return True

    def keep_log(self, job, bad):
        """Save the end of the failed check's log for whoever builds the work again."""
        try:
            log = self.gh.failed_log(job["full_name"], bad[0][1] or "")
        except GitHubError as e:
            if e.retry_at:
                raise
            log = None
        self.s.set_ctx(job["id"], broke_log=(log or "")[-4000:])

    def rebuild(self, repo_id, sha):
        """A merge that broke the default branch was undone. Plan its work again from what went wrong."""
        s = self.s
        jid = s.val(
            "SELECT id FROM job WHERE repo_id=? AND json_extract(ctx_json,'$.merge_sha')=?",
            repo_id,
            sha,
        )
        old = s.job(jid) if jid else None
        # Undoing a revert is not work to build again.
        if not old or old["ctx"].get("revert") or not self.main_rule(old):
            return
        n, ctx = old["ctx"].get("redo", 0) + 1, old["ctx"]
        if n > MAX_REDO:
            s.send(
                f"gave-up-{jid}",
                "notify",
                urgent=True,
                text=f"{short(old)} broke the default branch three times. I reverted it and stopped building it.",
            )
            return
        notes = (
            f"This work was merged as PR #{old['pr_number']} and then reverted, because it broke "
            f"{ctx.get('watch_failed') or 'CI'} on the default branch. Do not put the same change back. Find out why "
            "it broke. If the design is at fault, plan a different design, or split the work. Include an acceptance "
            "command that would have caught the break."
        )
        if ctx.get("broke_log"):
            notes += "\nEnd of the failed check's log:\n" + prompts.fence(
                "log", ctx["broke_log"]
            )
        new = s.insert(
            "job",
            repo_id=repo_id,
            title="Rebuild: " + old["title"].removeprefix("Rebuild: "),
            body=old["body"],
            risk="normal",
            state="ready",
            state_since=s.now(),
            priority=old["priority"],
        )
        s.set_ctx(new, redo=n, notes=notes)
        # What was built on the undone work waits for the new one.
        s.db.execute(
            "INSERT OR IGNORE INTO job_dep SELECT job_id, ? FROM job_dep JOIN job ON job.id=job_id "
            "WHERE needs_job_id=? AND state IN ('ready','waiting')",
            (new, jid),
        )
        s.event("job_new", new, redo=n, instead_of=jid)

    def unbreak(self, repo_id):
        """Lift the pause a broken default branch set, leaving any pause the owner had set before it."""
        self.s.db.execute(
            "UPDATE repo SET paused=? WHERE id=? AND paused=?",
            (self.s.meta(f"pause_before:{repo_id}") or None, repo_id, BROKE),
        )

    def merge_message(self, repo, head):
        """The branch's own commit messages with the owner as co-author, or None to leave the message to GitHub."""
        if not self.cfg["co_author"]:
            return None
        said = repo.m(
            "log",
            "--first-parent",  # the second parent may be an earlier try that was replaced
            "--no-merges",
            "--reverse",
            "--format=%b",
            f"{repo.default}..{head}",
        )
        return (
            f"{said.strip()[:6000]}\n\nCo-authored-by: {self.cfg['co_author']}".strip()
        )

    def later_run(self, job):
        """For a merge whose own run was cut short: the first later commit on the default branch with a result."""
        repo, sha = self.repo(job), job["ctx"]["merge_sha"]
        repo.fetch()
        later = repo.m(
            "rev-list", "--reverse", "--first-parent", f"{sha}..{repo.default}"
        )
        for commit in later.split()[:20]:
            state, bad = self.gh.ci(job["full_name"], commit)
            if state == "pending":
                break
            if state == "success":
                return state, bad
            if state == "failure":
                # A later merge of Foreman's own has its own watch, so this one is not blamed for it.
                other = self.s.val(
                    "SELECT 1 FROM job WHERE id!=? AND json_extract(ctx_json,'$.merge_sha')=?",
                    job["id"],
                    commit,
                )
                return ("success" if other else state), bad
        return "pending", []

    def fixed_since(self, job, bad):
        """Whether the default branch passes again: every check this merge broke passed on a later commit, and
        nothing failed on it or after it. A commit that did not run those checks proves nothing."""
        repo = self.repo(job)
        repo.fetch()
        later = repo.m(
            "rev-list",
            "--first-parent",
            f"{job['ctx']['merge_sha']}..{repo.default}",
        )
        for commit in later.split()[:20]:
            state = self.gh.ci(job["full_name"], commit)[0]
            if state == "failure":
                return False
            if state == "success":
                if {n for n, _ in bad} <= self.gh.passed(job["full_name"], commit):
                    return True
        return False

    def blame(self, job):
        """Record once that a merge broke the default branch, and suspend every rule that let it through."""
        s, sha = self.s, job["ctx"]["merge_sha"]
        if job["ctx"].get("broke") == sha:
            return
        with s.tx():
            s.set_ctx(job["id"], broke=sha)
            s.event("main_broken", job["id"], sha=sha)
            if self.main_rule(job) and job["ctx"].get("redo", 0) < MAX_REDO:
                return  # reverted and built again, so the rules stay
            for rule_id in rules_of(job):
                policy.suspend_for(
                    s,
                    rule_id,
                    f"{job['full_name']} PR #{job['pr_number']} broke the default branch",
                )

    def broke_main(self, job, bad, fixed=False):
        s = self.s
        with s.tx():
            s.set_ctx(job["id"], watch_until=None)
            broke = (
                f"{job['full_name']}: PR #{job['pr_number']} broke {', '.join(n for n, _ in bad)[:120]} on the "
                "default branch"
            )
            if fixed:
                s.send(
                    f"mended-{job['id']}",
                    "notify",
                    text=f"{broke} while I was not watching. A later commit passes, so I did not pause merges.",
                )
                return
            paused = s.val("SELECT paused FROM repo WHERE id=?", job["repo_id"])
            if paused != BROKE:
                s.meta(f"pause_before:{job['repo_id']}", paused or "")
            s.update("repo", job["repo_id"], paused=BROKE)
            did = s.ask(
                f"{broke}. I paused merges there.",
                [
                    {
                        "label": "Revert it",
                        "action": f"revert:{job['ctx']['merge_sha']}",
                    },
                    {"label": "Keep it and resume", "action": "resume_repo"},
                ],
                "Revert it",
                "main_broken",
                {"repo": job["full_name"], "paths": [], "job": job["id"]},
                repo_id=job["repo_id"],
            )
            if rule := self.main_rule(job):
                s.update("decision", did, rule_id=rule["id"])
                why = (
                    "The check failed again on a second run, or could not be run again."
                )
                self.answer(did, "Revert it", "decider", why)
                s.send(
                    f"reverting-{did}",
                    "notify",
                    text=f"{broke}. {why} I am reverting it, and merges there wait until it is fixed.",
                )
                return
            s.send(f"question-{did}", "question", decision=did)

    def watch_reverts(self):
        """Someone undoing a merge that a rule allowed means the rule was wrong."""
        s = self.s
        if not self.due("reverts", 600):
            return
        for j in s.all(
            "SELECT id FROM job WHERE state='done' AND state_since>? "
            "AND COALESCE(json_extract(ctx_json,'$.rule_id'), json_extract(ctx_json,'$.rule_ids[0]')) IS NOT NULL "
            "AND json_extract(ctx_json,'$.merge_sha') IS NOT NULL AND json_extract(ctx_json,'$.reverted') IS NULL",
            s.now() - 14 * 86400,
        ):
            try:
                self.check_revert(s.job(j["id"]))
            except GitHubError as e:
                if e.retry_at:
                    raise
                self.gh_error("watch_reverts", e)
            except (GitError, OSError, subprocess.SubprocessError) as e:
                s.event("step_error", j["id"], step="watch_reverts", error=str(e)[:400])

    def check_revert(self, job):
        s, ctx = self.s, job["ctx"]
        if not rules_of(job) or not ctx.get("merge_sha") or ctx.get("reverted"):
            return
        repo = self.repo(job)  # may fetch, so only once there is something to check
        repo.fetch()
        if not repo.reverted(job["ctx"]["merge_sha"], job["pr_number"]):
            return
        if ctx.get("broke") == ctx["merge_sha"] and self.main_rule(job):
            s.set_ctx(
                job["id"], reverted=True
            )  # Foreman's own revert, dealt with there
            return
        what = f"{job['full_name']}: PR #{job['pr_number']} was reverted"
        with s.tx():
            s.set_ctx(job["id"], reverted=True)
            for rule in rules_of(job):
                policy.suspend_for(s, rule, what)
                said = policy.describe(
                    s, s.one("SELECT * FROM policy_rule WHERE id=?", rule)
                )
                did = s.ask(
                    f"{what}. A rule let it merge, so I suspended that rule: {said} Turn it back on?",
                    [
                        {"label": "Keep it off", "action": "none"},
                        {"label": "Turn it back on", "action": f"rule_on:{rule}"},
                    ],
                    "Keep it off",
                    "other",
                    {"repo": job["full_name"], "paths": []},
                    repo_id=job["repo_id"],
                )
                s.send(f"question-{did}", "question", decision=did)

    def dependency_prs(self):
        """Dependabot updates merge on green CI. A major version is a question."""
        s = self.s
        path = self.home / "state" / "snapshot.json"
        if s.meta("paused") or not self.due("deps", 300) or not path.exists():
            return
        for r in json.loads(path.read_text())["repos"]:
            repo = s.one(
                "SELECT * FROM repo WHERE full_name=? AND enabled=1 AND paused IS NULL",
                r["full_name"],
            )
            for p in r["prs"] if repo else ():
                key = f"dep:{r['full_name']}#{p['number']}"
                if p["author"] != "dependabot[bot]" or s.meta(key):
                    continue
                try:
                    # A cancelled run shows as a failure here, and nothing else would ever run it again.
                    if p["ci"] == "failure" and p.get("sha"):
                        state, bad = self.gh.ci(r["full_name"], p["sha"])
                        if state == "cancelled":
                            self.cut_short(r["full_name"], p["sha"], bad)
                    if p["ci"] != "success":
                        continue
                    self.dependency_pr(repo, p, key)
                except GitHubError as e:
                    s.event(
                        "dependency_failed",
                        repo=r["full_name"],
                        pr=p["number"],
                        error=str(e)[:200],
                    )
                    if e.retry_at:
                        self.gh_error("deps", e)
                        return

    def dependency_pr(self, repo, p, key):
        """Merge one update, ask about it, or leave it open. The key is set only once that has happened."""
        s, name, n = self.s, repo["full_name"], p["number"]
        pr = self.gh.pr(name, n)
        if (
            pr["state"] != "open"
            or (pr["head"].get("repo") or {}).get("full_name") != name
        ):
            return
        sha = pr["head"]["sha"]
        # Only this commit is passed over: a rebased update gets another look.
        passed_over = f"dep-skipped:{name}#{n}"
        if s.meta(passed_over) == sha:
            return
        # The snapshot that said CI passes may be older than this commit.
        state, bad = self.gh.ci(name, sha)
        if state == "skipped":
            s.meta(passed_over, sha)
            s.send(
                f"dep-skipped-{name}#{n}-{sha}",
                "notify",
                text=f"{name} PR #{n}: CI skipped every check, so nothing tested this update. I left it open.",
            )
        elif state == "cancelled":
            # A run cancelled before it had a job does not show as a failure in the snapshot.
            self.cut_short(name, sha, bad)
        if state != "success":
            return
        files = self.gh.pr_files(name, n)
        workflows = [x for x in files if "workflow_change" in policy.categories([x])]
        other = [x for x in files if x not in workflows and not policy.is_manifest(x)]
        if not files or other:
            s.meta(key, s.now())
            s.event("dependency_skipped", repo=name, pr=n, files=other[:10])
            return
        f = {"repo": name, "paths": sorted(files), "categories": ["dependency"]}
        m = re.search(r"from v?(\d+)[\w.]* to v?(\d+)", pr["title"])
        rule = policy.find_rule(s, "dependency", f, repo["id"])
        major = (not m or m[1] != m[2]) and not (rule and rule["action"] == "decide")
        always = bool(rule and rule["action"] == "ask")
        if workflows or major or always or self.high_risk(name):
            what = (
                "workflow update"
                if workflows
                else "major update"
                if major
                else "dependency update"
                if always
                else "update in a high risk repository"
            )
            with s.tx():
                s.meta(key, s.now())
                did = s.ask(
                    f"{name}: merge the {what} in PR #{n}? {pr['title']}. CI passes.",
                    [
                        {"label": "Merge it", "action": f"merge_pr:{n}:{sha}"},
                        {"label": "Leave it open", "action": "none"},
                    ],
                    "Leave it open" if workflows else "Merge it",
                    "workflow_change" if workflows else "dependency",
                    f,
                    repo_id=repo["id"],
                )
                s.send(f"question-{did}", "question", decision=did)
            return
        self.hold()
        self.gh.merge(name, n, sha, pr["title"])
        s.meta(key, s.now())
        s.event("dependency_merged", repo=name, pr=n)

    def limits(self):
        """Nothing sits past its time limit in silence."""
        s, now = self.s, self.s.now()
        if not self.due("limits", 60):
            return
        for j in s.all(
            "SELECT job.*, full_name, enabled, paused FROM job JOIN repo ON repo.id=repo_id WHERE state IN "
            "('ready','building','verifying','reviewing','fixing','merging') AND enabled=1"
        ):
            limit = self.cfg["state_limit"][j["state"]]
            if now - j["state_since"] <= limit:
                continue
            if j["state"] == "merging" and (j["paused"] or s.meta("paused")):
                continue
            # Raised again after another whole limit, so a job the doctor retried cannot go quiet for good.
            stamp = f"late:{j['id']}:{j['state']}:{j['state_since']}"
            last = s.meta(stamp)
            if last and now - int(last) <= limit:
                continue
            s.meta(stamp, now)
            why = s.meta(f"why:{j['id']}") or "no reason recorded"
            s.event("late", j["id"], state=j["state"], limit=limit, why=why)
            job = s.job(j["id"])
            # Waiting for a CI system to run cut-short checks is not the job's fault, however long it takes.
            cut = s.meta(f"cut:{job['full_name']}@{job['ctx'].get('head')}")
            if j["state"] == "ready":
                s.send(
                    f"late-{j['id']}-{j['state_since']}",
                    "notify",
                    text=f"{short(job)} has not started for {(now - j['state_since']) // 3600} hours: {why}",
                )
            if (
                j["state"] in ("verifying", "merging")
                and not job["ctx"].get("pending")
                and not self.working(job["id"])
                and not cut
            ):
                self.doctor(
                    job,
                    "late",
                    f"{j['state']} took more than {limit // 60} minutes. {why}",
                )
            # The owner knows of a pause, and cut_short tells of the other.
            elif j["state"] != "ready" and not cut and not s.meta("paused"):
                # No doctor for this one, so the owner hears of it, once a day.
                reason = job["wait_reason"] or why
                if self.working(job["id"]):  # then wait_reason is only how it got here
                    reason = "a worker is still running"
                    if ended := s.val(
                        "SELECT error_class FROM attempt WHERE job_id=? AND ended_at>=? AND error_class IS NOT NULL "
                        "ORDER BY id DESC LIMIT 1",
                        job["id"],
                        j["state_since"],
                    ):
                        reason += f", and the one before it failed ({ended})"
                s.send(
                    f"late-{j['id']}-{j['state']}-{now // budgets.DAY}",
                    "notify",
                    text=f"{short(job)} has been {j['state']} for {(now - j['state_since']) // 3600} hours: "
                    f"{reason}",
                )
        self.revert_left_paused()
        for d in s.all(
            "SELECT * FROM decision WHERE answer IS NULL AND decided_by IS NULL"
        ):
            job = s.job(d["job_id"]) if d["job_id"] else None
            if job and job["state"] != "needs_decision":
                continue
            if not job and asked.with_decider(d):
                asked.too_late(s, d)
                continue
            age = now - d["asked_at"]
            n = 0 if age < 14400 else 1 + (age - 14400) // 86400
            if n:
                s.send(f"question-{d['id']}-again-{n}", "question", decision=d["id"])

    def revert_left_paused(self):
        """A revert job can end without merging anything, and only its merge lifts the pause by itself."""
        for j in self.s.all(
            "SELECT job.id, full_name FROM job JOIN repo ON repo.id=repo_id WHERE state='done' AND paused=? "
            "AND json_extract(ctx_json,'$.revert') IS NOT NULL AND json_extract(ctx_json,'$.merge_sha') IS NULL "
            # Only a revert of this break: an older one says nothing about it.
            "AND state_since>=(SELECT coalesce(max(asked_at),0) FROM decision "
            "WHERE category='main_broken' AND decision.repo_id=repo.id)",
            BROKE,
        ):
            self.s.send(
                f"revert-closed-{j['id']}",
                "notify",
                text=f"The revert job for {j['full_name']} ended without merging anything, so merges there stay "
                f"paused. Once its default branch is good, run: foreman resume {j['full_name'].split('/')[1]}",
            )

    # ---------- starting work ----------

    def revisit(self):
        """Try parked jobs again that no person stopped. From the second time on, a fresh builder rethinks the change."""
        from . import inbox

        s = self.s
        if self.due("merged_by_hand", 3600):
            # Those that are not tried again. Their pull request can still be merged.
            for row in s.all(
                "SELECT job.id FROM job JOIN repo ON repo.id=repo_id WHERE state='parked' AND enabled=1 "
                "AND pr_number IS NOT NULL AND json_extract(ctx_json,'$.again_at') IS NULL"
            ):
                self.beat()
                try:
                    self.merged_by_hand(s.job(row["id"]))
                except GitHubError as x:
                    if x.retry_at:
                        raise  # GitHub asked everyone to pause
                    self.gh_error("merged_by_hand", x)
        for row in s.all(
            "SELECT job.id FROM job JOIN repo ON repo.id=repo_id WHERE state='parked' AND enabled=1 "
            "AND json_extract(ctx_json,'$.again_at')<=? ORDER BY job.priority, job.id LIMIT 3",
            s.now(),
        ):
            job = s.job(row["id"])
            n = job["ctx"].get("revisits", 0) + 1
            # Set first, so one that raises waits an hour and does not hold up the others.
            s.set_ctx(job["id"], again_at=s.now() + 3600)
            if self.merged_by_hand(job):
                continue
            with s.tx():
                if n > 1:
                    s.set_ctx(
                        job["id"],
                        feedback=f"This job has stopped {n} times. Do not repeat the last approach. Find out why it "
                        "stopped, and choose a different design if the design is at fault.\n"
                        + prompts.fence("why it stopped", job["wait_reason"] or "")
                        + "\n"
                        + (job["ctx"].get("feedback") or ""),
                    )
                inbox.do_retry(self, {"by": "foreman"}, job["id"], switch=n > 1)
                s.set_ctx(job["id"], revisits=n, again_at=None)
                s.event("revisit", job["id"], n=n, why=job["wait_reason"])

    def merged_by_hand(self, job):
        """Whether a person merged this stopped job's pull request, which finishes it. The sync sees that only when
        the issue closes, and a revert has no issue."""
        if not job["pr_number"]:
            return False
        try:
            pr = self.gh.pr(job["full_name"], job["pr_number"])
        except GitHubError as x:
            if x.status != 404:
                raise
            return False
        if not pr.get("merged"):
            return False
        goals.kill_attempts(self, "job_id", job["id"], "its pull request was merged")
        self.withdraw(job["id"])
        self.merged(job, pr.get("merge_commit_sha"))
        return True

    def leftovers(self):
        """Kill what jobs left running in their folders, outside their worker's process group."""
        if not self.due("leftovers", 900):
            return
        attempts = self.s.all(
            "SELECT job_id, goal_id, role FROM attempt WHERE state IN ('starting','running')"
        )
        live = {
            f"job-{a['job_id']}" if a["job_id"] else f"goal-{a['goal_id']}"
            for a in attempts
        }
        # A test clone is in use only while the job's tests run, whatever else the job is doing.
        testing = {f"check-{a['job_id']}" for a in attempts if a["role"] == "verify"}

        def doomed(where):
            if check := re.match(r"check-\d+(?=-)", where):
                return check[0] not in testing
            return bool(re.fullmatch(r"(job|goal)-\d+", where)) and where not in live

        self.kill_orphans(doomed)

    def host_busy(self):
        if os.getloadavg()[1] > self.cfg["load_factor"] * (os.cpu_count() or 4):
            return "the Mac is under heavy load"
        if self.cfg["min_free_mb"] and sys.platform == "darwin":
            out = subprocess.run(
                ["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=10
            ).stdout
            size = int((re.search(r"page size of (\d+)", out) or [0, 16384])[1])
            n = sum(
                int(x)
                for x in re.findall(
                    r"Pages (?:free|inactive|speculative|purgeable):\s+(\d+)", out
                )
            )
            if n and n * size // 2**20 < self.cfg["min_free_mb"]:
                return "the Mac is low on memory"
        return None

    def live(self, verify=False):
        op = "=" if verify else "!="
        return self.s.val(
            f"SELECT count(*) FROM attempt WHERE state IN ('starting','running') AND provider{op}'local'"
        )

    def start_work(self):
        s = self.s
        paused = s.meta("paused")
        if paused:
            return
        if disk_low(self.home):
            if self.due("disk", 3600):
                s.send(
                    f"disk-{s.now() // 86400}",
                    "notify",
                    urgent=True,
                    text="Disk space is low, so I am not starting new work.",
                )
            return
        self.canaries()
        asked.start(self)
        self.check_spike()
        busy = self.host_busy()
        order = {
            "merging": 0,
            "reviewing": 1,
            "fixing": 2,
            "verifying": 3,
            "building": 4,
            "ready": 5,
        }
        rows = s.all(
            "SELECT job.id, job.state, job.priority, job.repo_id, repo.enabled FROM job JOIN repo ON repo.id=repo_id "
            "WHERE job.state IN ('ready','building','verifying','reviewing','fixing','merging')"
        )
        rows.sort(key=lambda r: (order[r["state"]], r["priority"], r["id"]))
        for r in rows:
            self.beat()
            self.hold()
            job = s.job(r["id"])
            if job["state"] not in order:
                continue  # an earlier job in this round parked it
            try:
                why = self.try_start(job, busy)
                s.db.execute("DELETE FROM meta WHERE k=?", (f"broken:{job['id']}",))
            except sqlite3.OperationalError:
                raise
            except Exception as e:
                outage = isinstance(e, (OSError, Unreachable))
                if isinstance(e, GitHubError):
                    if e.retry_at:
                        raise  # GitHub asked everyone to pause
                    self.gh_error("start_work", e)
                    outage = not 400 <= e.status < 500
                # One broken job must not stop the others from starting.
                why = f"could not start: {type(e).__name__}: {e}"[:500]
                s.event("step_error", job["id"], step="start_work", error=why)
                first = int(s.meta(f"broken:{job['id']}") or s.now())
                s.meta(f"broken:{job['id']}", first)
                if s.now() - first > 3600 and not outage:
                    self.park(s.job(job["id"]), why)
                    continue
            if why:
                s.meta(f"why:{job['id']}", why)
                if s.val("SELECT state FROM job WHERE id=?", job["id"]) != "waiting":
                    s.update("job", job["id"], wait_reason=why)
        goals.start(self, busy)

    def check_spike(self):
        """Pause new builds for the day when it uses three times the usual tokens, unless the owner said to go on."""
        s, day = self.s, self.s.now() // budgets.DAY
        over = budgets.spike(s, self.cfg)
        if not over or s.meta("spike_ok") == str(day):
            self.spike = None
            return
        used, average = (n / 1e6 for n in over)
        self.spike = "today's token use is at least three times the last week's average"
        s.send(
            f"spike-{day}",
            "notify",
            urgent=True,
            text=f"Today's token use, {used:.0f}M, is at least three times the last week's average of {average:.0f}M a "
            "day. I start no new builds until tomorrow (UTC). Work under way finishes. To go on today: foreman resume",
        )

    def blocked(self, job, busy):
        s = self.s
        if job["ctx"].get("held"):
            return "the rest of the plan is still being filed"
        if self.spike and job["state"] == "ready" and not job["ctx"].get("revert"):
            return self.spike
        if job["paused"] and job["state"] == "ready" and job["priority"] > 1:
            return f"repository paused: {job['paused']}"
        dep = s.one(
            "SELECT job.title, job.issue_number FROM job_dep JOIN job ON job.id=needs_job_id WHERE job_id=? AND state!='done'",
            job["id"],
        )
        if dep:
            return f"waits for #{dep['issue_number'] or dep['title']}"
        if job["state"] == "ready" and not job["ctx"].get("revert"):
            limit = (
                self.repo_cfg(job["full_name"]).get("max_active")
                or self.cfg["repo_max_active"]
            )
            n = s.val(
                f"SELECT count(*) FROM job WHERE repo_id=? AND state IN ({','.join('?' * len(ACTIVE))})",
                job["repo_id"],
                *ACTIVE,
            )
            triaging = s.val(
                "SELECT count(*) FROM attempt JOIN job ON job.id=job_id WHERE repo_id=? AND role='triage' AND "
                "attempt.state IN ('starting','running')",
                job["repo_id"],
            )
            if n + triaging >= limit:
                return f"{n + triaging} jobs already run in this repository"
            for o in s.all(
                f"SELECT id, files_json, issue_number FROM job WHERE repo_id=? AND state IN ({','.join('?' * len(ACTIVE))})",
                job["repo_id"],
                *ACTIVE,
            ):
                both = set(job["files"]) & set(json.loads(o["files_json"]))
                if both:
                    return f"#{o['issue_number']} is changing {sorted(both)[0]}"
        return busy

    def try_start(self, job, busy):
        """Start the next attempt for a job. Returns the reason when it can't."""
        s, ctx = self.s, job["ctx"]
        if self.working(job["id"]):
            return None
        role = ctx.get("pending")
        if not role:
            role = {
                "ready": "triage" if not job["acceptance"] else "builder",
                "building": "builder",
                "fixing": "builder",
                "reviewing": "reviewer",
                "merging": None,
                "verifying": "verify"
                if ctx.get("verified") != ctx.get("head")
                else None,
            }[job["state"]]
        if role is None:
            return None
        if role == "reviewer":
            # Ask first whether this change needs a review at all; it may be documentation or already reviewed.
            self.check_review(job)
            if s.val("SELECT state FROM job WHERE id=?", job["id"]) != "reviewing":
                return None
        why = None if role == "split" else self.blocked(job, busy)
        if why:
            parked = job["state"] == "ready" and s.val(
                "SELECT 1 FROM job_dep JOIN job ON job.id=needs_job_id WHERE job_id=? AND state='parked'",
                job["id"],
            )
            if parked:
                why += BEHIND_PARKED
                s.move(job["id"], "waiting", why, wake_at=s.now() + 3600)
            return why
        if (
            job["enabled"]
            and job["state"] == "ready"
            and job["issue_number"]
            and not job["goal_id"]
            and not s.meta(f"owned_at:{job['full_name']}")
        ):
            self.poll_at.pop("sync", None)
            return "waiting for the first read of this repository since it was enabled"
        if not job["enabled"]:
            if not ctx.get("shadowed"):
                s.set_ctx(job["id"], shadowed=True)
                s.event(
                    "would_start",
                    job["id"],
                    role=role,
                    repo=job["full_name"],
                    issue=job["issue_number"],
                )
            return "watching only: Foreman does not own this repository yet"
        if role == "split":
            goals.split(self, job, ctx["parts"])
            return None
        if role == "verify":
            return self.start_verify(job)
        if self.live() >= self.cfg["max_workers"]:
            return "all worker slots are in use"
        avoid = ctx.get("built_by") if role == "reviewer" else ctx.get("avoid")
        fixing = job["state"] in ("fixing", "reviewing")
        provider, reasons = budgets.pick(
            s,
            self.cfg,
            role,
            avoid,
            ctx.get("provider") if role == "builder" else None,
            fixing,
            api=ctx.get("no_api") != ctx.get("head"),
        )
        if (
            role == "builder"
            and ctx.get("provider")
            and provider
            and provider != ctx["provider"]
        ):
            if "busy" in str(budgets.available(s, ctx["provider"], role, fixing)):
                return "its model has no free worker"
        if not provider:
            text = "; ".join(f"{p}: {w}" for p, w in reasons.items())
            if all("busy" not in w and "canary" not in w for w in reasons.values()):
                s.move(job["id"], "waiting", text, wake_at=budgets.next_reset(s))
            return text
        if self.start_model(job, role, provider) is False:
            return self.try_start(s.job(job["id"]), busy)  # choose again, at once
        return None

    def ensure_checkout(self, job):
        """The job's folder at the right commit. It is rebuilt only when the branch moved without the worker."""
        s, ctx, repo = self.s, job["ctx"], self.repo(job)
        work = self.work_dir(job["id"])
        # A worker or test may have left a link or a file here. It is never followed.
        if work.is_symlink() or (work.exists() and not work.is_dir()):
            work.unlink()
        at = ctx.get("head") or job["base_sha"]
        # Until the builder has work in the folder, it starts from the default branch as it is now.
        unstarted = (
            not ctx.get("head")
            and not ctx.get("keep_files")
            and (job["state"] == "ready" or not work.exists())
        )
        if unstarted or not at or not repo.has(at):
            main = repo.fetch()
            branch = (
                job["branch"]
                or f"foreman/{job['issue_number'] or 'x' + str(job['id'])}-{slug(job['title'])}"
            )
            s.update("job", job["id"], base_sha=main, branch=branch)
            job["branch"], job["base_sha"], at = branch, main, ctx.get("head") or main
        if ctx.get("merge_parent") and ctx.get("head"):
            at = repo.conflicted(at, ctx["merge_parent"])[0]
        if not work.exists() or (
            ctx.get("checkout") != at and not ctx.get("keep_files")
        ):
            if work.exists():
                # The checkout replaces the folder, and then nothing says who was in it.
                self.kill_orphans({work.name}.__contains__)
            repo.checkout(work, at, job["branch"])
            s.set_ctx(job["id"], checkout=at)
        return work

    def review_prompt(self, job, api, title, issue):
        """(prompt, token cap) for a review. The prompt is None when the API cannot take this one."""
        s, ctx = self.s, job["ctx"]
        repo = self.repo(job)
        # The API model cannot read on past a cut, so it gets the whole diff or none.
        limit = {"limit": sys.maxsize} if api else {}
        old, cap = ctx.get("reviewed"), None
        if (
            old
            and repo.has(old)
            and s.val(
                "SELECT 1 FROM review WHERE job_id=? AND head_sha=?", job["id"], old
            )
        ):
            found = s.val(
                "SELECT findings_json FROM review WHERE job_id=? AND head_sha=?",
                job["id"],
                old,
            )
            scope = (
                "This is a follow-up review. Check only that each earlier finding is fixed and that the new changes are correct.\n"
                + prompts.fence("earlier findings", found)
            )
            if ctx.get("dispute"):
                scope += (
                    "\nThe builder changed nothing and gives the answer below. Drop each finding it answers and "
                    "keep the rest.\n" + prompts.fence("builder answer", ctx["dispute"])
                )
            diff, cap = (
                repo.delta(old, ctx["head"], **limit),
                self.cfg["token_cap"]["rereview"],
            )
        else:
            scope, diff = FIRST_REVIEW, repo.diff(repo.default, ctx["head"], **limit)
        fields = review_fields(job, title, issue, scope)
        if api:
            return self.api_review(job, repo, fields, diff), cap
        return reviewer_text(fields, diff), cap

    def start_model(self, job, role, provider):
        s, ctx, name = self.s, job["ctx"], job["full_name"]
        title, issue = quoted(job)
        session, resume, cap, risk = None, False, None, worker_risk(job)
        work = self.ensure_checkout(job)
        ctx = s.job(job["id"])["ctx"]
        if role == "triage":
            others = s.all(
                "SELECT issue_number, title FROM job WHERE repo_id=? AND id!=? AND state!='done' LIMIT 40",
                job["repo_id"],
                job["id"],
            )
            text = triage_text(job, "\n".join(notes_of(ctx)), others)
        elif role == "builder":
            if job["state"] == "ready":
                s.move(job["id"], "building", "a worker is free")
                s.send(
                    self.key(job, "pickup"),
                    "pickup",
                    repo=name,
                    number=job["issue_number"],
                )
            resume = bool(ctx.get("session")) and ctx.get("provider") == provider
            session = ctx.get("session") if resume else None
            feedback = ctx.get("feedback") or ""
            if resume and feedback:
                text = (
                    "The controller needs another change on the same job. Same rules and same JSON output as before.\n\n"
                    + feedback
                )
            else:
                text = prompts.render(
                    "builder",
                    repo=name,
                    number=job["issue_number"] or "",
                    title=title,
                    issue=issue,
                    plan=ctx.get("plan") or "Use the issue.",
                    files=", ".join(job["files"]) or "whatever the issue needs",
                    acceptance="\n".join(job["acceptance"]) or "the repository's tests",
                    extra="\n".join(notes_of(ctx))
                    + (
                        "\nThe folder already holds earlier work on this job. Known problem:\n"
                        + feedback
                        if feedback
                        else ""
                    ),
                )
        elif role == "reviewer":
            api = provider == budgets.API
            try:
                text, cap = self.review_prompt(job, api, title, issue)
            except (GitError, OSError, subprocess.SubprocessError, ValueError) as e:
                if not api:
                    raise
                # Only the kind of error: its message holds repository text.
                why = f"could not gather the change: {type(e).__name__}"
                s.event("api_skipped", job["id"], why=why)
                text = None
            if text is None:
                s.set_ctx(job["id"], no_api=ctx["head"])
                return False
        elif role == "decider":
            d = s.one(
                "SELECT * FROM decision WHERE job_id=? AND answer IS NULL ORDER BY id DESC",
                job["id"],
            )
            if not d:
                s.set_ctx(job["id"], pending=None)
                return
            # A change in several categories is decided under the guidance of each one's rule.
            f = json.loads(d["facts_json"])
            cats = policy.deciding(s, d["category"], f, job["repo_id"])
            rules = [policy.find_rule(s, c, f, job["repo_id"]) for c in cats]
            said = "\n".join(
                dict.fromkeys(r["guidance"] for r in rules if r and r["guidance"])
            )
            # Guidance can hold an option label a model wrote, so it is fenced like the rest.
            guide = (
                "The owner's guidance for this kind of question:\n"
                + prompts.fence("guidance", said)
                if said
                else ""
            )
            text = prompts.render(
                "decider",
                repo=name,
                title=title,
                issue=issue,
                question=prompts.fence("question", d["question"]),
                options=prompts.fence(
                    "options",
                    json.dumps([o["label"] for o in json.loads(d["options_json"])]),
                ),
                recommended="The agent recommends: "
                + prompts.fence("recommended", d["recommended"])
                if d["recommended"]
                else "No listed option was recommended.",
                guidance=guide,
            )
        else:
            last = s.one(
                "SELECT log_path FROM attempt WHERE job_id=? AND role!='doctor' ORDER BY id DESC",
                job["id"],
            )
            tail = ""
            if last and last["log_path"]:
                for f in ("stderr.txt", "events.jsonl"):
                    p = Path(last["log_path"]) / f
                    tail += p.read_text(errors="replace")[-3000:] if p.exists() else ""
            text = prompts.render(
                "doctor",
                repo=name,
                title=title,
                issue=issue,
                state=job["state"],
                failure=ctx.get("failure"),
                evidence=prompts.fence(
                    "evidence", (ctx.get("evidence") or "") + "\n" + tail
                ),
            )
        self.launch(
            role,
            provider,
            text,
            work,
            job=job,
            session=session,
            resume=resume,
            risk=risk,
            fresh=bool(ctx.get("fresh")),
            cap=cap,
        )
        s.set_ctx(job["id"], keep_files=None)

    def fill_submodules(self, repo, work, job):
        """Put the submodules of a test clone in place, as CI does. Only from repositories Foreman runs: a change must
        not get its tests to show what is in another one. The folder of any other stays empty."""
        for path, name, sha in repo.submodules(job["ctx"]["head"]):
            rows = self.s.all(
                "SELECT full_name, default_branch FROM repo WHERE full_name=? AND enabled=1",
                name,
            )
            inner = self.repo(rows[0]) if rows else None
            if inner and not inner.has(sha):
                inner.fetch()
            if inner and inner.has(sha):
                inner.checkout(work / path, sha, inner.default)
            else:
                self.s.event("submodule_skipped", job["id"], path=path, repo=name)

    def start_verify(self, job):
        if self.live(verify=True) >= self.cfg["max_verify"]:
            return "waiting for a test slot"
        ctx, repo = job["ctx"], self.repo(job)
        self.ensure_checkout(job)
        rc = self.repo_cfg(job["full_name"])
        if not job["acceptance"] + rc.get("checks", []):
            self.park(job, "there is no command to verify this change with")
            return None
        # A new clone each time, under a name no earlier worker may write to. So the tests run on the commit and
        # nothing else, and what they change is never seen by a model or committed.
        self.drop_checks(job["id"])
        (self.home / "work").mkdir(parents=True, exist_ok=True)
        work = Path(
            tempfile.mkdtemp(prefix=f"check-{job['id']}-", dir=self.home / "work")
        )
        repo.checkout(work, ctx["head"], job["branch"])
        setup, offline = rc.get("setup"), []
        if setup is None:
            setup, offline = setup_steps(work)
        # After the setup steps were chosen: CI does not install what a submodule's own lock files name.
        self.fill_submodules(repo, work, job)
        cache = self.verify_cache(job["id"])

        def cmd(rd):
            rd.mkdir(parents=True, exist_ok=True)
            spec = {
                "work": str(work),
                "setup": setup,
                "commands": offline
                + [command_in(a) for a in job["acceptance"]]
                + rc.get("checks", []),
                "cache": str(cache),
                "ports": [self.cfg["web_port"]],
                "sandbox": self.cfg["sandbox"],
                "timeout": 1800,
            }
            (rd / "verify.json").write_text(json.dumps(spec))
            return [
                sys.executable,
                "-I",
                str(Path(__file__).parent / "verify_run.py"),
                str(rd / "verify.json"),
            ]

        self.launch("verify", "local", "", work, job=job, local=cmd)
        return None

    def canaries(self):
        s = self.s
        for p in s.all("SELECT name FROM provider WHERE breaker='half_open'"):
            if budgets.live(s, p["name"]) or s.val(
                "SELECT 1 FROM attempt a WHERE role='canary' AND provider=? AND (state IN ('starting','running') "
                "OR EXISTS (SELECT 1 FROM meta WHERE k='apply:'||a.id))",
                p["name"],
            ):
                continue
            prompt = "Reply with ok set to true. Do nothing else."
            if p["name"] == budgets.API and not budgets.room(s, self.cfg, prompt):
                continue
            cwd = self.home / "work" / "canary"
            cwd.mkdir(parents=True, exist_ok=True)
            self.launch("canary", p["name"], prompt, cwd)


def as_text(entry):
    return json.dumps(entry, sort_keys=True)


def setup_steps(work):
    """(commands to run online, commands to run offline) that install what a checkout's lock files name."""
    online, offline = [], []
    if (work / "package-lock.json").exists() and not (work / "node_modules").exists():
        # Install with no package scripts while online; build native parts with the network off.
        online += ["npm ci --ignore-scripts --no-audit --no-fund", NODE_HEADERS]
        offline += ["npm rebuild || true"]
    # Packages in folders below, as in web/. An acceptance command that installs them itself then finds each one in the
    # cache. A lock file that fails to install must not stop the commands that never need it.
    for where in folders_with(work, "package-lock.json"):
        if where == Path() or (work / where / "node_modules").exists():
            continue
        npm = f"npm --prefix {shlex.quote(f'./{where}')}"
        failed = shlex.quote(f"foreman setup: npm ci failed in {where}")
        online += [f"{npm} ci --ignore-scripts --no-audit --no-fund || echo {failed}"]
        if NODE_HEADERS not in online:
            online += [NODE_HEADERS]
        offline += [f"{npm} rebuild || true"]
    if (work / "uv.lock").exists():
        online += UV_ONLINE
        offline += UV_OFFLINE
    elif list(work.glob("requirements*.txt")):
        online += [PIP_ONLINE]
        offline += [PIP_OFFLINE]
    for where in folders_with(work, "Cargo.lock"):
        manifest = shlex.quote(str(where / "Cargo.toml"))
        online += [CARGO_ONLINE.format(manifest=manifest)]
    return online, offline


def folders_with(work, name):
    """The folders of a checkout, down to two levels, that hold a file of this name. A link is not followed: it could
    lead out of the checkout, and the commands would then name folders of the owner's."""
    found = []
    for depth in ("", "*/", "*/*/"):
        for path in sorted(work.glob(depth + name)):
            where = path.parent.relative_to(work)
            inside = path.parent.resolve() == work.resolve() / where
            if inside and "node_modules" not in where.parts:
                found.append(where)
    return found


def saved_pid(run_dir):
    """The pid the worker's wrapper wrote, for one whose row never got it."""
    path = run_dir / "pid"
    return int(path.read_text().strip() or 0) or None if path.exists() else None


def sweep(pid, run_dir):
    """Kill whatever a finished worker left running, such as a server a test started."""
    # killpg(0) would be Foreman's own group, and a reused number would be somebody else's.
    if pid and not workers.reused(pid, run_dir):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)


# The replay suite builds its prompts with these too, so it compares what Foreman would really send.


def quoted(job):
    """(title, issue) of a job, fenced as data."""
    return (
        prompts.fence("title", job["title"]),
        prompts.fence(f"issue {job['issue_number'] or ''}", job["body"]),
    )


def worker_risk(job):
    facts = job["ctx"].get("facts") or {}
    return "high" if facts.get("risk") == "high" else job["risk"]


def triage_text(job, notes, others, folder=prompts.DIR):
    title, issue = quoted(job)
    return prompts.render(
        "triage",
        folder,
        repo=job["full_name"],
        number=job["issue_number"] or "",
        title=title,
        issue=issue + "\n" + (notes or ""),
        others=prompts.fence(
            "other issues",
            "\n".join(f"#{o['issue_number']} {o['title']}" for o in others),
        ),
    )


def review_fields(job, title, issue, scope):
    return {"repo": job["full_name"], "title": title, "issue": issue, "scope": scope}


def reviewer_text(fields, diff, folder=prompts.DIR):
    """The review prompt for a model that can read the checkout."""
    return prompts.render(
        "reviewer",
        folder,
        **fields,
        access=CAN_READ,
        diff=prompts.fence("diff", diff),
    )


def usable_triage(r):
    needs = {"build": "acceptance", "split": "split", "ask": "question"}
    return r["action"] in ("close", "leave") or bool(r.get(needs.get(r["action"], "")))


def blocking(review):
    return [f for f in review["findings"] if f["priority"] != "P3"]


def as_written(job, issue):
    """The issue's title and body for its job. Where GitHub holds only the neutralized copy of what the job already
    has, the job keeps its own, so that a builder reads names and commands as they were written."""
    return {
        k: job[k]
        if policy.neutral(job[k]).strip() == policy.neutral(issue[k] or "").strip()
        else policy.readable(issue[k])
        for k in ("title", "body")
    }


def notes_of(ctx):
    """What was already decided on a job, oldest first. An older database holds it as one string."""
    notes = ctx.get("notes") or []
    return [notes] if isinstance(notes, str) else notes


def rules_of(job):
    """Every learned rule that let this job through."""
    ctx = job["ctx"]
    return sorted({ctx.get("rule_id"), *ctx.get("rule_ids", ())} - {None})


def useless(role, result):
    """Why an answer that fits its schema still cannot be acted on, or None."""
    if role == "triage" and not usable_triage(result):
        return "triage gave no usable plan"
    if role == "reviewer" and result["verdict"] == "changes" and not blocking(result):
        return "the review asked for changes and named none"
    return None


def short(job):
    name = job["full_name"].split("/")[1]
    return (
        f"{name} #{job['issue_number']} ({job['title'][:80]})"
        if job["issue_number"]
        else f"{name}: {job['title'][:80]}"
    )


def command_in(text):
    """An acceptance line is a command, but a model may write a sentence around one: `npm test` passes. A line that
    may hold a second command is left as it is, so it fails and no check is skipped unseen."""
    found = re.fullmatch(r"`([^`]+)`[.,:]?(?:\s+[A-Za-z][^`&|;]*)?", text.strip())
    return found[1] if found else text


def declared(path, patterns):
    import fnmatch

    if not patterns:
        return True
    return any(
        path == p or fnmatch.fnmatch(path, p) or path.startswith(p.rstrip("/*") + "/")
        for p in patterns
    )


def disk_low(path, floor=5 * 2**30):
    path = Path(path)
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free < floor
