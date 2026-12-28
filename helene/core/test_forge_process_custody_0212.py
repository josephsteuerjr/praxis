"""Desktop group-v1 supervisor and Linux subreaper, using real local commands.

Unlike the server proposal runner this path has no replayable attempts,
abort-intent log, demoted UID execution channel or helper launch_deadline.
Keep the shared Stop, timeout, receipt and descendant invariants here.
"""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from command_process import CommandProcess
import forge_process


# The foreground command exits zero but leaves an adopted descendant in a new
# session. Holding it on a file instead of sleeping a fixed interval gives the
# tests an exact window where the foreground is gone but its tree is live.
_COMMAND = """\
import os
from pathlib import Path
import sys
import time
attempt = sys.argv[1]
with open('starts', 'a') as starts:
    starts.write(attempt + '\\n')
if os.fork() == 0:
    os.setsid()
    pid = Path(attempt + '.pid')
    temp = pid.with_suffix('.tmp')
    temp.write_text(str(os.getpid()))
    temp.replace(pid)
    end = time.monotonic() + 20
    while not Path(attempt + '.release').exists() and time.monotonic() < end:
        time.sleep(.02)
"""


linux_subreaper = unittest.skipUnless(sys.platform.startswith('linux') and hasattr(os, 'pidfd_open')
                                     and hasattr(signal, 'pidfd_send_signal'), 'Linux subreaper custody')


class ForgeProcessCustody(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.request_path = self.directory / "request.json"
        self.state_path = self.directory / "state.json"
        self.result_path = self.directory / "result.json"

    def _await(self, predicate, message):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(.02)
        self.fail(message)

    @staticmethod
    def _read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    def _spawn(self, attempt, timeout=15):
        request = {"timeout": timeout,
                   "cwd": str(self.directory), "argv": [sys.executable, "-B", "-c", _COMMAND, attempt]}
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        proc = subprocess.Popen([sys.executable, "-B", forge_process.__file__, "--request", self.request_path])

        def cleanup():
            (self.directory / (attempt + ".release")).touch()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=4)

        self.addCleanup(cleanup)
        return proc

    @linux_subreaper
    def test_zero_exit_waits_until_detached_descendant_is_reaped(self):
        proc = self._spawn("first")
        marker = self.directory / 'first.pid'
        self._await(marker.is_file, 'detached child not started')
        child = int(marker.read_text())
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.wait(timeout=.25)
        state = self._read(self.state_path)
        self.assertEqual(state["status"], "running")
        self.assertIsNot(state.get("child_running"), False)
        self.assertFalse(self.result_path.exists())

        (self.directory / "first.release").touch()
        self.assertEqual(proc.wait(timeout=8), 0)
        self.assertFalse(Path(f"/proc/{child}").exists(), "subreaper left a descendant behind")
        state = self._read(self.state_path)
        self.assertIs(state["child_running"], False)
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("done", 0))

    @linux_subreaper
    def test_deadline_stops_survivor_without_publishing_green(self):
        proc = self._spawn("first", timeout=2)
        marker = self.directory / 'first.pid'
        self._await(marker.is_file, 'detached child not started')
        child = int(marker.read_text())
        self.assertEqual(proc.wait(timeout=8), 1)
        self.assertFalse(Path(f"/proc/{child}").exists(), "timeout left a descendant behind")
        state = self._read(self.state_path)
        self.assertEqual((state["status"], state["child_running"]), ("timed_out", False))
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("timed_out", -1))

    def test_stop_observed_during_completion_poll_is_not_done(self):
        request = {"timeout": 15,
                   "cwd": str(self.directory), "argv": [sys.executable, "-B", "-c", "pass"]}
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        stop_marker = self.directory / "stop-request.json"
        original_poll = CommandProcess.poll

        def poll(proc):
            code = original_poll(proc)
            if code == 0 and not stop_marker.exists():
                forge_process._write(stop_marker, {"requested": "fixture"})
            return code

        with mock.patch.object(CommandProcess, "poll", poll):
            self.assertEqual(forge_process.run(self.request_path), 1)
        state = self._read(self.state_path)
        self.assertEqual(state["status"], "stopped")
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("stopped", -1))

    def test_result_write_error_preserves_ordinary_terminal_state(self):
        request = {"cwd": str(self.directory),
                   "argv": [sys.executable, "-B", "-c", "pass"]}
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        write = forge_process._write

        def fail_result(path, data):
            if path == self.result_path:
                raise OSError("injected result write failure")
            write(path, data)

        with mock.patch.object(forge_process, "_write", fail_result):
            self.assertEqual(forge_process.run(self.request_path), 2)
        state = self._read(self.state_path)
        self.assertEqual(state["status"], "done")
        self.assertIs(state["child_running"], False)
        self.assertFalse(self.result_path.exists())

    def test_result_write_error_preserves_settled_stop(self):
        request = {"timeout": 15,
                   "cwd": str(self.directory), "argv": [sys.executable, "-B", "-c", "pass"]}
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        (self.directory / "stop-request.json").write_text("{}", encoding="utf-8")
        write = forge_process._write

        def fail_result(path, data):
            if path == self.result_path:
                raise OSError("injected result write failure")
            write(path, data)

        with mock.patch.object(forge_process, "_write", fail_result):
            self.assertEqual(forge_process.run(self.request_path), 2)
        state = self._read(self.state_path)
        self.assertEqual(state["status"], "stopped")
        self.assertIs(state["child_running"], False)
        self.assertFalse(self.result_path.exists())

    def test_completion_first_observed_at_deadline_is_not_green(self):
        request = {"timeout": 2,
                   "cwd": str(self.directory), "argv": [sys.executable, "-B", "-c", "pass"]}
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        # Keep real command custody, but advance the supervisor clock exactly
        # when its poll first observes the empty tree. No sleep-based race.
        elapsed = 0.0
        epoch = time.monotonic()
        real_command_process = forge_process.CommandProcess

        class ObservedCompletion(real_command_process):
            def poll(self):
                nonlocal elapsed
                code = super().poll()
                if code is not None:
                    elapsed = 2.0
                return code

        clock = mock.Mock(wraps=time)
        clock.monotonic.side_effect = lambda: epoch + elapsed
        with (mock.patch.object(forge_process, "CommandProcess", ObservedCompletion),
              mock.patch.object(forge_process, "time", clock)):
            self.assertEqual(forge_process.run(self.request_path), 1)
        state = self._read(self.state_path)
        self.assertEqual((state["status"], state["child_running"]), ("timed_out", False))
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("timed_out", -1))

    def test_deadline_during_deferred_setup_does_not_admit_command(self):
        marker = self.directory / "started-command"
        request = {"timeout": 2,
                   "cwd": str(self.directory),
                   "argv": [sys.executable, "-B", "-c",
                            "from pathlib import Path; Path('started-command').touch()"]}
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        elapsed = 0.0
        epoch = time.monotonic()
        real_command_process = forge_process.CommandProcess

        class SlowSetup(real_command_process):
            def __init__(self, *args, **kwargs):
                nonlocal elapsed
                super().__init__(*args, **kwargs)
                elapsed = 2.0

        clock = mock.Mock(wraps=time)
        clock.monotonic.side_effect = lambda: epoch + elapsed
        with (mock.patch.object(forge_process, "CommandProcess", SlowSetup),
              mock.patch.object(forge_process, "time", clock)):
            self.assertEqual(forge_process.run(self.request_path), 1)
        self.assertFalse(marker.exists())
        state = self._read(self.state_path)
        self.assertEqual((state["status"], state["child_running"]), ("timed_out", False))
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("timed_out", -1))

    @linux_subreaper
    def test_foreground_receipt_rename_error_does_not_abandon_descendants(self):
        for should_stop in (False, True):
            with self.subTest(should_stop=should_stop):
                attempt = f"foreground-io-{should_stop}"
                custody = self.directory / (attempt + "-custody")
                proc = CommandProcess([sys.executable, "-B", "-c", _COMMAND, attempt],
                                      cwd=str(self.directory), custody_directory=custody,
                                      defer_start=True, parent_lifeline=True)
                self.addCleanup(proc.stop_tree)
                # Fail the foreground rename but leave settlement writable.
                (custody / "foreground.json").mkdir()
                proc.admit()
                marker = self.directory / (attempt + ".pid")
                self._await(lambda: marker.is_file() and (custody / "foreground.tmp").is_file(),
                            "foreground receipt write was not attempted")
                self.assertIsNone(proc.poll())
                self.assertFalse((custody / "settled.json").exists())
                if should_stop:
                    stopped, note = proc.stop_tree()
                    self.assertTrue(stopped, note)
                else:
                    (self.directory / (attempt + ".release")).touch()
                    self.assertEqual(proc.wait(timeout=8), 0)
                settled = self._read(custody / "settled.json")
                self.assertIs(settled["settled"], True)
                self.assertIs(settled["stopped"], should_stop)
                self.assertEqual(settled["exit_code"], 0)
                self.assertEqual(settled["foreground_record_error"], "IsADirectoryError")

    def test_stop_after_sample_before_admission_never_starts_candidate(self):
        attempt = "late-stop"
        marker = self.directory / "candidate-started"
        request = {
            "timeout": 15,
            "cwd": str(self.directory),
            "argv": [sys.executable, "-B", "-c",
                     "from pathlib import Path;Path('candidate-started').write_text('started')"],
        }
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        real_write = forge_process._write
        real_command_process = forge_process.CommandProcess
        admissions = []

        def stop_after_running_state(path, value):
            real_write(path, value)
            if path == self.state_path and value.get("status") == "running":
                # This is after the initial pre_admission_stop sample, but still
                # before the admission decision and CommandProcess.admit().
                (self.directory / "stop-request.json").write_text("{}", encoding="utf-8")

        class TrackedCommandProcess(real_command_process):
            def admit(self):
                admissions.append(attempt)
                super().admit()
                # Make the old bug deterministic: once admitted, prove that the
                # candidate really executed before the post-admission stop loop.
                self_outer._await(marker.is_file, "admitted candidate did not execute")

        self_outer = self
        with (mock.patch.object(forge_process, "_write", side_effect=stop_after_running_state),
              mock.patch.object(forge_process, "CommandProcess", TrackedCommandProcess)):
            self.assertEqual(forge_process.run(self.request_path), 1)

        self.assertEqual(admissions, [], "late pre-admission stop admitted the candidate")
        self.assertFalse(marker.exists(), "late pre-admission stop executed candidate code")
        state = self._read(self.state_path)
        result = self._read(self.result_path)
        self.assertEqual((state["status"], state["child_running"]), ("stopped", False))
        self.assertEqual((result["status"], result["code"]), ("stopped", -1))
        self.assertEqual(self._read(self.directory / "stop.json")["state"], "settled")
