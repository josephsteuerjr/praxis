"""Linux per-command subreaper. A shell's detached descendants remain ours.

This is a separate process per command: unrelated concurrent commands cannot
adopt one another's children. Only an ECHILD observation permits settlement.
An interrupted helper without that receipt leaves parent custody unknown.

Proposal verification may additionally drop the *command* to a numeric uid/gid.
This helper, its custody directory and the execution receipt remain root-owned.
With external_runner, the privileged command is a trusted runner which demotes
only its unittest worker; that worker never receives the execution-summary fd.
A dedicated pipe carries the root runner's summary separately from output.
"""
from __future__ import annotations
import ctypes
import json
import os
from pathlib import Path
import queue
import signal
import select
import subprocess
import sys
import threading
import time


_RESULT_FD_ENV = "PRAXIS_COMMAND_RESULT_FD"
_RESULT_LIMIT = 65536
_OUTPUT_LIMIT = 16 * 1024 * 1024


class _DiagnosticOutput:
    """Best-effort log forwarding; a slow sink never owns process custody."""

    def __init__(self):
        self._chunks = queue.Queue(maxsize=64)
        self._input_done = threading.Event()
        self._remaining = _OUTPUT_LIMIT
        self._truncated = False
        self._failed = False
        self._writer = threading.Thread(target=self._write, daemon=True)
        self._writer.start()

    def offer(self, chunk):
        if self._failed or self._truncated:
            return
        prefix = chunk[:self._remaining]
        if prefix:
            try:
                self._chunks.put_nowait(prefix)
            except queue.Full:
                self._truncated = True
                return
            self._remaining -= len(prefix)
        self._truncated = len(prefix) != len(chunk)

    def _write(self):
        while True:
            try:
                chunk = self._chunks.get(timeout=.05)
            except queue.Empty:
                if self._input_done.is_set():
                    return
                continue
            try:
                view = memoryview(chunk)
                while view:
                    size = os.write(1, view)
                    if size <= 0:
                        raise OSError("diagnostic sink made no progress")
                    view = view[size:]
            except OSError:
                self._failed = True
                return

    def finish(self):
        self._input_done.set()
        self._writer.join(.2)
        if self._writer.is_alive():
            return "sink_unfinished"
        if self._failed:
            return "sink_error"
        return "truncated" if self._truncated else "complete"


def _demote(uid, gid, libc):
    """Irrevocably drop the candidate, never the root subreaper."""
    if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS (linux/prctl.h)
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.umask(0o077)


def _atomic(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, separators=(",", ":")), encoding="utf-8")
    temporary.replace(path)


def main(path):
    directory = Path(path)
    request = json.loads((directory / "request.json").read_text())
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # Provider lifetime is opt-in; ordinary command backgrounds are unchanged.
    parent_fd = None
    if request.get("parent_lifeline"):
        try:
            parent_fd = os.pidfd_open(request["parent_pid"])
            if os.getppid() != request["parent_pid"]:
                stopping = True
        except ProcessLookupError:
            stopping = True
    (directory / "ready").write_text(request["nonce"])
    while request.get("deferred") and not stopping:
        if os.getppid() != request["parent_pid"]:
            stopping = True
            break
        gate = directory / "admitted"
        if gate.exists() and gate.read_text() == request["nonce"]:
            break
        time.sleep(.01)

    command = request["command"]
    evidence_read = None
    evidence_write = None
    evidence = bytearray()
    evidence_eof = False
    evidence_overflow = False
    output_read = None
    output_write = None
    try:
        if stopping:
            raise OSError("custodian ended before command admission")
        kwargs = {}
        external_runner = request.get("external_runner") is True
        if external_runner and not request.get("execution_channel"):
            raise OSError("external runner requires an execution channel")
        uid, gid = request.get("child_uid"), request.get("child_gid")
        if uid is not None or gid is not None:
            if os.geteuid() != 0 or type(uid) is not int or type(gid) is not int or uid <= 0 or gid < 0:
                raise OSError("invalid unprivileged command identity")
            if not external_runner:
                kwargs["preexec_fn"] = lambda: _demote(uid, gid, libc)
        if request.get("execution_channel"):
            if uid is None:
                raise OSError("execution channel requires a separate command identity")
            evidence_read, evidence_write = os.pipe()
            os.set_blocking(evidence_read, False)
            kwargs["pass_fds"] = (evidence_write,)
            # The candidate never receives the supervisor's writable log fd.
            output_read, output_write = os.pipe()
            os.set_blocking(output_read, False)
            kwargs["stdout"] = output_write
            kwargs["stderr"] = subprocess.STDOUT
        env = os.environ.copy()
        extra = request.get("child_env")
        if isinstance(extra, dict):
            env.update({str(k): str(v) for k, v in extra.items()})
        if evidence_write is not None:
            env[_RESULT_FD_ENV] = str(evidence_write)
        # The helper and supervisor share the Linux monotonic clock. Refuse
        # to attempt launch if this final sample already shows expiry; the
        # sample and Popen are not atomic with respect to scheduling.
        deadline = request.get("launch_deadline")
        if deadline is not None and time.monotonic() >= deadline:
            raise OSError("command deadline expired before launch")
        proc = subprocess.Popen(command, shell=request["shell"],
                                executable=request.get("executable"), env=env, **kwargs)
        leader = proc.pid
        code = None
        if evidence_write is not None:
            os.close(evidence_write)
            evidence_write = None
        if output_write is not None:
            os.close(output_write)
            output_write = None
    except (OSError, subprocess.SubprocessError) as exc:
        # CPython reports a failed preexec_fn as SubprocessError. No command
        # ran; still go through waitpid/ECHILD before publishing settlement.
        # Do not let an unavailable diagnostic sink prevent settlement on launch failure.
        launch_error = f"command launch failed: {exc}\n"
        leader = None
        code = 127
        if evidence_write is not None:
            os.close(evidence_write)
            evidence_write = None
        if output_write is not None:
            os.close(output_write)
            output_write = None

    diagnostics = None
    if output_read is not None or leader is None:
        try:
            diagnostics = _DiagnosticOutput()
        except (OSError, RuntimeError):
            pass  # Keep draining even if the diagnostic writer cannot start.
    if leader is None and diagnostics is not None:
        diagnostics.offer(launch_error.encode("utf-8", errors="replace"))

    def drain_output(final=False):
        if output_read is None:
            return
        # A sustained writer must not monopolize the custody loop. Final draining
        # is unbounded only after ECHILD proves that no writer can still exist.
        chunks = 0
        while final or (chunks < 8 and not stopping):
            try:
                chunk = os.read(output_read, 65536)
            except BlockingIOError:
                return
            if not chunk:
                return
            chunks += 1
            if diagnostics is not None:
                diagnostics.offer(chunk)

    def drain_evidence():
        nonlocal evidence_eof, evidence_overflow
        if evidence_read is None or evidence_eof:
            return
        while True:
            try:
                chunk = os.read(evidence_read, 8192)
            except BlockingIOError:
                return
            except OSError:
                evidence_eof = True
                return
            if not chunk:
                evidence_eof = True
                return
            if len(evidence) + len(chunk) > (8 * 1024 * 1024 if external_runner else _RESULT_LIMIT):
                evidence_overflow = True
                evidence.clear()
                evidence_eof = True
                return
            evidence.extend(chunk)

    foreground_record_error = None
    while True:
        if parent_fd is not None and select.select([parent_fd], [], [], 0)[0]:
            stopping = True
        drain_output()
        drain_evidence()
        empty = False
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                empty = True
                break
            if not pid:
                break
            if pid == leader:
                code = os.waitstatus_to_exitcode(status)
                try:
                    _atomic(directory / "foreground.json",
                            {"nonce": request["nonce"], "exit_code": code})
                except OSError as exc:
                    # A foreground receipt is useful to readers, but failure
                    # to write it must not abandon live descendants.
                    foreground_record_error = type(exc).__name__
        if empty:
            break
        stop_file = directory / "stop"
        if stop_file.exists() and stop_file.read_text() == request["nonce"]:
            stopping = True
        if stopping:
            # pidfds close the census/signal PID-reuse race. Killing immediate
            # children adopts their descendants; repeat until ECHILD, including
            # double-fork, setsid and children ignoring TERM.
            children = Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
            for raw in children:
                try:
                    fd = os.pidfd_open(int(raw))
                    try:
                        stat = Path(f"/proc/{raw}/stat").read_text().rsplit(")", 1)[1].split()
                        if int(stat[1]) == os.getpid():
                            signal.pidfd_send_signal(fd, signal.SIGKILL)
                    finally:
                        os.close(fd)
                except (ProcessLookupError, FileNotFoundError):
                    pass
        time.sleep(.02)

    # ECHILD proves that every descendant was reaped, so no inherited writer is
    # left. Try to publish the summary before settlement, but a failure to save
    # it must not discard that independent proof of exit.
    drain_output(final=True)
    drain_evidence()
    exit_code = code if code is not None else 127
    execution_record_error = None
    if evidence_read is not None:
        summary = None
        error = ""
        if evidence_overflow:
            error = "execution summary exceeded byte limit"
        elif not evidence_eof:
            error = "execution summary writer remained open after tree settlement"
        else:
            try:
                summary = json.loads(bytes(evidence).decode("utf-8"))
                if not isinstance(summary, dict):
                    raise ValueError("execution summary is not an object")
            except (UnicodeError, ValueError, RecursionError) as exc:
                error = f"invalid execution summary: {type(exc).__name__}"
        try:
            _atomic(directory / "execution.json", {
                "nonce": request["nonce"], "exit_code": exit_code,
                "summary": summary, "error": error,
            })
        except OSError as exc:
            execution_record_error = type(exc).__name__
        finally:
            os.close(evidence_read)
    if output_read is not None:
        os.close(output_read)
    _atomic(directory / "settled.json", {
        "nonce": request["nonce"], "settled": True, "exit_code": exit_code,
        "stopped": stopping, "subreaper_pid": os.getpid(),
        "foreground_record_error": foreground_record_error,
        "execution_record_error": execution_record_error,
        "diagnostic_output": (diagnostics.finish() if diagnostics is not None
                              else "unavailable" if output_read is not None or leader is None
                              else "direct"),
    })
    if parent_fd is not None:
        os.close(parent_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
