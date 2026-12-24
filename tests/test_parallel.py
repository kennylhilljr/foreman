"""The runner that decides on GitHub whether the whole suite passed."""

import contextlib
import io
import os
import unittest
from unittest import mock

import tests

RAN = "Ran 3 tests in 1s"


def passed(chunk):
    return 0, f"Ran {len(chunk)} test{'s' * (len(chunk) != 1)} in 1s\n\nOK"


class Runner(unittest.TestCase):
    def report(self, code, out):
        result = unittest.TestResult()
        with contextlib.redirect_stdout(io.StringIO()):
            tests.Parallel().report(result, [self, self, self], code, out)
        self.assertEqual(result.testsRun, 3)
        return result

    def test_a_failed_chunk_fails_the_suite_and_shows_its_output(self):
        result = self.report(1, "FAIL: test_something\nFAILED (failures=1)")
        self.assertFalse(result.wasSuccessful())
        self.assertIn("test_something", result.failures[0][1])

    def test_a_chunk_that_does_not_end_with_ok_fails(self):
        self.assertFalse(self.report(0, RAN).wasSuccessful())
        self.assertFalse(self.report(0, "").wasSuccessful())

    def test_a_chunk_that_ran_fewer_tests_fails(self):
        self.assertFalse(self.report(0, "Ran 2 tests in 1s\n\nOK").wasSuccessful())

    def test_a_passing_chunk_passes_with_and_without_skips(self):
        self.assertTrue(self.report(0, f"{RAN}\n\nOK").wasSuccessful())
        self.assertTrue(self.report(0, f"{RAN}\n\nOK (skipped=1)").wasSuccessful())
        self.assertTrue(self.report(0, f"{RAN}\n\nOK\nprinted").wasSuccessful())

    def all(self, answer):
        cases = [unittest.FunctionTestCase(lambda: None) for _ in range(13)]
        for i, c in enumerate(cases):
            c.id = lambda i=i: f"tests.t{i}"
        with (
            mock.patch.object(tests, "run", side_effect=answer) as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = tests.Parallel(cases).run(unittest.TestResult())
        ran = [t.id() for call in run.call_args_list for t in call.args[0]]
        self.assertEqual(sorted(ran), sorted(c.id() for c in cases))
        self.assertEqual(result.testsRun, 13)
        return result

    def test_every_test_runs_once(self):
        self.assertTrue(self.all(passed).wasSuccessful())

    def test_one_failed_chunk_fails_the_suite(self):
        result = self.all(lambda c: (1, "FAILED") if len(c) == 1 else passed(c))
        self.assertEqual(len(result.failures), 1)

    def test_a_module_that_cannot_be_imported_fails(self):
        broken = unittest.defaultTestLoader.loadTestsFromName("tests.no_such_module")
        with mock.patch.object(tests, "run") as run:
            result = tests.Parallel([broken]).run(unittest.TestResult())
        run.assert_not_called()
        self.assertEqual(len(result.errors), 1)

    def test_only_github_runs_several_at_once(self):
        loader = mock.Mock()
        with mock.patch.dict(os.environ, {"CI": "1"}):
            os.environ.pop("GITHUB_ACTIONS", None)
            self.assertIs(
                tests.load_tests(loader, None, None), loader.discover.return_value
            )
            os.environ["GITHUB_ACTIONS"] = "true"
            loader.discover.return_value = unittest.TestSuite()
            self.assertIsInstance(tests.load_tests(loader, None, None), tests.Parallel)


if __name__ == "__main__":
    unittest.main()
