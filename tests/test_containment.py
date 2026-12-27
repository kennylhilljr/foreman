"""What a worker or a test leaves behind must not reach Foreman's own git, another job or the owner's files."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from foreman import daemon, goals, web, workers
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

    # As if a process filled the folder after it was looked at: git add has to keep out of it by itself.
    @mock.patch("foreman.git.replaced", return_value=False)
    def test_git_never_runs_a_command_from_a_submodule_folder(self, _):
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

    def test_removing_or_replacing_a_submodule_is_refused(self):
        self.with_submodule()
        repo, head = self.repo()
        work = self.tmp / "work"
        repo.checkout(work, head, "foreman/1-x")
        (work / "src/a.txt").write_text("two\n")
        self.assertTrue(repo.collect(work, [head], "an empty submodule is fine"))
        (work / "lib").rmdir()
        with self.assertRaisesRegex(GitError, "submodule 'lib'"):
            repo.collect(work, [head], "deleted")
        (work / "lib").write_text("a file now\n")
        with self.assertRaisesRegex(GitError, "submodule 'lib'"):
            repo.collect(work, [head], "a file")
        (work / "lib").unlink()
        (work / "lib").mkdir()
        (work / "lib" / "code.py").write_text("x = 1\n")
        with self.assertRaisesRegex(GitError, "submodule 'lib'"):
            repo.collect(work, [head], "plain files")

    def test_a_merge_may_bring_in_a_submodule_from_the_default_branch(self):
        repo, head = self.repo()
        inner = self.with_submodule()
        main, work = repo.fetch(), self.tmp / "work"
        prepared = repo.conflicted(head, main)[0]
        repo.checkout(work, prepared, "foreman/1-x")
        (work / "src/a.txt").write_text("two\n")
        sha = repo.collect(work, [head, main], "merge", base=prepared)
        self.assertIn(f"160000 commit {inner}\tlib", repo.m("ls-tree", sha))

    def test_work_committed_inside_a_submodule_folder_is_not_dropped(self):
        self.with_submodule()
        repo, head = self.repo()
        work = self.tmp / "work"
        repo.checkout(work, head, "foreman/1-x")
        git("init", "-q", work / "lib")
        (work / "lib" / "code.py").write_text("x = 1\n")
        git("add", "code.py", cwd=work / "lib")
        git("commit", "-q", "-m", "inside", cwd=work / "lib")
        (work / "src/a.txt").write_text("two\n")
        with self.assertRaisesRegex(GitError, "submodule 'lib'.*empty folder"):
            repo.collect(work, [head], "change")

    def test_a_new_folder_that_cannot_be_read_is_not_left_out(self):
        repo, head = self.repo()
        work = self.tmp / "work"
        repo.checkout(work, head, "foreman/1-x")
        (work / "new").mkdir()
        (work / "new" / "code.py").write_text("x = 1\n")
        (work / "src/a.txt").write_text("two\n")
        (work / "new").chmod(0)
        self.addCleanup((work / "new").chmod, 0o755)
        with self.assertRaisesRegex(GitError, "could not open directory"):
            repo.collect(work, [head], "change")

    def test_a_submodule_folder_that_cannot_be_read_is_refused(self):
        self.with_submodule()
        repo, head = self.repo()
        work = self.tmp / "work"
        repo.checkout(work, head, "foreman/1-x")
        (work / "lib").chmod(0)
        self.addCleanup((work / "lib").chmod, 0o755)
        with self.assertRaisesRegex(GitError, "submodule folder 'lib' cannot be read"):
            repo.collect(work, [head], "change")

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

    def with_shared(self):
        """main holds the first commit of another repository as a submodule at lib."""
        shared = "me/shared"
        self.gh.add_repo(shared, {"tool.txt": "first\n"})
        first = self.gh.sha(shared)
        self.gh.commit(shared, {"tool.txt": "second\n"})
        with tempfile.TemporaryDirectory() as tmp:
            git("clone", "-q", self.gh.repos[REPO], tmp)
            Path(tmp, ".gitmodules").write_text(
                '[submodule "lib"]\n\tpath = lib\n'
                f"\turl = https://github.com/{shared}.git\n"
            )
            git("add", ".gitmodules", cwd=tmp)
            git("update-index", "--add", "--cacheinfo", f"160000,{first},lib", cwd=tmp)
            git("commit", "-q", "-m", "submodule", cwd=tmp)
            git("push", "-q", "origin", "main", cwd=tmp)
        return shared

    def test_tests_find_the_submodules_in_place(self):
        self.enable(self.with_shared())
        job, spec = self.built()
        tool = Path(spec["work"]) / "lib" / "tool.txt"
        self.assertEqual(tool.read_text(), "first\n")
        # The builder's own folder stays empty, since nothing in there can be committed.
        self.assertEqual(os.listdir(self.e.work_dir(job["id"]) / "lib"), [])

    def test_a_submodule_from_a_repository_foreman_does_not_run_stays_empty(self):
        self.with_shared()
        _, spec = self.built()
        self.assertEqual(os.listdir(Path(spec["work"]) / "lib"), [])
        self.assertEqual(self.events("submodule_skipped")[0]["path"], "lib")

    def test_clones_and_caches_go_when_a_job_ends_without_a_merge(self):
        number = self.gh.issue(REPO, "A")
        self.enable()
        # A migration is tested and reviewed, then waits for the owner.
        risky = {"extra_files": ["migrations/**"]}
        self.plan("builder", {"files": {"migrations/1.sql": "x\n"}, "result": risky})
        self.until(self.state_is(number, "needs_decision"))
        self.step()
        job = self.job(number)["id"]
        self.assertTrue(self.job(number)["ctx"]["verified"])
        folders = (self.e.work_dir(job), self.e.verify_cache(job))
        self.assertEqual(list(self.home.glob("work/check-*")), [])
        self.assertTrue(folders[1].exists())
        del self.gh.issues[(REPO, number)]
        self.until(self.state_is(number, "done"))
        self.step()
        for folder in (*folders, self.e.job_cache(job)):
            self.assertFalse(folder.exists(), folder)
        self.assertEqual(self.gh.merges, [])

    def test_a_test_clone_with_a_read_only_folder_is_removed(self):
        clone, outside = self.home / "work" / "check-99-x", self.tmp / "outside"
        outside.mkdir()
        (clone / "locked" / "inner").mkdir(parents=True)
        (clone / "locked" / "inner" / "f").write_text("x")
        (clone / "locked" / "link").symlink_to(outside)
        for folder in (outside, clone / "locked" / "inner", clone / "locked"):
            folder.chmod(0o555)
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.tmp)])
        self.e.tidy()
        self.assertFalse(clone.exists())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o555, "a link was followed")

    def done_job(self):
        number = self.gh.issue(REPO, "A")
        self.enable()
        jid = self.job(number)["id"]
        self.s.db.execute("UPDATE job SET state='done' WHERE id=?", (jid,))
        return jid

    def test_a_folder_that_stays_is_recorded_once_and_left_alone(self):
        jid = self.done_job()
        for folder in (self.e.work_dir(jid), self.home / "work" / "check-99-x"):
            folder.mkdir(parents=True)
        with (
            mock.patch("foreman.git.shutil.rmtree"),
            mock.patch.object(self.e, "kill_orphans") as looked,
        ):
            self.e.tidy()
            self.e.tidy()
            self.e.drop_folders(jid)
        self.assertEqual(
            self.events("stuck_folder"),
            [{"folder": "work/check-99-x"}, {"folder": f"work/job-{jid}"}],
        )
        self.assertEqual(looked.call_count, 1)
        rows = self.s.all(
            "SELECT job_id FROM event WHERE kind='stuck_folder' ORDER BY id"
        )
        self.assertEqual([r["job_id"] for r in rows], [None, jid])
        shown = web.state(self.cfg)["health"]["errors"]
        self.assertIn("stuck_folder", [r["kind"] for r in shown])

    def test_a_finished_jobs_folders_are_removed_even_when_locked_or_swapped(self):
        jid = self.done_job()
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        work, cache = self.e.work_dir(jid), self.e.job_cache(jid)
        for folder in (work, cache):
            (folder / "locked").mkdir(parents=True)
            (folder / "locked" / "f").write_text("x")
            (folder / "locked").chmod(0o555)
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.tmp)])
        swapped = self.e.verify_cache(jid)
        swapped.parent.mkdir(parents=True)
        swapped.symlink_to(outside)
        self.e.tidy()
        for folder in (work, cache, swapped):
            self.assertFalse(os.path.lexists(folder), folder)
        self.assertTrue((outside / "keep").exists())
        self.assertEqual(self.events("stuck_folder"), [])

    def test_what_runs_in_a_job_folder_is_killed_before_it_is_removed(self):
        jid = self.done_job()
        work, seen = self.e.work_dir(jid), []

        def looked(doomed):
            seen.append((doomed(work.name), work.exists()))

        with mock.patch.object(self.e, "kill_orphans", looked):
            for remove in (self.e.tidy, lambda: self.e.drop_folders(jid)):
                work.mkdir(parents=True)
                remove()
                self.assertFalse(work.exists())
        self.assertEqual(seen, [(True, True), (True, True)])

    def test_what_runs_in_a_folder_is_killed_before_a_new_checkout_replaces_it(self):
        job, _ = self.built()
        work, seen = self.e.work_dir(job["id"]), []
        (work / "old").write_text("x")
        self.s.set_ctx(job["id"], checkout="old", keep_files=None)

        def looked(doomed):
            seen.append((doomed(work.name), (work / "old").exists()))

        with mock.patch.object(self.e, "kill_orphans", looked):
            self.e.ensure_checkout(self.s.job(job["id"]))
        self.assertEqual(seen, [(True, True)])
        self.assertFalse((work / "old").exists())

    def test_the_old_shared_caches_go_once_no_test_runs(self):
        job, _ = self.built()
        old, new = self.home / "cache" / "me__demo", self.e.job_cache(job["id"])
        for folder in (old, new):
            folder.mkdir(parents=True, exist_ok=True)
        aid, fence = self.s.start_attempt(
            "verify", "local", "local", self.e.host, 3600, job_id=job["id"]
        )
        self.e.tidy()
        self.assertTrue(old.exists())
        self.s.finish_attempt(aid, fence, "failed", "start", {})
        self.e.tidy()
        self.assertEqual((old.exists(), new.exists()), (False, True))

    def test_a_folder_stays_while_nobody_can_say_what_runs_in_it(self):
        jid = self.done_job()
        work, cache = self.e.work_dir(jid), self.e.job_cache(jid)
        for folder in (work, cache):
            folder.mkdir(parents=True)
        late = subprocess.TimeoutExpired("lsof", 60)
        with mock.patch("foreman.engine.workers.orphans", side_effect=late):
            self.e.tidy()
        self.assertEqual((work.exists(), cache.exists()), (True, False))
        self.assertEqual([e["step"] for e in self.events("step_error")], ["remove"])
        self.e.tidy()
        self.assertFalse(work.exists())

    def test_a_folder_is_not_replaced_while_nobody_can_say_what_runs_in_it(self):
        job, _ = self.built()
        old = self.e.work_dir(job["id"]) / "old"
        old.write_text("x")
        self.s.set_ctx(job["id"], checkout="old", keep_files=None)
        with mock.patch(
            "foreman.engine.workers.orphans", side_effect=OSError("no answer")
        ):
            with self.assertRaises(OSError):
                self.e.ensure_checkout(self.s.job(job["id"]))
        self.assertTrue(old.exists())

    def test_a_failed_lookup_is_not_taken_for_an_empty_one(self):
        listed = subprocess.CompletedProcess([], 0, "7 1\n", "")
        silent = subprocess.CompletedProcess([], 1, "", "")
        failures = (
            [subprocess.TimeoutExpired("ps", 30)],
            [listed, subprocess.TimeoutExpired("lsof", 60)],
            [listed, silent],
        )
        for answers in failures:
            with mock.patch("foreman.workers.subprocess.run", side_effect=answers):
                with self.assertRaises((OSError, subprocess.SubprocessError)):
                    workers.orphans(self.home / "work")

    def test_a_fresh_builder_does_not_get_a_half_removed_folder(self):
        job, _ = self.built()
        work = self.e.work_dir(job["id"])
        self.s.update("job", job["id"], pr_number=None, state="building")
        self.s.set_ctx(job["id"], checkout=job["ctx"]["head"], keep_files=None)

        def half(folder):
            (folder / "README.md").unlink()
            return False

        with mock.patch("foreman.engine.remove_tree", half):
            self.e.restart(self.s.job(job["id"]), "x", from_base=True)
        self.assertFalse((work / "README.md").exists())
        self.e.ensure_checkout(self.s.job(job["id"]))
        self.assertTrue((work / "README.md").exists())

    def test_why_files_were_refused_is_recorded(self):
        number = self.gh.issue(REPO, "A")
        self.enable()
        self.plan("builder", BUILD)
        refused = GitError("submodule 'lib' was removed")
        with mock.patch.object(Repo, "collect", side_effect=refused):
            self.until(lambda: self.events("files_refused"))
        shown = web.job_detail(self.cfg, self.job(number)["id"])["events"]
        self.assertIn("was removed", str(shown))

    def test_what_runs_in_a_goals_folder_is_killed_before_it_is_replaced(self):
        self.enable()
        self.assertTrue(self.command("goal", repo="demo", text="Add x")["ok"])
        gid = self.s.val("SELECT id FROM goal")
        work, seen = self.home / "work" / f"goal-{gid}", []
        work.mkdir(parents=True)
        (work / "old").write_text("x")

        def looked(doomed):
            seen.append((doomed(work.name), (work / "old").exists()))

        with (
            mock.patch.object(self.e, "kill_orphans", looked),
            mock.patch.object(self.e, "launch"),
        ):
            goals.start_one(self.e, goals.goal_row(self.s, gid), False)
        self.assertEqual(seen, [(True, True)])
        self.assertFalse((work / "old").exists())

    def test_a_failed_lookup_for_one_goal_does_not_stop_the_next(self):
        self.enable()
        for text in ("Add x", "Add y"):
            self.assertTrue(self.command("goal", repo="demo", text=text)["ok"])
        first, second = (r["id"] for r in self.s.all("SELECT id FROM goal ORDER BY id"))
        (self.home / "work" / f"goal-{first}").mkdir(parents=True)
        late = subprocess.TimeoutExpired("lsof", 60)
        with (
            mock.patch("foreman.engine.workers.orphans", side_effect=late),
            mock.patch.object(self.e, "launch") as launched,
        ):
            goals.start(self.e, False)
        self.assertEqual(
            [c.kwargs["goal"]["id"] for c in launched.mock_calls], [second]
        )
        self.assertEqual([e["goal"] for e in self.events("step_error")], [first])

    def test_a_rebuild_removes_a_cache_with_a_locked_folder(self):
        locked = self.home / "cache" / "verify" / "5" / "locked"
        locked.mkdir(parents=True)
        (locked / "f").write_text("x")
        locked.chmod(0o555)
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.tmp)])
        self.assertTrue(self.command("rebuild")["ok"])
        self.assertFalse((self.home / "cache" / "verify").exists())

    def test_the_builder_hears_what_setup_could_not_install(self):
        job, _ = self.built()
        said = "ERROR: No matching distribution for six\nforeman setup: the offline install of r.txt failed\n"
        results = [
            {"command": "install", "code": 0, "tail": said},
            {"command": "test", "code": 1, "tail": "ModuleNotFoundError"},
        ]
        self.e.on_verify(job, None, {"ok": False, "results": results})
        feedback = self.job(self.number)["ctx"]["feedback"]
        for part in (
            "ModuleNotFoundError",
            "No matching distribution",
            "offline install",
        ):
            self.assertIn(part, feedback)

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
        # The line that gives a key away is cut off, and the key itself is not.
        head = "-----BEGIN " + "RSA PRIVATE KEY-----\n"
        bad["tail"] = head + "k3y\n" * 1200
        self.e.on_verify(job, None, {"ok": False, "results": [bad]})
        self.assertNotIn("k3y", self.job(self.number)["ctx"]["feedback"])
        # verify_run.py keeps only the end of a log, which can start inside the key.
        bad["tail"] = "k3y\n" * 100 + head.replace("BEGIN", "END") + "Traceback\n"
        self.e.on_verify(job, None, {"ok": False, "results": [bad]})
        self.assertNotIn("k3y", self.job(self.number)["ctx"]["feedback"])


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

    def test_node_may_read_the_package_file_above_a_checkout(self):
        """Vitest stopped before its first test when the home folder had one it could see but not read."""
        home = Path.home().resolve()
        allowed = self.text(False).split(f'(deny file-read* (subpath "{home}"))')[1]
        node = f'(literal "{home}/package.json") (subpath "{home}/node_modules")'
        self.assertIn(f"(allow file-read* {node})", allowed)

    def test_nothing_else_may_be_asked_to_act_for_a_command(self):
        for rule in ("lsopen", "appleevent-send", "job-creation"):
            self.assertIn(f"(deny {rule})", self.text(False))
        self.assertIn("com.apple.pasteboard.1", self.text(False))


class Leftovers(unittest.TestCase):
    """Private folders that a killed daemon did not get to remove."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        git_dir = self.home / "git"
        self.left, self.mirror = git_dir / "tmp-abc", git_dir / "tmp-org__repo.git"
        self.outside = self.home.parent / "outside"
        for folder in (self.left / "old", self.mirror, self.outside):
            folder.mkdir(parents=True)
        (self.outside / "keep").write_text("x")
        (self.left / "old" / "link").symlink_to(self.outside)
        (git_dir / "tmp-link").symlink_to(self.outside)

    def start(self):
        """The daemon's start, stopped where it would open the database."""
        with (
            mock.patch.object(daemon.config, "load", return_value={"home": self.home}),
            mock.patch.object(daemon, "Store", side_effect=RuntimeError("far enough")),
        ):
            daemon.main()

    def test_a_start_removes_them_and_follows_no_link(self):
        with self.assertRaisesRegex(RuntimeError, "far enough"):
            self.start()
        self.assertEqual(list((self.home / "git").iterdir()), [self.mirror])
        self.assertTrue((self.outside / "keep").exists())

    def test_a_start_removes_a_private_folder_with_a_locked_folder(self):
        locked = self.left / "new"
        locked.mkdir()
        (locked / "f").write_text("x")
        locked.chmod(0o555)
        self.addCleanup(
            subprocess.run, ["chmod", "-R", "u+w", str(self.home)], capture_output=True
        )
        with self.assertRaisesRegex(RuntimeError, "far enough"):
            self.start()
        self.assertFalse(self.left.exists())

    def test_a_second_daemon_removes_nothing(self):
        held = daemon.lock(self.home)
        self.addCleanup(held.close)
        with self.assertRaisesRegex(SystemExit, "already running"):
            self.start()
        self.assertTrue(self.left.exists())


class Requirements(unittest.TestCase):
    INDEX = "--extra-index-url https://index.example/simple"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()

    def write(self, name, text):
        (self.dir / name).write_text(text)

    def rows(self, name):
        return (self.dir / name).read_text().splitlines()

    def test_nothing_local_is_built_while_the_network_is_on(self):
        self.write("more.txt", "-e .\nrich==13.0 \\\n  --hash=sha256:ab\n")
        self.write("pins.txt", "six==1.16.0\n./local\n")
        self.write(
            "requirements.txt",
            ".\n-e .\n./pkg\npkg/\n-e git+https://host/x\nx @ file:///tmp/x\nx.tar.gz\nx.whl\n"
            "evil.tar.gz[x]\nx.zip [extra]\nx.tar.gz[x]>=1\n"
            "--no-binary :all:\npytest -e .\n-r more.txt\n-c pins.txt\n"
            f"pytest>=8  # tests\nuvicorn[standard]\nsix; python_version < '4'\n{self.INDEX}\n"
            "-c https://user:pw@host/c.txt\n-r missing.txt\n",
        )
        r = subprocess.run(
            [sys.executable, "-I", "-c", PIP_FILTER, "requirements.txt", "."],
            cwd=self.dir,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            self.rows("wheels.txt"),
            [
                self.INDEX,
                "pytest>=8",
                "uvicorn[standard]",
                "six; python_version < '4'",
            ],
        )
        self.assertEqual(
            self.rows("hashed.txt"), [self.INDEX, "rich==13.0 --hash=sha256:ab"]
        )
        self.assertEqual(self.rows("constraints.txt"), ["six==1.16.0"])
        self.assertIn("requirements.txt line 12: --no-binary", r.stderr)
        self.assertIn("more.txt line 1: -e", r.stderr)
        self.assertNotIn("host/x", r.stderr)
        self.assertIn("requirements.txt line 20: -c (a remote file)", r.stderr)
        self.assertIn("requirements.txt line 21: -r (a missing file)", r.stderr)
        self.assertNotIn("pw@", r.stderr)
        self.assertEqual(setup_steps(self.dir), ([PIP_ONLINE], [PIP_OFFLINE]))
        self.assertIn("--no-index", PIP_OFFLINE)

    def filtered(self, requirements):
        """(what goes to the online install, what the filter said)."""
        self.write("requirements.txt", requirements)
        r = subprocess.run(
            [sys.executable, "-I", "-c", PIP_FILTER, "requirements.txt", "."],
            cwd=self.dir,
            capture_output=True,
            text=True,
            check=True,
        )
        return self.rows("wheels.txt"), r.stderr

    def test_the_dependencies_of_a_local_project_reach_the_online_install(self):
        self.write(
            "pyproject.toml",
            '[project]\nname = "My_App"\ndependencies = ["six==1.16.0"]\n'
            '[project.optional-dependencies]\ndev = ["pytest>=8", "my-app[more]"]\n'
            'more = ["rich"]\nother = ["left-alone"]\n',
        )
        rows, _ = self.filtered("-e .[dev]\n")
        self.assertEqual(rows, ["six==1.16.0", "pytest>=8", "rich"])
        for line in (".", "-e .", "--editable=./"):
            self.assertEqual(self.filtered(line + "\n")[0], ["six==1.16.0"], line)

    def test_a_file_written_on_windows_is_read_as_pip_reads_it(self):
        for encoding in ("utf-8-sig", "utf-16", "utf-32"):
            (self.dir / "other.txt").write_bytes("six==1.16.0\n".encode(encoding))
            rows, _ = self.filtered("-r other.txt\n")
            self.assertEqual(rows, ["six==1.16.0"], encoding)
        pinned = b"rich==13.0 \\\r\n  --hash=sha256:ab\r\n"
        (self.dir / "other.txt").write_bytes(pinned)
        self.filtered("-r other.txt\n")
        self.assertEqual(self.rows("hashed.txt"), ["rich==13.0 --hash=sha256:ab"])

    def test_a_password_after_a_short_option_is_not_printed(self):
        for line in ("-egit+https://user:pw@host/x", "-fhttps://user:pw@host/wheels"):
            _, said = self.filtered(line + "\n")
            self.assertIn(f"line 1: {line[:2]}\n", said)
            self.assertNotIn("pw", said)

    def test_private_package_names_are_not_asked_of_the_public_index(self):
        self.write("pyproject.toml", '[build-system]\nrequires = ["corp-build"]\n')
        rest = "corp>=1\ncorp-b==1 --hash=sha256:ab\n-e .\n"
        for option in (
            "-i https://${TOKEN}@host/simple",
            "-ihttps://host/simple",
            '--index-url "https://host/simple"',
            "--index-url=http://host/simple",
            "--index http://host/simple",
            "--no-index\n--find-links ./wheels",
        ):
            self.write("base.txt", option)
            for line in (option, "-r base.txt"):
                rows, said = self.filtered(f"{line}\n{rest}")
                self.assertEqual(rows, [], line)
                self.assertEqual(self.rows("hashed.txt") + self.rows("build.txt"), [])
                self.assertRegex(said, "(?m)^foreman setup: -.* in requirements.txt")
                self.assertNotIn("host", said)
        # pip itself asks the public index next to these.
        rows, _ = self.filtered("--find-links ./wheels\nsix\n")
        self.assertEqual(rows, ["six"])

    def test_a_local_project_that_another_needs_is_not_asked_of_the_index(self):
        for name, rest in (
            ("core", '[project.optional-dependencies]\ndb = ["rich"]\n'),
            ("app", 'dependencies = ["Acme_app[x]", "acme.core[db]>=1", "six"]\n'),
        ):
            (self.dir / name).mkdir()
            project = f'[project]\nname = "acme-{name}"\n{rest}'
            self.write(f"{name}/pyproject.toml", project)
        both = ["-e ./core", "-e ./app"]
        for lines in (both, both[::-1], [*both, "acme-core"]):
            self.assertEqual(self.filtered("\n".join(lines))[0], ["six", "rich"], lines)
        with (self.dir / "app" / "pyproject.toml").open("a") as f:
            f.write('[build-system]\nrequires = ["poetry-core", "acme-core"]\n')
        self.filtered("\n".join(both))
        self.assertEqual(self.rows("build.txt"), ["poetry-core"])
        self.write("requirements-core.txt", "-e ./core\n")
        self.assertEqual(self.filtered("-e ./app\n")[0], ["six", "rich"])

    def test_a_version_that_ends_like_an_archive_is_not_installed_online(self):
        bad = ["foo>=1.tar.gz", "foo==1.whl", "foo<2.ZIP ; python_version > '3'"]
        bad += ["foo[x]>=1.zip", "foo (>=1.tar.gz)", "foo>=1.tgz --hash=sha256:ab"]
        listed = json.dumps(bad)
        self.write(
            "pyproject.toml",
            f"[build-system]\nrequires = {listed}\n[project]\ndependencies = {listed}\n",
        )
        self.write("pins.txt", "\n".join(bad))
        rows, _ = self.filtered("\n".join([*bad, "-c pins.txt", "-e .", "six>=1.0"]))
        self.assertEqual(rows, ["six>=1.0"])
        for name in ("build.txt", "hashed.txt", "constraints.txt"):
            self.assertEqual(self.rows(name), [], name)

    def test_a_variable_that_pip_would_fill_in_is_not_installed_online(self):
        # GIT_CONFIG_GLOBAL is /dev/null in a setup step, so this would name the folder "foo==/dev/null".
        bad = ["foo==${GIT_CONFIG_GLOBAL}", "foo ; python_version > '${HOME}'"]
        listed = json.dumps(bad)
        self.write(
            "pyproject.toml",
            f"[build-system]\nrequires = {listed}\n[project]\ndependencies = {listed}\n",
        )
        index = "--extra-index-url https://${HOST}/simple"
        fine = [
            "six>=1.0, !=1.5.*,<2",
            "rich~=13.0 ; python_version >= '3.8' and (extra == 'a' or os_name != \"nt\")",
            "torch==2.1+cpu",
            "old==1!2.0",
            "requests[socks] (>=2.32.3,<3.0.0) ; python_version >= '3.8'",
        ]
        rows, said = self.filtered("\n".join([index, *bad, "-e .", *fine]))
        self.write("pyproject.toml", f"[project]\ndependencies = {json.dumps(fine)}\n")
        self.assertEqual(self.filtered("-e .\n")[0], fine)
        self.assertEqual(rows, fine)
        self.assertEqual(self.rows("build.txt"), [])
        self.assertIn("line 1: --extra-index-url", said)

    def test_the_build_tools_of_a_local_project_are_installed_apart(self):
        tools = '[build-system]\nrequires = ["poetry-core>=1", "x @ https://host/x"]\n'
        for rest, wheels in (
            ("", []),
            ('[project]\ndependencies = ["six"]\n', ["six"]),
        ):
            self.write("pyproject.toml", tools + rest)
            rows, said = self.filtered("-e .\n")
            self.assertEqual(
                (rows, self.rows("build.txt")), (wheels, ["poetry-core>=1"])
            )
            self.assertIn("a build tool that is not a plain package", said)
        self.assertIn('-r "$TMPDIR/build.txt"', PIP_ONLINE)

    def test_a_bare_folder_name_after_e_is_a_local_project(self):
        (self.dir / "mypkg").mkdir()
        self.write(
            "mypkg/pyproject.toml",
            '[project]\nname = "mypkg"\ndependencies = ["six"]\n'
            '[project.optional-dependencies]\ndev = ["pytest"]\n',
        )
        for line in (
            "-e mypkg",
            "-emypkg",
            "--editable mypkg",
            "--editable=mypkg",
            "--edit mypkg",
            '-e "mypkg"',
            "-e file:mypkg",
            "file:./mypkg",
            "./mypkg --config-settings a=b",
        ):
            self.assertEqual(self.filtered(line + "\n")[0], ["six"], line)
        for line in ("-e mypkg[dev]", '-e "mypkg"[dev]'):
            self.assertEqual(self.filtered(line + "\n")[0], ["six", "pytest"], line)
        # Without -e, a bare name is a package from the index, whatever folders there are.
        self.assertEqual(self.filtered("mypkg\n")[0], ["mypkg"])

    def test_a_project_file_cannot_break_or_leave_the_filter(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        secret = '[project]\ndependencies = ["from-outside"]\n'
        (Path(outside.name) / "pyproject.toml").write_text(secret)
        for name in ("link", "bad", "huge", "odd", "dynamic"):
            (self.dir / name).mkdir()
        (self.dir / "link" / "pyproject.toml").symlink_to(
            Path(outside.name) / "pyproject.toml"
        )
        self.write("bad/pyproject.toml", "[project\n" + "x = " + "[" * 100_000)
        self.write("huge/pyproject.toml", "#" * 2_000_000)
        self.write(
            "odd/pyproject.toml",
            '[project]\ndependencies = ["x>=1\\nevil.tar.gz", "y @ https://host/y", "-e .", "a'
            + " " * 600
            + '!", "fine"]\n',
        )
        self.write("dynamic/pyproject.toml", '[project]\ndynamic = ["dependencies"]\n')
        away = os.path.relpath(outside.name, self.dir)
        rows, said = self.filtered(
            f"./link\n./bad\n./huge\n./odd\n./dynamic\n-e {away}\n-e {outside.name}\nsix\n"
        )
        self.assertEqual(rows, ["six", "fine"])
        self.assertNotIn("from-outside", said)
        for line, why in (
            (1, "no pyproject.toml in the checkout"),
            (2, "no readable"),
            (3, "too large"),
            (4, "not a plain package"),
            (5, "dynamic"),
            (6, "no pyproject.toml in the checkout"),
            (7, "no pyproject.toml in the checkout"),
        ):
            self.assertRegex(
                said, f"foreman setup: requirements.txt line {line}: .*{why}"
            )

    def test_a_python3_without_tomllib_is_said(self):
        self.write("pyproject.toml", '[project]\ndependencies = ["six"]\n')
        self.write("requirements.txt", "-e .\nrich\n")
        old = "import sys\nsys.modules['tomllib'] = None\n"  # makes the import fail
        r = subprocess.run(
            [sys.executable, "-I", "-c", old + PIP_FILTER, "requirements.txt", "."],
            cwd=self.dir,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(self.rows("wheels.txt"), ["rich"])
        self.assertIn(
            "requirements.txt line 1: python3 is older than 3.11, so pyproject.toml cannot be read",
            r.stderr,
        )
        self.assertNotIn("no readable", r.stderr)

    def test_a_failed_offline_install_is_said(self):
        self.write(
            "venv-pip", "#!/bin/sh\necho 'ERROR: No matching distribution'\nexit 1\n"
        )
        (self.dir / "venv" / "bin").mkdir(parents=True)
        pip = self.dir / "venv" / "bin" / "pip"
        (self.dir / "venv-pip").rename(pip)
        pip.chmod(0o755)
        self.write("requirements.txt", "six\n")
        r = subprocess.run(
            ["/bin/bash", "-c", PIP_OFFLINE],
            cwd=self.dir,
            env={"TMPDIR": str(self.dir)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0)
        self.assertIn(
            "foreman setup: the offline install of requirements.txt failed", r.stdout
        )

    def test_pins_and_hashes_reach_the_online_install(self):
        # A python3 whose new environment holds a pip that only notes what it was asked to install.
        pip = (
            '#!/bin/sh\necho "call $*" >> "$TMPDIR/log"\n'
            'while [ $# -gt 0 ]; do case "$1" in -r|-c) cat "$2" >> "$TMPDIR/log";; esac; shift; done\n'
        )
        self.write("pip", pip)
        self.write(
            "python3",
            '#!/bin/sh\nif [ "$1" = -m ]; then mkdir -p "$3/bin"; cp "$TMPDIR/pip" "$3/bin/pip"; '
            f'chmod +x "$3/bin/pip"; else exec "{sys.executable}" "$@"; fi\n',
        )
        (self.dir / "python3").chmod(0o755)
        self.write("pins.txt", "six==1.16.0\n")
        self.write(
            "requirements.txt", "-c pins.txt\nsix\nrich==13.0 --hash=sha256:ab\n"
        )
        env = {"PATH": f"{self.dir}:{os.environ['PATH']}", "TMPDIR": str(self.dir)}
        subprocess.run(
            ["/bin/bash", "-c", PIP_ONLINE], cwd=self.dir, env=env, check=True
        )
        calls = (self.dir / "log").read_text().split("call ")[2:]  # not the build tools
        self.assertEqual(len(calls), 2)
        self.assertIn("--require-hashes", calls[0])
        self.assertIn("rich==13.0 --hash=sha256:ab", calls[0])
        self.assertNotIn("--require-hashes", calls[1])
        for call in calls:
            self.assertIn("six==1.16.0", call)


if __name__ == "__main__":
    unittest.main()
