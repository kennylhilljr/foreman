"""The runner that decides on GitHub whether the whole suite passed."""

import contextlib
import io
import os
import unittest
from unittest import mock

import tests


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
        self.assertFalse(self.report(0, "Ran 3 tests").wasSuccessful())
        self.assertFalse(self.report(0, "").wasSuccessful())

    def test_a_passing_chunk_passes_with_and_without_skips(self):
        self.assertTrue(self.report(0, "Ran 3 tests\n\nOK").wasSuccessful())
        self.assertTrue(self.report(0, "OK (skipped=1)").wasSuccessful())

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
