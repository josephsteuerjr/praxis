"""Process-owner observations for the existing Forge unit journals.

Readers do not probe processes or infer life/death from a heartbeat. The Forge
coordinator publishes dated observations, explicitly unknown on identity/probe
failure. These are presentation facts only, NEVER custody or Stop authority.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import time

_last: dict[str, float] = {}


def capture(pid: int) -> dict:
    """Pin the process birth using the installed cross-platform OS adapter."""
    try:
        import psutil
        process = psutil.Process(int(pid))
        return {'pid': int(pid), 'birth': process.create_time(), 'adapter': 'psutil-v1'}
    except Exception as exc:
        # psutil's platform errors are not all OSError subclasses. They mean
        # missing evidence, never a synthetic birth or an inference of death.
        return {'pid': int(pid), 'adapter': 'unknown', 'error_class': type(exc).__name__}


def observe(directory: Path, request: dict, write) -> dict:
    directory = Path(directory)
    pid = request.get('supervisor_pid')
    identity = request.get('process_identity')
    bound = False
    state, basis = 'unknown', 'process_identity_unavailable'
    if request.get('status') == 'queued' and not pid:
        state, basis = 'not_started', 'queued_before_process_admission'
    elif (isinstance(identity, dict) and identity.get('adapter') == 'psutil-v1'
          and identity.get('pid') == pid and isinstance(identity.get('birth'), (float, int))):
        try:
            import psutil
            process = psutil.Process(int(pid))
            if process.create_time() != identity['birth']:
                state, basis = 'exited', 'pid_reused'
            elif process.status() == psutil.STATUS_ZOMBIE:
                state, basis = 'exited', 'zombie'
            elif process.is_running():
                state, basis = 'alive', 'exact_pid_and_birth'
                # The inspector needs stronger evidence than physical liveness.
                # Compare whole arguments, not a substring or a reused PID.
                argv = process.cmdline()
                bound = (len(argv) == 4 and argv[-2] == '--request'
                         and Path(argv[-1]).resolve() == (directory / 'request.json').resolve()
                         and Path(argv[1]).name in {'forge_worker.py', 'self_review_worker.py',
                                                    'source_update_worker.py', 'forge_review_worker.py'}
                         and process.is_running() and psutil.Process(pid).create_time() == identity['birth'])
            else:
                state, basis = 'exited', 'process_not_running'
        except ImportError:
            basis = 'process_adapter_unavailable'
        except Exception as exc:
            state = 'unknown'
            if type(exc).__name__ == 'NoSuchProcess':
                state, basis = 'exited', 'exact_process_absent'
            else:
                basis = 'probe_' + type(exc).__name__
    row = {'schema': 1, 'task_id': request.get('task_id') or directory.parent.parent.name,
           'unit_id': request.get('id') or directory.name, 'supervisor_pid': pid,
           'process_identity': identity, 'state': state, 'basis': basis,
           'observed_at': dt.datetime.now(dt.timezone.utc).isoformat(),
           'observer_pid': os.getpid(), 'request_bound': bound}
    write(directory / 'liveness.json', row)
    return row


def has_terminal_result(directory: Path) -> bool:
    try:
        result = json.loads((directory / 'result.json').read_bytes())
    except (OSError, ValueError):
        return False
    status = result.get('status') if isinstance(result, dict) else None
    return isinstance(status, str) and status in {'done', 'error', 'stalled', 'stopped', 'failed', 'timed_out', 'cancelled'}


def refresh(tasks_root: Path, write, current: dict, interval: float = 2.5) -> set:
    """Observe only unfinished identities from bounded admission discovery.

    Discovery includes old unfinished units after restart, not a recent-task
    window. A completed historical result is never a reason to probe/rewrite it.
    Already observed live processes remain tracked across result publication until
    an exact exit is seen. Missing birth stays unknown, never synthetic death.
    """
    root = Path(tasks_root)
    key, now = str(root.resolve()), time.monotonic()
    if now - _last.get(key, -float('inf')) < interval:
        return set()
    _last[key] = now
    retired = set()
    workers = []
    incomplete = False
    history = []
    for directory in current:
        try:
            request = json.loads((directory / 'request.json').read_bytes())
            if not isinstance(request, dict):
                incomplete = True
                continue
            terminal = has_terminal_result(directory)
            prior_path = directory / 'liveness.json'
            prior = {}
            marker = directory / "liveness-error.json"
            if prior_path.is_file():
                raw = prior_path.read_bytes()
                try:
                    prior = json.loads(raw)
                    if not isinstance(prior, dict):
                        raise ValueError()
                except ValueError:
                    # Preserve the exact bytes before replacing the disposable observation.
                    digest = hashlib.sha256(raw).hexdigest()
                    archive = directory / ("liveness-" + digest + ".invalid")
                    if not archive.exists():
                        with archive.open("xb") as evidence:
                            evidence.write(raw)
                            evidence.flush()
                            os.fsync(evidence.fileno())
                    if archive.read_bytes() != raw:
                        raise ValueError("unverified old observation")
                    write(marker, {"schema": 1, "sha256": digest})
                    prior = {}
            damaged = marker.is_file()
            if damaged:
                history.append([directory.parents[1].name, directory.name])
            if (isinstance(prior, dict) and prior.get('schema') == 1
                    and prior.get('unit_id') == directory.name and prior.get('task_id') == directory.parents[1].name
                    and (prior.get('state') == 'exited' or terminal and prior.get('state') == 'not_started')
                    and prior.get('supervisor_pid') == request.get('supervisor_pid')
                    and prior.get('process_identity') == request.get('process_identity')):
                if terminal:
                    retired.add(directory)
                continue
            row = observe(directory, request, write)
            if not terminal and row.get('request_bound') and request.get('status') == 'running':
                workers.append([directory.parents[1].name, directory.name])
            if not terminal and (str(row.get('basis', '')).startswith('probe_')
                                 or request.get('status') == 'running' and not row.get('request_bound')):
                incomplete = True
            identity = request.get('process_identity')
            if terminal and (row['state'] in {'exited', 'not_started'} or
                    not isinstance(identity, dict) or identity.get('adapter') != 'psutil-v1'):
                # Legacy missing identity can never become provable by polling.
                # Preserve the dated unknown, not recurring history writes.
                retired.add(directory)
        except FileNotFoundError:
            if not directory.is_dir():
                retired.add(directory)
            else:
                incomplete = True
        except (OSError, ValueError, TypeError):
            incomplete = True
            continue
    # Disposable discovery hint only. The reader validates each fresh proof and
    # terminal marker again. Never scan the whole archive from a UI poll.
    index = root.parent / 'live-workers.json'
    if root.is_dir():
        snapshot = {'schema': 1, 'workers': sorted(workers), 'incomplete': incomplete}
        try:
            previous = json.loads(index.read_bytes())
        except (OSError, ValueError):
            previous = None
        if history:
            snapshot["history"] = sorted(history)[:100]
        if snapshot != previous:
            write(index, snapshot)
    return retired
