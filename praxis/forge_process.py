"""Out-of-line supervisor for a long-running Praxis Forge command."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import process_liveness
from command_process import CommandProcess, read_settlement


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _write(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _group_members(pgid: int) -> bool | None:
    """Live members of OUR private POSIX group; None means census unavailable.

    killpg(pgid, 0) also sees zombies, so cannot prove group exit on Linux.
    macOS has no /proc; ps is a bounded read-only census, not a signal.
    """
    if os.path.isdir("/proc"):
        try:
            for entry in os.scandir("/proc"):
                if not entry.name.isdigit():
                    continue
                try:
                    raw = (Path(entry.path) / "stat").read_text(encoding="utf-8", errors="replace")
                    fields = raw.rsplit(")", 1)[1].split()
                    if int(fields[2]) == pgid and fields[0] not in {"Z", "X"}:
                        return True
                except FileNotFoundError:
                    continue  # process exited during the census
            return False
        except (OSError, ValueError, IndexError):
            return None
    try:
        rows = subprocess.run(["ps", "-A", "-o", "pgid=", "-o", "stat="],
                              capture_output=True, text=True, timeout=3)
        if rows.returncode:
            return None
        return any(int(parts[0]) == pgid and not parts[1].startswith(("Z", "X"))
                   for row in rows.stdout.splitlines() if len(parts := row.split()) >= 2)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _wait_group_gone(pgid: int, seconds: float) -> bool | None:
    end = time.monotonic() + seconds
    while True:
        live = _group_members(pgid)
        if live is not True or time.monotonic() >= end:
            return live
        time.sleep(.05)


def _terminate_tree(proc: subprocess.Popen) -> tuple[bool, str]:
    """Stop the private command tree; return proof or an explicit custody gap.

    A shell can exit on TERM while its children ignore it. Waiting on Popen alone
    does not prove their death. Never fall back to killing only the leader and then
    report a terminal timeout. Windows taskkill's failure likewise is not proof.
    """
    if isinstance(proc, CommandProcess):
        return proc.stop_tree()
    if os.name == "nt":
        # A Popen handle refers to the original process, unlike its recyclable
        # PID. If that shell has already exited, taskkill could hit a stranger.
        if proc.poll() is not None:
            return False, "command shell exited before taskkill; descendants unproven"
        try:
            killed = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                    capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=15)
            if killed.returncode:
                return False, f"taskkill /T /F failed ({killed.returncode}): {killed.stderr[-300:]}"
            proc.wait(timeout=3)
            return True, "taskkill /T /F succeeded and command exited"
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"taskkill or command-exit confirmation failed: {exc}"
    pgid = proc.pid  # caller MUST start_new_session=True, never the supervisor group
    try:
        live = _group_members(pgid)
        if live is None:
            return False, "private process-group census unavailable before signal"
        if not live:
            return True, "private process group already empty"
        if proc.poll() is not None:
            # We know the group's original PGID only while the shell or its
            # descendants hold it. After leader exit a census alone cannot
            # distinguish a surviving descendant from a recycled group ID.
            return False, "shell exited before first group signal; group identity unproven"
        # The group is still occupied by our command or its descendants; its PGID
        # cannot have been recycled while a member holds it.
        os.killpg(pgid, signal.SIGTERM)
        live = _wait_group_gone(pgid, 1)
        if live is None:
            return False, "private process-group census unavailable after TERM"
        if live:
            os.killpg(pgid, signal.SIGKILL)
            live = _wait_group_gone(pgid, 2)
        if live is False:
            return True, "private process group empty after stop"
        return False, "private process group still live or census unavailable after KILL"
    except (OSError, ValueError) as exc:
        return False, f"private process-group stop unconfirmed: {exc}"


def _unresolved(directory: Path, state: dict, note: str, *, ordinary_publication_failure=False) -> None:
    record = {"state": "unresolved", "note": note, "at": _now()}
    if ordinary_publication_failure:
        record.update(kind="ordinary-result-publication", attempt=state.get("attempt"))
    _write(directory / "stop.json", record)
    _write(directory / "state.json", {**state, "status": "unknown", "liveness": note,
                                      "finished": _now()})


def _attempt_custody(directory: Path, request: dict) -> Path:
    name = request.get("attempt")
    if not isinstance(name, str) or name in {"", ".", ".."} or Path(name).name != name:
        raise ValueError("invalid command attempt")
    return directory / name / "custody"


def recoverable_attempt_receipt(directory: Path, request: dict, state: dict) -> dict | None:
    """Prove settlement of this exact Linux attempt, not just exit of its leader.

    A caller considering replacement must hold its attempt lock and check the
    supervisor separately. In particular, a legacy terminal state or a dead
    custodian without a matching receipt is not permission to retry.
    """
    if os.name == "nt" or request.get("recoverable_custody") is not True:
        return None
    custody = state.get("custody")
    if not isinstance(custody, dict) or custody.get("kind") != "linux-subreaper-v1":
        return None
    pid, nonce = state.get("child_pid"), custody.get("nonce")
    if type(pid) is not int or pid <= 0 or custody.get("pid") != pid or not nonce:
        return None
    try:
        path = _attempt_custody(directory, request)
        if custody.get("directory") != str(path):
            return None
    except ValueError:
        return None
    receipt = read_settlement(path / "settled.json", nonce, pid)
    if receipt is None:
        return None
    if process_liveness.identify(pid, state.get("child_started_at", "")).verdict not in {
        process_liveness.GONE, process_liveness.OTHER,
    }:
        return None
    return receipt

def recoverable_attempt_settled(directory: Path, request: dict, state: dict) -> bool:
    return recoverable_attempt_receipt(directory, request, state) is not None


def run(request_path: Path) -> int:
    request = json.loads(request_path.read_text(encoding="utf-8"))
    directory = request_path.parent
    result_path = directory / "result.json"
    state_path = directory / "state.json"
    log_path = directory / "command.log"
    started = time.monotonic()
    state: dict = {}
    command_construction_started = False
    terminal_state: dict | None = None
    terminal_state_written = False
    recoverable = request.get("recoverable_custody") is True

    def terminate_after_abort(status: str, proc: CommandProcess) -> tuple[bool, str]:
        if recoverable and os.name != "nt":
            # Record the decision before termination, not as proof of settlement.
            # Even a failed intent write must not prevent the stop itself.
            try:
                _write(_attempt_custody(directory, request) / "abort-intent.json", {
                    "attempt": request["attempt"], "nonce": state["custody"]["nonce"], "status": status,
                })
            except OSError:
                _terminate_tree(proc)
                raise
        return _terminate_tree(proc)

    try:
        timeout = int(request.get("timeout") or 0)
        deadline = started + timeout if timeout else None
        pre_admission_outcome = None
        pre_admission_stop = (directory / 'stop-request.json').exists()
        if pre_admission_stop and not recoverable:
            _write(directory / 'stop.json', {'state':'settled', 'note':'stopped before command admission'})
            _write(result_path, {'status':'stopped', 'code':-1, 'finished':_now()})
            return 0
        with log_path.open("a", encoding="utf-8") as log:
            # A typed argv (run_command language) is one exact program; otherwise the
            # recorded command is a shell string, as it always was.
            typed = request.get("argv")
            kwargs = {"shell": typed is None, "cwd": str(request["cwd"]), "stdout": log,
                      "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "text": True}
            if os.name == "nt":
                kwargs["creationflags"] = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                           | getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                kwargs["start_new_session"] = True
            # Opt-in recovery from process interruption: publish custody and
            # the helper's birth mark before admitting the command. This is
            # atomic visibility, not persistence across power loss. On Linux
            # the subreaper settles the tree if the supervisor dies after admission.
            if recoverable and os.name != "nt":
                # An earlier, not-yet-admitted helper may still be exiting.
                # Its nonce/receipt must never land inside a replacement attempt.
                kwargs.update(defer_start=True, parent_lifeline=True,
                              launch_deadline=deadline,
                              custody_directory=_attempt_custody(directory, request),
                              child_uid=request.get("child_uid"), child_gid=request.get("child_gid"),
                              child_env=request.get("child_env"),
                              execution_channel=request.get("execution_channel") is True,
                              external_runner=request.get("external_runner") is True)
            elif recoverable:
                kwargs.update(defer_start=True)
            command_construction_started = True
            proc = CommandProcess(list(typed) if typed is not None else str(request["command"]), **kwargs)
            # Preserve the birth mark captured while this child is still ours:
            # later a recycled PID is not a safe target for an external stop.
            state = {"status": "running", "child_pid": proc.pid,
                     "child_started_at": process_liveness.process_started_at(proc.pid),
                     "supervisor_pid": os.getpid(),
                     "supervisor_started_at": process_liveness.process_started_at(os.getpid()),
                     "started": _now(), "attempt": request.get("attempt")}
            if recoverable:
                state["custody"] = proc.custody_identity()
                if request.get("execution_channel") is True:
                    state["command_cwd"] = kwargs["cwd"]
            _write(state_path, state)
            if recoverable:
                # The first sample predates CommandProcess construction. A stop
                # published while the deferred helper/state were being created
                # is still pre-admission: re-read it at the decision itself and
                # never resume the candidate command in that case.
                pre_admission_stop = pre_admission_stop or (directory / 'stop-request.json').exists()
                if pre_admission_stop:
                    pre_admission_outcome = "stopped"
                elif deadline is not None and time.monotonic() >= deadline:
                    pre_admission_outcome = "timed_out"
                if pre_admission_outcome:
                    # The deferred helper owns custody but has not started the command.
                    stopped, note = terminate_after_abort(pre_admission_outcome, proc)
                    if not stopped:
                        _unresolved(directory, state, f"{pre_admission_outcome} before admission; {note}")
                        return 2
                    if pre_admission_outcome == "stopped" and request.get("execution_channel") is True:
                        custody_path = _attempt_custody(directory, request)
                        try:
                            nonce = state["custody"]["nonce"]
                            settled = read_settlement(custody_path / "settled.json", nonce, proc.pid)
                            if settled is not None:
                                _write(custody_path / "execution.json", {
                                    "nonce": nonce, "exit_code": settled["exit_code"], "summary": None,
                                    "error": "stopped before command admission",
                                })
                        except (OSError, ValueError, KeyError, TypeError):
                            # Optional reporting must not erase a stop. The
                            # terminal state still requires exact tree settlement below.
                            pass
                    code, status = -1, pre_admission_outcome
                else:
                    proc.admit()
            if pre_admission_outcome is None:
                try:
                    stop_marker = directory / 'stop-request.json'
                    stop_observed = False
                    while True:
                        if stop_observed or stop_marker.exists():
                            stopped, note = terminate_after_abort("stopped", proc)
                            if not stopped:
                                _unresolved(directory, state, note)
                                return 2
                            code, status = -1, 'stopped'
                            break
                        if deadline is not None and time.monotonic() >= deadline:
                            raise subprocess.TimeoutExpired(typed if typed is not None else request["command"], timeout)
                        # poll() is the tree-level completion API. On Linux the
                        # foreground exit receipt alone does not settle a descendant.
                        code = proc.poll()
                        # A request published during the tree-level poll still
                        # wins over ordinary completion. Return to the stop
                        # branch so it records intent and verifies settlement.
                        stop_observed = stop_marker.exists()
                        if stop_observed:
                            continue
                        # poll can cross the deadline. A terminal result first
                        # observed outside the budget is still a timeout.
                        if deadline is not None and time.monotonic() >= deadline:
                            raise subprocess.TimeoutExpired(typed if typed is not None else request["command"], timeout)
                        if code is not None:
                            status = 'done' if code == 0 else 'failed'
                            break
                        time.sleep(.05)
                except subprocess.TimeoutExpired:
                    stopped, note = terminate_after_abort("timed_out", proc)
                    if not stopped:
                        _unresolved(directory, state, f"command timed out; {note}")
                        return 2
                    code, status = -1, "timed_out"
            # For opted-in Linux commands, independently bind publication to the
            # persisted tree receipt that a replacement supervisor would use.
            if recoverable and os.name != "nt" and not recoverable_attempt_settled(directory, request, state):
                _unresolved(directory, state, "exact command-tree settlement unproven",
                            ordinary_publication_failure=status in {"done", "failed"})
                return 2
            # Keep the PID and mark as forensic evidence.
            terminal_state = {**state, "status": status, "child_running": False, "finished": _now()}
            if not recoverable:
                _write(state_path, terminal_state)
                terminal_state_written = True
        if recoverable:
            # A missing result must not erase the already settled outcome.
            _write(state_path, terminal_state)
            terminal_state_written = True
        _write(result_path, {"status": status, "code": code, "finished": _now(),
                            "duration_s": round(time.monotonic() - started, 3),
                            "log": str(log_path), "attempt": request.get("attempt")})
        if status == 'stopped' and (directory / 'stop-request.json').exists():
            _write(directory / 'stop.json', {'state':'settled', 'note':'private command group exited'})
        return 0 if status == "done" else 1
    except Exception as exc:
        if terminal_state_written:
            return 2  # A later publication failure cannot erase this settled state.
        if state:
            _unresolved(directory, state, f"supervisor exception after spawn: {type(exc).__name__}: {exc}",
                        ordinary_publication_failure=bool(terminal_state and
                            terminal_state["status"] in {"done", "failed"}))
        else:
            _write(result_path, {"status": "error", "error": f"{type(exc).__name__}: {exc}",
                                "attempt": request.get("attempt"),
                                "failure_phase": ("command-construction-or-later" if command_construction_started
                                                  else "before-command-construction"),
                                "finished": _now(), "duration_s": round(time.monotonic() - started, 3)})
        return 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    args = parser.parse_args()
    raise SystemExit(run(Path(args.request)))
