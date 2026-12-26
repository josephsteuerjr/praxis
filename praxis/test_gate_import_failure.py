"""A shard must distinguish a complete red run from an incomplete run."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

import praxis_test_parallel as parallel


class RealShard(unittest.TestCase):
    def test_bad_imports_keep_names_and_do_not_drop_healthy_neighbour(self):
        broken = "gate_fixture_syntax"
        absent = "gate_fixture_absent"
        healthy = "gate_fixture_healthy"
        subtests = "gate_fixture_subtests"
        names = [broken, absent, healthy, subtests]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / f"{broken}.py").write_text("def f(:\n", encoding="utf-8")
            (folder / f"{healthy}.py").write_text(textwrap.dedent('''\
                import unittest

                def setUpModule():
                    print("fixture: module setup")

                def tearDownModule():
                    print("fixture: module teardown")

                class Test(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls):
                        print("fixture: class setup")

                    @classmethod
                    def tearDownClass(cls):
                        print("fixture: class teardown")

                    def test_runs(self):
                        print("fixture: test body")
                '''), encoding="utf-8")
            (folder / f"{subtests}.py").write_text(textwrap.dedent('''\
                import unittest

                class Test(unittest.TestCase):
                    def test_cases(self):
                        print("fixture: unterminated stdout", end="")
                        for case in (1, 2):
                            with self.subTest(case=case):
                                self.fail("deliberate subtest failure")

                    @unittest.expectedFailure
                    def test_unexpected_success(self):
                        pass
                '''), encoding="utf-8")
            pythonpath = os.pathsep.join(filter(None, (tmp, os.environ.get("PYTHONPATH"))))
            with patch.dict(os.environ, {"PYTHONPATH": pythonpath}):
                row = parallel.run_shard(names, 0)

        self.assertTrue(row["complete"], row["blob"])
        self.assertFalse(row["ok"])
        self.assertEqual(row["returncode"], 1)
        self.assertEqual(row["tests"], 5)
        self.assertEqual(set(row["module_seconds"]), set(names))
        self.assertRegex(row["blob"], parallel._RAN)
        self.assertRegex(row["blob"], parallel._OUTCOME)
        self.assertIn("SyntaxError", row["blob"])
        self.assertIn("ModuleNotFoundError", row["blob"])
        self.assertEqual(row["failures"], sorted([
            f"{broken}.{broken}.test_import_{broken}",
            f"unittest.loader._FailedTest.{absent}",
            f"{subtests}.Test.test_cases (case=1)",
            f"{subtests}.Test.test_cases (case=2)",
            f"{subtests}.Test.test_unexpected_success",
        ]))
        fixture_events = [line for line in row["blob"].splitlines() if line.startswith("fixture:")]
        self.assertEqual(fixture_events, [
            "fixture: module setup", "fixture: class setup", "fixture: test body",
            "fixture: class teardown", "fixture: module teardown", "fixture: unterminated stdout",
        ])


class AggregateShard(unittest.TestCase):
    @staticmethod
    def _output(*, returncode=0, tests=2, ok=True, failures=(), timings=("mod_a", "mod_b")):
        stdout = "\n".join(f"#module-seconds {name} 0.001" for name in timings)
        stdout += "\n#shard-result " + json.dumps({
            "tests": tests, "ok": ok, "failures": list(failures), "skipped": [],
        })
        return subprocess.CompletedProcess([], returncode, stdout, f"Ran {tests} tests in 0.01s\n\n"
                                           + ("OK\n" if ok else "FAILED (failures=1)\n"))

    def _main(self, *outputs, verify=False):
        args = ["praxis_test_parallel.py", "--jobs", "1", "mod_a", "mod_b"]
        if verify:
            args.append("--verify")
        out = io.StringIO()
        err = io.StringIO()
        with (patch.object(sys, "argv", args),
              patch.object(parallel, "_load_durations", return_value={}),
              patch.object(parallel, "_save_durations"),
              patch.object(parallel.subprocess, "run", side_effect=outputs),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = parallel.main()
        return code, out.getvalue(), err.getvalue()

    def test_only_complete_green_is_green(self):
        result, out, _ = self._main(self._output())
        self.assertEqual(result, 0)
        self.assertIn("падений нет", out)

    def test_process_failure_empty_and_missing_coverage_are_incomplete(self):
        examples = {
            "exit error after green footer": self._output(returncode=1),
            "killed after green footer": self._output(returncode=-9),
            "could not spawn": OSError("no executable"),
            "empty": self._output(tests=0),
            "missing timing": self._output(timings=("mod_a",)),
            "wrong module": self._output(timings=("mod_a", "other_module")),
            "not a completion record": subprocess.CompletedProcess(
                [], 0, "#module-seconds mod_a 1.0\n#module-seconds mod_b 1.0\n",
                "Ran 2 tests in 0.01s\n\nOK\n"),
        }
        for name, output in examples.items():
            with self.subTest(name=name):
                result, out, err = self._main(output)
                self.assertEqual(result, 2)
                self.assertNotIn("падений нет", out)
                self.assertIn("ПРОГОН НЕДЕЙСТВИТЕЛЕН", err)

    def test_complete_red_and_verify_compare_full_subtest_ids(self):
        key = "mod_a.Test.test_cases"
        first = self._output(returncode=1, ok=False, failures=[f"{key} (case=1)"])
        second = self._output(returncode=1, ok=False, failures=[f"{key} (case=2)"])
        result, _, _ = self._main(first, first, verify=True)
        self.assertEqual(result, 1)
        result, out, _ = self._main(first, second, verify=True)
        self.assertEqual(result, 3)
        self.assertIn(f"{key} (case=1)", out)
        self.assertIn(f"{key} (case=2)", out)

    def test_verify_rejects_an_incomplete_serial_run(self):
        result, out, err = self._main(self._output(), self._output(returncode=-9), verify=True)
        self.assertEqual(result, 2)
        self.assertNotIn("сошлось", out)
        self.assertNotIn("падений нет", out)
        self.assertIn("ПРОГОН НЕДЕЙСТВИТЕЛЕН", err)

    def test_empty_discovery_is_incomplete(self):
        err = io.StringIO()
        with (patch.object(sys, "argv", ["praxis_test_parallel.py"]),
              patch.object(parallel, "discover_modules", return_value=[]),
              patch.object(parallel, "_load_durations", return_value={}),
              contextlib.redirect_stderr(err)):
            self.assertEqual(parallel.main(), 2)
        self.assertIn("нет модулей для запуска", err.getvalue())


if __name__ == "__main__":
    unittest.main()
