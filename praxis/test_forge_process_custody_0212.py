"""Proposal-mode Forge custody, exercised with real Linux processes."""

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

import command_child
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


@unittest.skipUnless(sys.platform.startswith("linux") and hasattr(os, "pidfd_open")
                     and hasattr(signal, "pidfd_send_signal"), "Linux subreaper custody")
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
        custody = self.directory / attempt / "custody"
        custody.parent.mkdir()
        request = {"attempt": attempt, "recoverable_custody": True, "timeout": timeout,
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
        return request, proc, custody

    def _foreground_exited(self, attempt, custody):
        foreground = custody / "foreground.json"
        marker = self.directory / (attempt + ".pid")
        self._await(lambda: foreground.is_file() and marker.is_file(), "foreground did not exit")
        self.assertEqual(self._read(foreground)["exit_code"], 0)
        child = int(marker.read_text())
        self.assertTrue(Path(f"/proc/{child}").exists(), "fixture has no real descendant")
        return child

    def test_zero_exit_waits_until_detached_descendant_is_reaped(self):
        request, proc, custody = self._spawn("first")
        child = self._foreground_exited("first", custody)
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.wait(timeout=.25)
        state = self._read(self.state_path)
        self.assertEqual(state["status"], "running")
        self.assertIsNot(state.get("child_running"), False)
        self.assertFalse(self.result_path.exists())
        self.assertFalse(forge_process.recoverable_attempt_settled(self.directory, request, state))

        (self.directory / "first.release").touch()
        self.assertEqual(proc.wait(timeout=8), 0)
        self.assertFalse(Path(f"/proc/{child}").exists(), "subreaper left a descendant behind")
        state = self._read(self.state_path)
        self.assertTrue(forge_process.recoverable_attempt_settled(self.directory, request, state))
        self.assertIs(state["child_running"], False)
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("done", 0))

    def test_deadline_stops_survivor_without_publishing_green(self):
        request, proc, custody = self._spawn("first", timeout=2)
        child = self._foreground_exited("first", custody)
        self.assertEqual(proc.wait(timeout=8), 1)
        self.assertFalse(Path(f"/proc/{child}").exists(), "timeout left a descendant behind")
        state = self._read(self.state_path)
        self.assertTrue(forge_process.recoverable_attempt_settled(self.directory, request, state))
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("timed_out", -1))

    def test_stop_observed_during_completion_poll_is_not_done(self):
        attempt = "stop-during-completion"
        (self.directory / attempt).mkdir()
        request = {"attempt": attempt, "recoverable_custody": True, "timeout": 15,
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
        self.assertTrue(forge_process.recoverable_attempt_settled(self.directory, request, state))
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
        attempt = "stop-result-io"
        (self.directory / attempt).mkdir()
        request = {"attempt": attempt, "recoverable_custody": True, "timeout": 15,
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
        self.assertTrue(forge_process.recoverable_attempt_settled(self.directory, request, state))
        self.assertFalse(self.result_path.exists())

    def test_completion_first_observed_at_deadline_is_not_green(self):
        attempt = "late-completion"
        (self.directory / attempt).mkdir()
        request = {"attempt": attempt, "recoverable_custody": True, "timeout": 2,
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
        self.assertTrue(forge_process.recoverable_attempt_settled(self.directory, request, state))
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("timed_out", -1))

    def test_deadline_during_deferred_setup_does_not_admit_command(self):
        attempt = "late-setup"
        (self.directory / attempt).mkdir()
        marker = self.directory / "started-command"
        request = {"attempt": attempt, "recoverable_custody": True, "timeout": 2,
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
        custody = self.directory / attempt / "custody"
        self.assertFalse((custody / "admitted").exists())
        self.assertFalse(marker.exists())
        state = self._read(self.state_path)
        self.assertTrue(forge_process.recoverable_attempt_settled(self.directory, request, state))
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("timed_out", -1))

    def test_abort_intent_write_precedes_termination_even_on_io_failure(self):
        attempt = "abort-intent-io"
        (self.directory / attempt).mkdir()
        request = {"attempt": attempt, "recoverable_custody": True, "timeout": 15,
                   "cwd": str(self.directory), "argv": [sys.executable, "-B", "-c", "pass"]}
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        (self.directory / "stop-request.json").write_text("{}", encoding="utf-8")
        events = []
        original_write = forge_process._write
        original_terminate = forge_process._terminate_tree

        def write(path, value):
            if path.name == "abort-intent.json":
                events.append(("intent", value["attempt"], value["status"]))
                raise OSError("test intent write failure")
            return original_write(path, value)

        def terminate(proc):
            events.append(("terminate",))
            return original_terminate(proc)

        with (mock.patch.object(forge_process, "_write", side_effect=write),
              mock.patch.object(forge_process, "_terminate_tree", side_effect=terminate)):
            self.assertEqual(forge_process.run(self.request_path), 2)
        self.assertEqual(events, [("intent", attempt, "stopped"), ("terminate",)])
        custody = self.directory / attempt / "custody"
        self.assertFalse((custody / "admitted").exists())
        self.assertTrue(forge_process.recoverable_attempt_settled(
            self.directory, request, self._read(self.state_path)))
        self.assertFalse(self.result_path.exists())

    def test_helper_refuses_release_after_launch_deadline(self):
        custody = self.directory / "late-release"
        marker = self.directory / "started-command"
        log = self.directory / "helper.log"
        # Model a supervisor delayed between its last deadline check and
        # publication of the admission marker. The helper has the real clock.
        with log.open("wb") as sink:
            proc = CommandProcess(
                [sys.executable, "-B", "-c",
                 "from pathlib import Path; Path('started-command').touch()"],
                cwd=str(self.directory), stdout=sink, stderr=subprocess.STDOUT,
                custody_directory=custody, defer_start=True, parent_lifeline=True,
                launch_deadline=time.monotonic() - 1,
            )
            self.addCleanup(proc.stop_tree)
            proc.admit()
            self.assertEqual(proc.wait(timeout=5), 127)
        self.assertTrue((custody / "admitted").is_file())
        self.assertFalse(marker.exists())
        self.assertIs(self._read(custody / "settled.json")["settled"], True)
        self.assertIn("command deadline expired before launch", log.read_text(encoding="utf-8"))

    def test_helper_rechecks_deadline_after_launch_preparation(self):
        nonce = "deadline-preparation"
        (self.directory / "admitted").write_text(nonce, encoding="utf-8")
        self.request_path.write_text(json.dumps({
            "nonce": nonce, "deferred": True, "parent_pid": os.getpid(),
            "launch_deadline": 2, "command": [sys.executable, "-c", "pass"],
            "shell": False,
        }), encoding="utf-8")
        # Give the helper its own process so its signal handlers and subreaper
        # setting cannot change the test runner. Advance only its clock, at a
        # definite preparation step after admission; there is no wall-clock race.
        script = """\
import os
import sys
from unittest import mock
import command_child

clock = mock.Mock(wraps=command_child.time)
clock.monotonic.return_value = 1
environment = mock.Mock(wraps=os.environ)

def prepare_environment():
    clock.monotonic.return_value = 2
    return original_env.copy()

original_env = os.environ
environment.copy.side_effect = prepare_environment
with (mock.patch.object(command_child, 'time', clock),
      mock.patch.object(command_child.os, 'environ', environment),
      mock.patch.object(command_child.subprocess, 'Popen') as launch):
    rc = command_child.main(sys.argv[1])
    environment.copy.assert_called_once_with()
    launch.assert_not_called()
raise SystemExit(rc)
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(self.directory)],
                       cwd=Path(command_child.__file__).resolve().parent,
                       capture_output=True, check=True, timeout=8)
        receipt = self._read(self.directory / "settled.json")
        self.assertEqual((receipt["nonce"], receipt["exit_code"]), (nonce, 127))
        self.assertIs(receipt["settled"], True)

    @unittest.skipUnless(sys.platform.startswith("linux") and os.geteuid() == 0,
                         "candidate/control uid separation")
    def test_sustained_output_does_not_starve_stop_and_tree_settlement(self):
        # Both the foreground and a setsid descendant keep the anonymous output
        # pipe readable. The bounded self-exit is only a fixture failsafe: a
        # healthy stop must settle the whole tree well before it.
        code = """import os
import time
if os.fork() == 0:
    os.setsid()
chunk = b'x' * 65536
end = time.monotonic() + 3
while time.monotonic() < end:
    os.write(1, chunk)
    os.write(2, chunk)
"""
        work = self.directory / "writer-work"
        work.mkdir()
        work.chmod(0o777)
        (self.directory / "sustained-writer").mkdir()
        request = {
            "attempt": "sustained-writer", "recoverable_custody": True, "timeout": 10,
            "cwd": str(work), "argv": [sys.executable, "-B", "-c", code],
            "child_uid": 65534, "child_gid": 65534,
            "execution_channel": True, "external_runner": True,
        }
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-B", forge_process.__file__, "--request", self.request_path])

        def cleanup():
            (self.directory / "stop-request.json").write_text("{}", encoding="utf-8")
            if proc.poll() is None:
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=4)

        self.addCleanup(cleanup)
        log = self.directory / "command.log"
        self._await(lambda: log.exists() and log.stat().st_size >= 1024 * 1024,
                    "sustained writer did not produce real output")
        (self.directory / "stop-request.json").write_text("{}", encoding="utf-8")
        self.assertEqual(proc.wait(timeout=2), 1,
                         "continuous output starved stop/descendant settlement")
        state = self._read(self.state_path)
        self.assertEqual((state["status"], state["child_running"]), ("stopped", False))
        self.assertTrue(forge_process.recoverable_attempt_settled(self.directory, request, state))
        result = self._read(self.result_path)
        self.assertEqual((result["status"], result["code"]), ("stopped", -1))
        settled = self._read(self.directory / "sustained-writer" / "custody" / "settled.json")
        self.assertIs(settled["stopped"], True)

    @unittest.skipUnless(getattr(os, 'geteuid', lambda: -1)() == 0, 'demoted command')
    def test_demoted_command_cannot_gain_privileges(self):
        code = '''import os
from pathlib import Path
status = dict(s.split(':', 1) for s in Path('/proc/self/status').read_text().splitlines())
assert status['NoNewPrivs'].strip() == '1'
assert (os.geteuid(), os.getegid(), os.getgroups()) == (65534, 65534, [])
assert int(status['Umask'], 8) == 0o077
'''
        proc = CommandProcess([sys.executable, '-I', '-c', code], cwd='/',
                              stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                              custody_directory=self.directory / 'secure',
                              child_uid=65534, child_gid=65534)
        self.addCleanup(proc.stop_tree)
        self.assertEqual(proc.wait(timeout=5), 0)

    @unittest.skipUnless(getattr(os, 'geteuid', lambda: -1)() == 0, 'demoted command')
    def test_preexec_refusal_settles_without_executing_command(self):
        marker = self.directory / 'unexpected'
        custody = self.directory / 'refusal'
        # Run a real fork with a simulated OS refusal before dropping privileges.
        code = '''import command_child, sys
def refuse(*args):
    raise PermissionError('demotion refused')
command_child._demote = refuse
sys.exit(command_child.main(sys.argv[1]))
'''
        custody.mkdir()
        (custody / 'request.json').write_text(json.dumps({
            'nonce': 'refused', 'child_uid': 65534, 'child_gid': 65534,
            'shell': False, 'command': [sys.executable, '-c',
                'import pathlib, sys; pathlib.Path(sys.argv[1]).touch()', str(marker)],
            'execution_channel': True,
        }))
        subprocess.run([sys.executable, '-B', '-c', code, str(custody)],
                       cwd=Path(command_child.__file__).parent, timeout=5, check=True,
                       capture_output=True)
        self.assertFalse(marker.exists())
        settled = self._read(custody / 'settled.json')
        self.assertEqual((settled['nonce'], settled['settled'], settled['exit_code']),
                         ('refused', True, 127))
        self.assertIsNone(self._read(custody / 'execution.json')['summary'])

    @unittest.skipUnless(getattr(os, 'geteuid', lambda: -1)() == 0 and Path('/dev/full').exists(),
                         'demoted command and a failing diagnostic sink')
    def test_diagnostic_sink_failure_preserves_settlement(self):
        custody = self.directory / 'sink-error'
        with open('/dev/full', 'wb', buffering=0) as sink:
            proc = CommandProcess([sys.executable, '-I', '-c', 'print("diagnostic")'],
                                  cwd='/', stdout=sink, stderr=subprocess.STDOUT,
                                  custody_directory=custody, child_uid=65534,
                                  child_gid=65534, execution_channel=True)
            self.addCleanup(proc.stop_tree)
            self.assertEqual(proc.wait(timeout=5), 0)
        settled = self._read(custody / 'settled.json')
        self.assertIs(settled['settled'], True)
        self.assertEqual(settled['diagnostic_output'], 'sink_error')

    @unittest.skipUnless(getattr(os, 'geteuid', lambda: -1)() == 0, 'demoted command')
    def test_diagnostic_retention_is_bounded_without_changing_exit(self):
        custody = self.directory / 'sink-cap'
        log = self.directory / 'bounded.log'
        source = 'import sys; sys.stdout.buffer.write(b"x" * int(sys.argv[1]))'
        with log.open('wb') as sink:
            proc = CommandProcess([sys.executable, '-I', '-c', source,
                                   str(command_child._OUTPUT_LIMIT + 65536)],
                                  cwd='/', stdout=sink, stderr=subprocess.STDOUT,
                                  custody_directory=custody, child_uid=65534,
                                  child_gid=65534, execution_channel=True)
            self.addCleanup(proc.stop_tree)
            self.assertEqual(proc.wait(timeout=8), 0)
        settled = self._read(custody / 'settled.json')
        self.assertIs(settled['settled'], True)
        self.assertEqual(settled['diagnostic_output'], 'truncated')
        self.assertLessEqual(log.stat().st_size, command_child._OUTPUT_LIMIT)
        self.assertGreater(log.stat().st_size, 0)

    @unittest.skipUnless(getattr(os, 'geteuid', lambda: -1)() == 0, 'demoted command')
    def test_unread_diagnostic_pipe_does_not_hold_settlement_open(self):
        custody = self.directory / 'sink-stalled'
        read_fd, write_fd = os.pipe()
        # Keep the pipe open and unread until wait returns: this tests a blocked
        # sink, not an immediate BrokenPipeError or a reader that drains it.
        with os.fdopen(read_fd, 'rb'), os.fdopen(write_fd, 'wb') as sink:
            proc = CommandProcess([sys.executable, '-I', '-c',
                                   'import sys; sys.stdout.buffer.write(b"x" * 2097152)'],
                                  cwd='/', stdout=sink, stderr=subprocess.STDOUT,
                                  custody_directory=custody, child_uid=65534,
                                  child_gid=65534, execution_channel=True)
            self.addCleanup(proc.stop_tree)
            self.assertEqual(proc.wait(timeout=5), 0)
        settled = self._read(custody / 'settled.json')
        self.assertIs(settled['settled'], True)
        self.assertEqual(settled['diagnostic_output'], 'sink_unfinished')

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
                self._await(lambda: marker.is_file() and (custody / "foreground.json.tmp").is_file(),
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

    @unittest.skipUnless(getattr(os, 'geteuid', lambda: -1)() == 0, 'demoted command')
    def test_execution_receipt_write_error_preserves_settlement(self):
        custody = self.directory / 'execution-io-custody'
        proc = CommandProcess([sys.executable, '-I', '-c', 'pass'], cwd='/',
                              custody_directory=custody, defer_start=True,
                              parent_lifeline=True, child_uid=65534, child_gid=65534,
                              execution_channel=True)
        self.addCleanup(proc.stop_tree)
        # Fail just the report rename; leave the settlement path writable.
        (custody / 'execution.json').mkdir()
        proc.admit()
        self.assertEqual(proc.wait(timeout=8), 0)
        settled = self._read(custody / 'settled.json')
        self.assertIs(settled['settled'], True)
        self.assertEqual(settled['exit_code'], 0)
        self.assertEqual(settled['execution_record_error'], 'IsADirectoryError')
        self.assertFalse((custody / 'execution.json').is_file())

    def test_crashed_supervisor_cannot_retry_premature_terminal_state(self):
        request, proc, custody = self._spawn("first")
        child = self._foreground_exited("first", custody)
        state = self._read(self.state_path)
        old_helper = os.pidfd_open(state["child_pid"])
        try:
            # Hold the lifeline cleanup so we can test the wrong retry window
            # deterministically after SIGKILL releases supervisor custody.
            signal.pidfd_send_signal(old_helper, signal.SIGSTOP)
            proc.kill()
            self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL)
            self.assertFalse(self.result_path.exists())
            self.assertTrue(Path(f"/proc/{child}").exists())
            # Model a stale/legacy supervisor that wrote terminal state before
            # result.json. That bit cannot replace the exact settlement proof.
            state.update(status="done", child_running=False)
            self.state_path.write_text(json.dumps(state), encoding="utf-8")

            def retry():
                if forge_process.recoverable_attempt_settled(self.directory, request, self._read(self.state_path)):
                    return self._spawn("second")
                return None

            self.assertIsNone(retry(), "retry admitted while the old descendant survived")
            self.assertEqual((self.directory / "starts").read_text().splitlines(), ["first"])
        finally:
            try:
                signal.pidfd_send_signal(old_helper, signal.SIGCONT)
            except ProcessLookupError:
                pass
            finally:
                os.close(old_helper)

        self._await(lambda: forge_process.recoverable_attempt_settled(self.directory, request, state),
                    "old custodian did not settle")
        self.assertFalse(Path(f"/proc/{child}").exists(), "crash recovery left a descendant behind")
        self.assertFalse(forge_process.recoverable_attempt_settled(
            self.directory, {**request, "attempt": "other"}, state))
        self.assertFalse(forge_process.recoverable_attempt_settled(
            self.directory, request, {**state, "custody": {**state["custody"], "nonce": "other"}}))
        _, resumed, custody = retry()
        second_child = self._foreground_exited("second", custody)
        (self.directory / "second.release").touch()
        self.assertEqual(resumed.wait(timeout=8), 0)
        self.assertFalse(Path(f"/proc/{second_child}").exists())
        self.assertEqual((self.directory / "starts").read_text().splitlines(), ["first", "second"])

    def test_stop_after_sample_before_admission_never_starts_candidate(self):
        attempt = "late-stop"
        custody = self.directory / attempt / "custody"
        custody.parent.mkdir()
        marker = self.directory / "candidate-started"
        request = {
            "attempt": attempt, "recoverable_custody": True, "timeout": 15,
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
        self.assertTrue(forge_process.recoverable_attempt_settled(self.directory, request, state))
        self.assertEqual(self._read(self.directory / "stop.json")["state"], "settled")
