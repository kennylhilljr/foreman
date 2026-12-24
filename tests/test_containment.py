"""What a worker or a test leaves behind must not reach Foreman's own git, another job or the owner's files."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from foreman import workers
from foreman.engine import PIP_FILTER, PIP_OFFLINE, PIP_ONLINE, setup_steps
from foreman.git import GitError, Repo
from foreman.verify_run import profile
from tests.harness import BUILD, REPO, Case, git

ROOT = Path(__file__).resolve().parent.parent


class Checkouts(Case):
    def repo(self):
        repo = Repo(self.cfg, self.gh, REPO, "main")
        return repo, repo.fetch()

    def with_submodule(self):
        """main holds a submodule at lib, pointing at its own first commit."""
        bare, first = self.gh.repos[REPO], self.gh.sha(REPO)
        with tempfile.TemporaryDirectory() as tmp:
            git("clone", "-q", bare, tmp)
            git("update-index", "--add", "--cacheinfo", f"160000,{first},lib", cwd=tmp)
            git("commit", "-q", "-m", "submodule", cwd=tmp)
            git("push", "-q", "origin", "main", cwd=tmp)
        return first

    def test_git_never_runs_a_command_from_a_submodule_folder(self):
        inner = self.with_submodule()
        repo, head = self.repo()
        work, marker = self.tmp / "work", self.tmp / "ran"
        repo.checkout(work, head, "foreman/1-x")
        store = work / "store"
        git("clone", "-q", "--bare", self.gh.repos[REPO], store)
        git("--git-dir", store, "update-ref", "--no-deref", "HEAD", inner)
        hook = self.tmp / "hook.sh"
        hook.write_text(f"#!/bin/sh\necho x > '{marker}'\n")
        hook.chmod(0o755)
        for key, value in (("core.bare", "false"), ("core.fsmonitor", hook)):
            git("--git-dir", store, "config", key, value)
        (work / "lib").mkdir(exist_ok=True)
        (work / "lib" / ".git").write_text("gitdir: ../store\n")
        (work / "src/a.txt").write_text("two\n")
        sha = repo.collect(work, [head], "change")
        self.assertFalse(marker.exists(), "a command from the worker ran")
        self.assertEqual(repo.m("show", f"{sha}:src/a.txt"), "two\n")
        self.assertIn(f"160000 commit {inner}\tlib", repo.m("ls-tree", sha))

    def test_a_link_in_place_of_the_job_folder_is_not_committed(self):
        repo, head = self.repo()
        outside, work = self.tmp / "outside", self.tmp / "work"
        outside.mkdir()
        (outside / "private.txt").write_text("private")
        work.symlink_to(outside)
        with self.assertRaises(GitError):
            repo.collect(work, [head], "change")
        repo.checkout(work, head, "foreman/1-x")
        self.assertFalse(work.is_symlink())
        self.assertEqual([p.name for p in outside.iterdir()], ["private.txt"])

    def test_a_checkout_is_built_away_from_where_workers_write(self):
        repo, head = self.repo()
        work = self.tmp / "work"
        repo.checkout(work, head, "foreman/1-x")
        seen, real = [], repo.git

        def watched(*args, **kw):
            seen.extend(args)
            return real(*args, **kw)

        repo.git = watched
        repo.checkout(work, head, "foreman/1-x")
        self.assertNotIn(str(work), seen)

    def test_a_checkout_cut_off_halfway_is_not_left_in_place(self):
        repo, head = self.repo()
        work, real = self.tmp / "work", repo.git

        def cut(*args, **kw):
            if "checkout" in args:
                raise GitError("stopped")
            return real(*args, **kw)

        repo.git = cut
        with self.assertRaises(GitError):
            repo.checkout(work, head, "foreman/1-x")
        self.assertFalse(work.exists())
        self.assertEqual(list(repo.dir.parent.glob("tmp-*")), [])

    def test_the_index_is_built_where_tests_cannot_write(self):
        repo, head = self.repo()
        work = self.tmp / "work"
        repo.checkout(work, head, "foreman/1-x")
        seen, real = [], repo.m

        def watched(*args, **kw):
            seen.append((kw.get("env") or {}).get("GIT_INDEX_FILE"))
            return real(*args, **kw)

        repo.m = watched
        repo.collect(work, [head], "change")
        for index in filter(None, seen):
            self.assertEqual(Path(index).parent.parent, repo.dir.parent)
        self.assertTrue(any(seen))


class Jobs(Case):
    def built(self):
        """A job whose builder has pushed, and the spec its tests would be run with."""
        self.number = self.gh.issue(REPO, "A")
        self.enable()
        self.plan("builder", BUILD)
        specs, real = [], self.e.launch

        def launch(role, *args, **kw):
            if role != "verify":
                return real(role, *args, **kw)
            kw["local"](self.tmp / "spec")
            specs.append(json.loads((self.tmp / "spec" / "verify.json").read_text()))
            # What a process the builder left behind might do while the tests run.
            job = self.job(self.number)
            (self.e.work_dir(job["id"]) / "src/a.txt").write_text("changed later\n")

        self.e.launch = launch
        self.until(lambda: specs)
        return self.job(self.number), specs[0]

    def test_tests_run_on_a_new_clone_with_a_cache_of_their_own(self):
        job, spec = self.built()
        work = Path(spec["work"])
        self.assertNotEqual(work, self.e.work_dir(job["id"]))
        self.assertTrue(work.name.startswith(f"check-{job['id']}-"), work)
        self.assertEqual((work / "src/a.txt").read_text(), "two\n")
        self.assertEqual(spec["cache"], str(self.e.verify_cache(job["id"])))
        self.assertNotEqual(spec["cache"], str(self.e.job_cache(job["id"])))
        self.assertEqual(spec["ports"], [self.cfg["web_port"]])
        self.e.drop_folders(job["id"])
        self.assertFalse(work.exists())

    def test_a_link_in_place_of_the_job_folder_is_removed(self):
        job, _ = self.built()
        outside, work = self.tmp / "outside", self.e.work_dir(job["id"])
        outside.mkdir()
        work.rename(self.tmp / "moved")
        work.symlink_to(outside)
        self.e.ensure_checkout(job)
        self.assertFalse(work.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_secret_in_test_output_is_not_sent_to_the_builder(self):
        job, _ = self.built()
        token = "ghp_" + "a1B2" * 9
        bad = {"command": "t", "code": 1, "tail": f"token {token}"}
        self.e.on_verify(job, None, {"ok": False, "results": [bad]})
        self.assertNotIn(token, self.job(self.number)["ctx"]["feedback"])


class Folders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()

    def verify(self, command, **spec):
        work = self.dir / "work"
        work.mkdir(exist_ok=True)
        spec = {"work": str(work), "commands": [command], **spec}
        spec |= {"sandbox": False, "timeout": 60}
        (self.dir / "verify.json").write_text(json.dumps(spec))
        script = ROOT / "foreman/verify_run.py"
        r = subprocess.run(
            [sys.executable, "-I", str(script), str(self.dir / "verify.json")],
            capture_output=True,
            text=True,
            env=workers.clean_env({"path": os.environ["PATH"]}),
        )
        return json.loads(r.stdout.splitlines()[-1])

    def test_a_link_in_place_of_the_cache_is_not_followed(self):
        outside, cache = self.dir / "outside", self.dir / "cache"
        outside.mkdir()
        cache.symlink_to(outside)
        r = self.verify('echo x > "$XDG_CACHE_HOME/f"', cache=str(cache))
        self.assertTrue(r["ok"], r)
        self.assertFalse(cache.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])

    def test_npm_uses_the_real_git_whatever_the_checkout_says(self):
        r = self.verify('echo "$npm_config_git"')
        self.assertTrue(r["results"][0]["tail"].strip().endswith("/git"), r)

    def test_uv_credentials_are_not_among_the_readable_folders(self):
        secret = ".local/share/uv/credentials"
        for folder in workers.TOOLCHAINS:
            self.assertFalse(secret == folder or secret.startswith(folder + "/"))


class Profile(unittest.TestCase):
    """The text of the macOS profile. tests/test_sandbox.py runs commands under it."""

    def text(self, network):
        work, own, cache = Path("/w"), Path("/o"), Path("/c")
        return profile(work, own, cache, network, (18789, 9999))

    def test_setup_has_a_network_rule_too(self):
        online = self.text(True)
        self.assertIn("(deny network*)", online)
        self.assertIn('(remote tcp "*:443")', online)
        self.assertNotIn("*:443", self.text(False))
        for text in (online, self.text(False)):
            self.assertIn('(deny network-outbound (remote ip "localhost:9999"))', text)
            self.assertIn('(deny network-bind (local ip "localhost:9999"))', text)

    def test_nothing_else_may_be_asked_to_act_for_a_command(self):
        for rule in ("lsopen", "appleevent-send", "job-creation"):
            self.assertIn(f"(deny {rule})", self.text(False))
        self.assertIn("com.apple.pasteboard.1", self.text(False))


class Requirements(unittest.TestCase):
    def test_nothing_local_is_built_while_the_network_is_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "more.txt").write_text(
                "-e .\nrich==13.0 \\\n  --hash=sha256:ab\n"
            )
            (Path(tmp) / "requirements.txt").write_text(
                ".\n-e .\n./pkg\npkg/\n-e git+https://host/x\nx @ file:///tmp/x\nx.tar.gz\nx.whl\n"
                "--no-binary :all:\npytest -e .\n-r more.txt\n"
                "pytest>=8  # tests\nuvicorn[standard]\nsix; python_version < '4'\n"
                "--extra-index-url https://index.example/simple\n"
            )
            r = subprocess.run(
                [sys.executable, "-I", "-c", PIP_FILTER, "requirements.txt"],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                r.stdout.splitlines(),
                [
                    "rich==13.0",
                    "pytest>=8",
                    "uvicorn[standard]",
                    "six; python_version < '4'",
                    "--extra-index-url https://index.example/simple",
                ],
            )
            self.assertEqual(setup_steps(Path(tmp)), ([PIP_ONLINE], [PIP_OFFLINE]))
        self.assertNotIn('-r "$f" || true; done; }', PIP_ONLINE)
        self.assertIn("--no-index", PIP_OFFLINE)


if __name__ == "__main__":
    unittest.main()
