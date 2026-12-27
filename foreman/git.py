"""Git with untrusted checkouts. Foreman keeps its own mirror of each repository and never runs git inside a worker's
.git folder, so hooks or config a worker leaves behind can't run with a token."""

import contextlib
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

NAME = "openclaw-ops-assist[bot]"
MAIL = "openclaw-ops-assist[bot]@users.noreply.github.com"
BRANCH = re.compile(r"^foreman/[a-z0-9][a-z0-9-]{0,80}$")
ON_GITHUB = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?")


class GitError(Exception):
    pass


class Conflict(GitError):
    pass


class Unreachable(GitError):
    """A fetch or push that failed on the way, so trying later can work."""


NETWORK = re.compile(
    r"could not resolve|unable to access|couldn't connect|connection|timed out|early eof|hung up|rpc failed"
    r"|could not read from remote|returned error: 5\d\d|internal server error|ssl",
    re.I,
)


def without_co_author(message, co_author):
    """The message without the lines that are this person's Co-authored-by trailer."""
    line = rf"(?m)^(?i:co-authored-by):[ \t]*{re.escape(co_author)}[ \t\r]*(?:\n|$)"
    return re.sub(line, "", message)


def co_authored(message, co_author):
    """The message ending in one Co-authored-by trailer for this person, or as it is when there is nobody to name."""
    if not co_author:
        return message
    said = without_co_author(message, co_author).rstrip()
    return f"{said}\n\nCo-authored-by: {co_author}".lstrip()


class Repo:
    POLL, LIMIT = (
        30,
        600,
    )  # seconds between progress reports, and before a call is given up

    def __init__(self, cfg, gh, full_name, default, temps=None):
        """temps is where private folders are made, for a caller that is not the daemon: see clear_temps."""
        self.cfg, self.gh, self.name, self.default = cfg, gh, full_name, default
        self.beat = getattr(gh, "beat", lambda: None)
        self.dir = Path(cfg["home"]) / "git" / (full_name.replace("/", "__") + ".git")
        self.temps = Path(temps) if temps else self.dir.parent

    def git(self, *args, token=None, env=None, check=True, data=None):
        e = {
            "PATH": self.cfg["path"],
            "HOME": os.environ.get("HOME", "/"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": NAME,
            "GIT_AUTHOR_EMAIL": MAIL,
            "GIT_COMMITTER_NAME": NAME,
            "GIT_COMMITTER_EMAIL": MAIL,
        }
        pre = [
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "credential.helper=",
            "-c",
            "gc.auto=0",
        ]
        fds = ()
        if token:
            # Through an inherited pipe: another process of this user can read an environment, but not a pipe.
            fd, w = os.pipe()
            os.write(w, token.encode())
            os.close(w)
            fds = (fd,)
            pre += [
                "-c",
                f'credential.helper=!f(){{ [ "$1" = get ] || exit 0; echo username=x-access-token; echo "password=$(cat /dev/fd/{fd})"; }}; f',
            ]
        e.update(env or {})
        remote = next((a for a in ("fetch", "push") if a in args), None)
        try:
            r = self.run([self.cfg["bin"]["git"], *pre, *args], e, data, fds)
        except subprocess.TimeoutExpired:
            kind = Unreachable if remote else GitError
            raise kind(
                f"git {remote or args[0]}: no answer in {self.LIMIT} s"
            ) from None
        finally:
            for fd in fds:
                os.close(fd)
        if check and r.returncode:
            said = (r.stderr or r.stdout).strip()
            kind = Unreachable if remote and NETWORK.search(said) else GitError
            raise kind(f"git {remote or (args[0] if args else '')}: {said[:400]}")
        return r.stdout if check else r

    def run(self, cmd, env, data, fds):
        """Like subprocess.run, reporting progress while a slow command is still going."""
        p = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            errors="replace",
            pass_fds=fds,
        )
        end = time.monotonic() + self.LIMIT
        with p:
            try:
                while True:
                    try:
                        out, err = p.communicate(data, timeout=self.POLL)
                        return subprocess.CompletedProcess(cmd, p.returncode, out, err)
                    except subprocess.TimeoutExpired:
                        data = None  # communicate keeps what is left to write
                        if time.monotonic() >= end:
                            raise
                        self.beat()
            except BaseException:
                p.kill()
                raise

    def m(self, *args, **kw):
        return self.git(f"--git-dir={self.dir}", *args, **kw)

    def _token(self, access):
        url = self.gh.remote(self.name)
        return url, (
            self.gh.token(self.name, contents=access)
            if url.startswith("https://")
            else None
        )

    def fetch(self):
        """Update the mirror. Returns the default branch's commit."""
        if not (self.dir / "HEAD").exists():
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            self.git("init", "-q", "--bare", str(self.dir))
        url, tok = self._token("read")
        self.m(
            "fetch",
            "-q",
            "--prune",
            "--no-tags",
            url,
            "+refs/heads/*:refs/heads/*",
            token=tok,
        )
        return self.rev(self.default)

    def rev(self, name):
        return self.m("rev-parse", "--verify", f"{name}^{{commit}}").strip()

    def has(self, name):
        return (
            self.m(
                "rev-parse", "-q", "--verify", f"{name}^{{commit}}", check=False
            ).returncode
            == 0
        )

    def private(self):
        """A temporary folder, by default beside the mirrors. No worker or test command can write there."""
        return tempfile.TemporaryDirectory(
            dir=self.temps, prefix="tmp-", ignore_cleanup_errors=True
        )

    def checkout(self, dest, commit, branch):
        """A fresh, separate clone for a worker, with no remote it could push to.

        It is made in a private folder and moved into place when complete. A process an earlier worker left behind can
        still write to dest, so Foreman never runs git there, and a clone cut off halfway is never found at dest.
        """
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.private() as tmp:
            new, old = Path(tmp) / "new", Path(tmp) / "old"
            self.git(
                "clone",
                "-q",
                "--no-hardlinks",
                "--no-checkout",
                str(self.dir),
                str(new),
            )
            for args in (
                ("checkout", "-q", "-B", branch, commit),
                ("config", "user.name", NAME),
                ("config", "user.email", MAIL),
                ("remote", "set-url", "origin", "https://invalid.example/"),
            ):
                self.git("-C", str(new), *args)
            if dest.is_symlink() or dest.exists():
                os.rename(dest, old)  # a link moves as itself
            os.rename(new, dest)

    def submodules(self, commit):
        """[(folder, "owner/name" or None when it is not on GitHub, commit)] for what a commit holds as submodules."""
        links = {
            row.split("\t", 1)[1]: row.split()[2]
            for row in self.m("ls-tree", "-r", "-z", commit).split("\0")
            if row.startswith("160000 ")
        }
        if not links:
            return []
        said = self.m(
            "config", "--blob", f"{commit}:.gitmodules", "-z", "--list", check=False
        ).stdout
        modules = {}
        for entry in said.split("\0"):
            key, _, value = entry.partition("\n")
            name, _, field = key.rpartition(".")
            modules.setdefault(name, {})[field] = value
        urls = {m.get("path"): m.get("url", "") for m in modules.values()}
        found = {path: ON_GITHUB.fullmatch(urls.get(path, "")) for path in links}
        return [(p, found[p] and found[p][1], sha) for p, sha in links.items()]

    def collect(self, checkout, parents, message, date=None, base=None):
        """Commit the worker's files from outside its .git. Returns None when nothing changed. base is the commit the
        folder was made from, when that is not the first parent."""
        if os.path.islink(checkout) or not os.path.isdir(checkout):
            raise GitError("the job folder was replaced by something else")
        start = base or parents[0]
        # git runs status inside a submodule folder, with the settings it finds there, which the worker wrote. So no
        # submodule is looked at, and each stays as the starting commit has it.
        subs = [
            row.split("\t", 1)[1]
            for row in self.m("ls-tree", "-r", "-z", start).split("\0")
            if row.startswith("160000 ")
        ]
        for sub in subs:
            if replaced(Path(checkout), sub):
                raise GitError(
                    f"the change removes, replaces or puts files in the submodule {sub!r}, which Foreman cannot "
                    "commit. Make it an empty folder again."
                )
        skip = [f":(exclude,literal){sub}" for sub in subs]
        with self.private() as tmp:
            env = {
                "GIT_INDEX_FILE": str(Path(tmp) / "index"),
                "GIT_WORK_TREE": str(checkout),
            }
            self.m("read-tree", start, env=env)
            added = self.m("add", "-A", "--", ".", *skip, env=env, check=False)
            # git only warns about a folder it cannot open, and leaves out what is in it.
            if added.returncode or "could not open directory" in added.stderr:
                raise GitError(f"git add: {added.stderr.strip()[:400]}")
            tree = self.m("write-tree", env=env).strip()
        if (
            tree == self.m("rev-parse", f"{parents[0]}^{{tree}}").strip()
            and len(parents) == 1
        ):
            return None
        links = [
            l
            for l in self.m("diff-tree", "-r", start, tree).splitlines()
            if l.split()[1] == "160000"
        ]
        if links:
            raise GitError("the change adds or moves a submodule")
        args = [x for p in parents for x in ("-p", p)]
        when = (
            {
                "GIT_AUTHOR_DATE": f"@{date} +0000",
                "GIT_COMMITTER_DATE": f"@{date} +0000",
            }
            if date
            else None
        )
        message = co_authored(message, self.cfg["co_author"])
        return self.m("commit-tree", tree, *args, "-m", message, env=when).strip()

    def changed(self, base, head):
        """[(path, lines)] for what the branch adds on top of the merge base."""
        out = self.m("diff", "--numstat", "--no-renames", "-z", f"{base}...{head}")
        rows = []
        for piece in out.split("\0"):
            if piece:
                a, d, path = piece.split("\t", 2)
                rows.append(
                    (path, (int(a) if a != "-" else 0) + (int(d) if d != "-" else 0))
                )
        return rows

    def diff(self, base, head, limit=400_000, text=False):
        """limit=None keeps everything; text=True shows binary files as text."""
        extra = ["--text"] if text else []
        out = self.m(
            "diff", "--no-ext-diff", "--no-textconv", *extra, f"{base}...{head}"
        )
        if limit is None or len(out) <= limit:
            return out
        return out[:limit] + "\n[diff cut here; read the files for the rest]\n"

    def reverted(self, sha, number):
        """Whether a later commit on the default branch says it undoes this merge."""
        log = self.m("log", "--format=%B", f"{sha}..{self.default}")
        return f"This reverts commit {sha}" in log or bool(
            re.search(rf"^Reverts \S+#{number}\b", log, re.M)
        )

    def delta(self, old, new, limit=400_000):
        """What changed since old, leaving out what arrived from the default branch."""
        base = self.m("merge-base", self.default, new).strip()
        since = self.conflicted(old, base)[0]
        out = self.m("diff", "--no-ext-diff", "--no-textconv", since, new)
        if len(out) <= limit:
            return out
        return out[:limit] + "\n[diff cut here; read the files for the rest]\n"

    def patch_id(self, base, head):
        """A digest of the change itself, byte for byte. Only where the hunks sit and the ids of whole files are left
        out, because merging the default branch moves both without touching the change. Read from a file, since text
        output would hide line ending and encoding changes. git patch-id is not used: it ignores whitespace."""
        with tempfile.TemporaryDirectory(dir=self.dir.parent) as tmp:
            out = Path(tmp) / "diff"
            self.m(
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--binary",
                f"--output={out}",
                f"{base}...{head}",
            )
            data = out.read_bytes()
        data = re.sub(rb"(?m)^index [0-9a-f]+\.\.[0-9a-f]+.*\n", b"", data)
        data = re.sub(rb"(?m)^@@ [^\n]*\n", b"@@\n", data)
        return hashlib.sha256(data).hexdigest()

    def binary(self, base, head):
        """Changed files that a diff shows only as "Binary files differ"."""
        out = self.m(
            "diff",
            "--numstat",
            "--no-renames",
            "--diff-filter=d",
            "-z",
            f"{base}...{head}",
        )
        return [p.split("\t", 2)[2] for p in out.split("\0") if p.startswith("-\t-\t")]

    def contains(self, ancestor, head):
        return (
            self.m(
                "merge-base", "--is-ancestor", ancestor, head, check=False
            ).returncode
            == 0
        )

    def merge_main(self, head):
        """Bring the default branch into the work branch with a merge commit, so no push ever needs force."""
        main = self.rev(self.default)
        r = self.m("merge-tree", "--write-tree", "--name-only", head, main, check=False)
        if r.returncode == 1:
            raise Conflict("\n".join(r.stdout.splitlines()[1:12]))
        if r.returncode:
            raise GitError(r.stderr[:300])
        return self.m(
            "commit-tree",
            r.stdout.split()[0],
            "-p",
            head,
            "-p",
            main,
            "-m",
            co_authored(f"Merge {self.default}", self.cfg["co_author"]),
        ).strip()

    def conflicted(self, head, main):
        """(commit, files, notes): main merged into head with the conflict markers left in, for a builder to resolve.
        The commit is never pushed. The same two commits always give the same one."""
        # -z gives the names as they are; without it git quotes unusual ones and they match no file.
        r = self.m(
            "merge-tree", "--write-tree", "--name-only", "-z", head, main, check=False
        )
        if r.returncode not in (0, 1):
            raise GitError(r.stderr[:300])
        listing, _, rest = r.stdout.partition("\0\0")
        tree, *files = listing.rstrip("\0").split("\0")
        # Each note is: how many paths, those paths, its kind, its text.
        fields, said, i = rest.split("\0"), [], 0
        while i < len(fields) and fields[i].isdigit():
            i += int(fields[i]) + 3
            said.append(fields[i - 1])
        notes = "".join(said)
        date = self.m("log", "-1", "--format=%ct", main).strip()
        when = {
            "GIT_AUTHOR_DATE": f"@{date} +0000",
            "GIT_COMMITTER_DATE": f"@{date} +0000",
        }
        commit = self.m(
            "commit-tree", tree, "-p", head, "-m", "Conflicted merge", env=when
        ).strip()
        return commit, files, notes.strip()

    def paths_between(self, old, new):
        out = self.m("diff", "--name-only", "--no-renames", "-z", old, new)
        return {p for p in out.split("\0") if p}

    def push(self, commit, branch):
        if not BRANCH.match(branch) or branch == self.default:
            raise GitError(f"refusing to push to {branch}")
        url, tok = self._token("write")
        self.m(
            "push", "-q", "--no-verify", url, f"{commit}:refs/heads/{branch}", token=tok
        )
        self.m("update-ref", f"refs/heads/{branch}", commit)

    def has_ci(self):
        r = self.m(
            "ls-tree",
            "-r",
            "-z",
            "--name-only",
            self.default,
            ".github/workflows",
            check=False,
        )
        for f in r.stdout.split("\0"):
            if f.endswith((".yml", ".yaml")) and re.search(
                r"pull_request\b", self.m("show", f"{self.default}:{f}")
            ):
                return True
        return False


def clear_temps(home):
    """Remove what a daemon that was killed left in its private folders. Only for a daemon that holds the lock and has
    made no folder yet: only the daemon makes them here, and any other caller passes Repo its own temps. No link is
    followed."""
    for path in (Path(home) / "git").glob("tmp-*"):
        if path.name.endswith(".git"):
            continue  # the mirror of a repository whose owner's name starts with tmp-
        remove_tree(path)


def remove_tree(path):
    """Delete a folder that a worker or test could write to, or whatever was left in its place. A link goes, not what
    it points to. Returns whether nothing is left."""
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path, ignore_errors=True)
        if os.path.lexists(path):
            unlock(path)  # a test can leave a folder it made read-only
            shutil.rmtree(path, ignore_errors=True)
    return not os.path.lexists(path)


def unlock(folder):
    """Give the owner back what deleting a tree needs on each folder in it. No link is followed."""
    todo = [str(folder)]
    while todo:
        path = todo.pop()
        with contextlib.suppress(OSError):
            mode = os.lstat(path).st_mode
            if stat.S_ISDIR(mode):
                os.chmod(path, stat.S_IMODE(mode) | stat.S_IRWXU)
                with os.scandir(path) as entries:
                    todo += [e.path for e in entries]


def replaced(work, sub):
    """Whether a submodule's folder is gone or holds anything. An empty one is how every clone starts, and what is put
    in it would not be committed. Only the file system is read: git in there would run the folder's own settings."""
    path = work
    try:
        for part in sub.split("/"):
            path = path / part
            if path.is_symlink() or not path.is_dir():
                return True
        names = os.listdir(path)
    except OSError as e:
        # A GitError goes back to the builder. An OSError would be waited out as an outage, for ever.
        raise GitError(
            f"the submodule folder {sub!r} cannot be read ({e.strerror}). Put it back as an empty folder."
        ) from None
    return bool(names)


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-") or "work"
