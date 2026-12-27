"""On GitHub the whole suite runs in several processes at once: one after another, it does not fit the macOS job's time."""

import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHUNK = 6  # tests in one process

try:
    subprocess.run(["ps", "-p", "1"], capture_output=True)
except PermissionError:
    # Foreman's own check sandbox refuses ps, and the engine needs it before it starts any work.
    os.environ["PATH"] = f"{HERE / 'bin'}:{os.environ['PATH']}"


def load_tests(loader, standard, pattern):
    """Called for the whole suite only, not when a module or a test is named."""
    found = loader.discover(str(HERE), pattern or "test*.py", str(HERE.parent))
    # Not CI, which Foreman sets for its own workers: they share a Mac.
    return Parallel(found) if os.environ.get("GITHUB_ACTIONS") else found


def flat(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from flat(t)
        else:
            yield t


def run(tests):
    p = subprocess.run(
        [sys.executable, "-m", "unittest", *(t.id() for t in tests)],
        cwd=HERE.parent,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    return p.returncode, p.stdout


class Parallel(unittest.TestSuite):
    def run(self, result, debug=False):
        tests = list(flat(self))
        # A module that cannot be imported has no test to name, so it fails here.
        broken = [t for t in tests if not t.id().startswith("tests.")]
        for t in broken:
            t(result)
        good = [t for t in tests if t not in broken]
        chunks = [good[i : i + CHUNK] for i in range(0, len(good), CHUNK)]
        with ThreadPoolExecutor(os.cpu_count() or 2) as pool:
            jobs = {pool.submit(run, c): c for c in chunks}
            for job in as_completed(jobs):
                self.report(result, jobs[job], *job.result())
        return result

    def report(self, result, tests, code, out):
        """A chunk passes or fails as one. Its whole output is shown when it fails, and says which test it was."""
        # What a test prints can come after the summary, because only stdout is buffered.
        lines = out.splitlines()
        last = next((x for x in reversed(lines) if x.startswith("OK")), "")
        if code or not last or f"Ran {len(tests)} test{'s' * (len(tests) != 1)} in" not in out:
            result.startTest(tests[0])
            error = AssertionError(f"exit code {code}\n{out}")
            result.addFailure(tests[0], (AssertionError, error, None))
            result.stopTest(tests[0])
            tests = tests[1:]
        elif last != "OK":
            print(f"{tests[0].id()} and the next {len(tests) - 1}: {last}", flush=True)
        for t in tests:
            result.startTest(t)
            if not code:
                result.addSuccess(t)
            result.stopTest(t)
