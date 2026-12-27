# -*- coding: utf-8 -*-
"""Owner-only Forge observations. No Forge runtime, locks, process probes or writes.

Files remain owned by Forge. Missing optional progress is not a dead worker;
malformed/unreadable records are errors, not an empty team. Content is addressed
by existing task/unit identity and a SHA, never a caller-supplied path.
"""
from __future__ import annotations

import datetime as dt
import codecs
import base64
import hashlib
import importlib.util
from functools import lru_cache
import json
import os
import re
import sys
from pathlib import Path

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,179}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_RECORDS = {"result": "result.json", "request": "request.json"}
_MAX_RECORD = 16 * 1024 * 1024
_RESULT_CACHE: dict[str, tuple[tuple, dict, dict]] = {}
# Recorded worker outcomes the core counts as finished (forge._TERMINAL_AGENT_STATES,
# forge_recovery.TERMINAL). A stalled or timed-out worker left its closed task in the
# active set forever: the Tasks panel kept it under "active" and polled at the busy rate.
_TERMINAL = frozenset({'done', 'completed', 'cancelled', 'canceled', 'stopped', 'failed', 'error', 'lost', 'stalled', 'timed_out', 'abandoned', 'closed'})


class ReadError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def identity(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value) or value in {".", ".."}:
        raise ReadError("Invalid Forge identity")
    return value


def _inside(base: Path, path: Path) -> Path:
    base = base.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(base) or path.is_symlink():
        raise ReadError("Forge record escapes its identity directory", 403)
    return resolved


def task_dir(tree: Path, task_id: str) -> Path:
    root = Path(tree) / "memory" / ".forge" / "tasks"
    # Disallow a redirected tasks root too (tree itself may intentionally be relocated).
    _inside(Path(tree).resolve(), root)
    folder = _inside(root, root / identity(task_id))
    if not folder.is_dir():
        raise ReadError("Forge task not found", 404)
    return folder


def unit_dir(tree: Path, task_id: str, unit_id: str) -> Path:
    task = task_dir(tree, task_id)
    agents = _inside(task, task / "agents")
    folder = _inside(agents, agents / identity(unit_id))
    if not folder.is_dir():
        raise ReadError("Forge participant not found", 404)
    request = _read(folder, "request.json", required=True)
    if request.get("id") not in (None, unit_id) or request.get("task_id") not in (None, task_id):
        raise ReadError("Forge participant identity does not match its request", 409)
    return folder


def _bytes(folder: Path, name: str, required: bool = False) -> bytes | None:
    path = _inside(folder, folder / name)
    try:
        if path.stat().st_size > _MAX_RECORD:
            raise ReadError("Forge record exceeds the supported read size", 413)
        return path.read_bytes()
    except FileNotFoundError:
        if required:
            raise ReadError("Forge record not found", 404)
        return None
    except OSError as exc:
        raise ReadError(f"Forge record unreadable: {exc}", 503) from exc


def _read(folder: Path, name: str, required: bool = False) -> dict:
    data = _bytes(folder, name, required)
    if data is None:
        return {}
    try:
        row = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise ReadError(f"Invalid Forge {name}", 503) from exc
    if not isinstance(row, dict):
        raise ReadError(f"Invalid Forge {name} object", 503)
    return row


def _ref(folder: Path, kind: str) -> dict | None:
    data = _bytes(folder, _RECORDS[kind])
    if data is None:
        return None
    return {"kind": kind, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def _result(folder: Path) -> tuple[dict, dict | None]:
    """Terminal outputs can be large; poll only their small cached projection."""
    path = _inside(folder, folder / "result.json")
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        prior = _RESULT_CACHE.get(str(path))
        if prior and prior[0] == stamp:
            return prior[1], prior[2]
        data = path.read_bytes()
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("expected an object")
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError, UnicodeError) as exc:
        raise ReadError(f"Forge result unreadable: {exc}", 503) from exc
    small = {k: value[k] for k in ("status", "role", "model", "finished", "diff_ref", "files_ref", "checks_ref", "review_ref") if k in value}
    ref = {"kind": "result", "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
    if len(_RESULT_CACHE) >= 1024:
        _RESULT_CACHE.pop(next(iter(_RESULT_CACHE)), None)
    _RESULT_CACHE[str(path)] = (stamp, small, ref)
    return small, ref


def _payload_refs(result: dict) -> dict:
    out = {}
    for name in ("diff_ref", "files_ref", "checks_ref", "review_ref"):
        ref = result.get(name)
        if isinstance(ref, dict) and isinstance(ref.get("sha256"), str) and _SHA.fullmatch(ref["sha256"]):
            out[name] = {"kind": "payload", "sha256": ref["sha256"], "size_bytes": ref.get("size_bytes")}
    return out


@lru_cache(maxsize=4)
def _recovery_validator(path: Path, stamp: tuple):
    """Cache code loading, never the custody verdict or its current inputs."""
    spec = importlib.util.spec_from_file_location('_helene_' + path.stem + '_reader', path)
    if spec is None or spec.loader is None:
        return None
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    return validator


def _validator(filename='forge_recovery.py'):
    # Use the shipped pure validator, independently of the profile's code path.
    # The two layouts are portable app/deskd and repository desk/deskd.
    root = Path(__file__).resolve().parents[2]
    path = root/'tree'/filename
    if not path.is_file():
        path = root/'helene/core'/filename
    if not path.is_file() and filename == 'forge_recovery.py':
        path = root/'praxis/forge_recovery.py'
    if not path.is_file():
        return None
    try:
        path = _inside(root,path)
        stat = path.stat()
        validator = _recovery_validator(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
        return validator
    except (ImportError, OSError, SyntaxError, AttributeError, ReadError):
        return None


def _recovered_status(folder: Path, result: dict) -> str | None:
    if not any((folder/name).is_file() for name in ('custody-recovery.json','custody-history-recovery.json')):
        return None
    validator = _validator()
    if validator is None or validator.read_recovery(folder) is None:
        return None
    status = str(result.get('status') or 'lost')
    return status if status in validator.TERMINAL else 'lost'


def live_workers(tree: Path) -> dict:
    """Owner-only, bounded projection of physical workers observed by Forge."""
    root = _inside(Path(tree), Path(tree) / "memory" / ".forge")
    # No task store on a new installation. A populated store without a
    # coordinator snapshot, in contrast, is an unverified read.
    try:
        (root / "tasks").stat()
    except FileNotFoundError:
        return {"workers": [], "incomplete": False, "valid_ms": 6000}
    index = _read(root, "live-workers.json", required=True)
    if index.get("schema") != 1 or not isinstance(index.get("workers"), list):
        raise ReadError("Invalid live worker index", 503)
    workers, incomplete, valid_ms = [], bool(index.get("incomplete")), 6000
    for pair in index["workers"]:
        try:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError()
            tid, uid = map(identity, pair)
            folder = unit_dir(tree, tid, uid)
            task = folder.parents[1]
            record = _read(task, "task.json", True)
            request = _read(folder, "request.json", True)
            proof = _read(folder, "liveness.json", True)
            process = request.get("process_identity")
            pid = request.get("supervisor_pid")
            if (record.get("id") != tid or record.get("status") != "active"
                    or request.get("task_id") != tid or request.get("id") != uid
                    or request.get("status") != "running"
                    or proof.get("schema") != 1 or proof.get("state") != "alive"
                    or proof.get("request_bound") is not True or proof.get("task_id") != tid
                    or proof.get("unit_id") != uid or proof.get("supervisor_pid") != pid
                    or type(pid) is not int or pid <= 0 or not isinstance(process, dict)
                    or process.get("pid") != pid or process.get("adapter") != "psutil-v1"
                    or not process.get("birth") or proof.get("process_identity") != process):
                continue
            observed = dt.datetime.fromisoformat(str(proof["observed_at"]).replace("Z", "+00:00"))
            age = (dt.datetime.now(dt.timezone.utc) - observed).total_seconds()
            if not 0 <= age < 6:
                incomplete = True
                continue
            progress = _read(folder, "progress.json")
            if (progress.get("phase") in {"waiting", "paused", "stopped", "finished", "done", "error"}
                    or _read(task, "control.json").get("action") in {"stop", "cancel", "pause"}
                    or any(_bytes(folder, name) is not None for name in
                           ("stop.json", "stop-request.json", "custody-recovery.json",
                            "custody-history-recovery.json", "result.json"))):
                continue
            valid_ms = min(valid_ms, int((6 - age) * 1000))
            workers.append({"task_id": tid, "id": uid, "birth": process["birth"],
                            "generation": str(progress.get("generation") or ""),
                            "role": request.get("role"), "model": progress.get("model") or request.get("model")})
        except (ReadError, OSError, KeyError, TypeError, ValueError):
            incomplete = True
    result = {"workers": workers, "incomplete": incomplete, "valid_ms": valid_ms}
    if "history" in index:
        # Keep the legacy whole-snapshot flag for API clients. A damaged
        # archive hint alone is not a failure to read today's workers.
        result["workers_incomplete"] = incomplete
        history = index["history"]
        result["history"] = []
        if not isinstance(history, list):
            result["incomplete"] = True
            return result
        for pair in history[:100]:
            try:
                if not isinstance(pair, list) or len(pair) != 2:
                    raise ValueError("Invalid history pair")
                result["history"].append([identity(pair[0]),identity(pair[1])])
            except ValueError:
                # The historical index is advisory. Preserve verified neighbors.
                result["incomplete"] = True
    return result


def _unit(folder: Path, task_id: str) -> dict:
    request = _read(folder, "request.json", required=True)
    if request.get("id") not in (None, folder.name) or request.get("task_id") not in (None, task_id):
        raise ReadError("Forge participant request identity mismatch", 409)
    result, ref = _result(folder)
    progress = _read(folder, "progress.json")
    stop = _read(folder, "stop.json")
    unresolved = stop.get("state") in {"pending", "unresolved"}
    receipts, stale = [], 0
    for path in sorted(folder.glob("disposition-*.json")):
        row = _read(folder, path.name)
        if (ref and row.get("result_sha256") == ref["sha256"]
                and row.get("child_unit_id") == folder.name
                and str(row.get("parent_unit_id") or "") == str(request.get("parent_unit_id") or "")
                and row.get("disposition") in {"integrated", "irrelevant", "deferred"}):
            receipts.append(row)
        else:
            stale += 1
    # New revisions retain previous receipts; chronological revision wins.
    receipts.sort(key=lambda r: (int(r.get("revision") or 0), str(r.get("at") or r.get("created") or "")))
    current = receipts[-1].get("disposition") if receipts else None
    observation = {k: progress[k] for k in ("generation", "phase", "iteration", "model", "tool", "call_id", "observed_at", "seq", "status") if k in progress}
    # This record is published by Forge's process owner. A phase/timestamp or
    # terminal result alone is not a fresh probe of the worker's OS identity.
    live_error = None
    try:
        live = _read(folder, 'liveness.json')
    except ReadError as error:
        if error.status != 503:
            raise
        # This optional observation is not canonical worker custody. Preserve
        # the damaged bytes and show uncertainty for this unit, not a 503 for
        # every healthy participant in the owner's roster.
        live = {}
        live_error = {'state': 'unknown', 'basis': 'invalid_owner_observation',
                      'error': 'unreadable_liveness_record'}
    live = live if (live.get('schema') == 1 and live.get('unit_id') == folder.name
                    and live.get('task_id') == task_id
                    and live.get('supervisor_pid') == request.get('supervisor_pid')
                    and live.get('process_identity') == request.get('process_identity')) else {}
    liveness = {k: live[k] for k in ('state', 'observed_at', 'basis') if k in live}
    if liveness.get('state') not in {'alive', 'exited', 'unknown', 'not_started'}:
        liveness = {'state': 'unknown', 'basis': 'no_owner_observation'}
    if live_error is not None:
        liveness = live_error
    # The coordinator archives a damaged observation before replacing it.
    # The marker stays with the participant even after it leaves the live index.
    marker = folder / 'liveness-error.json'
    if not marker.is_symlink() and marker.is_file():
        liveness['archived_error'] = True
    try:
        observed=dt.datetime.fromisoformat(str(liveness.get('observed_at')).replace('Z','+00:00'))
        fresh=-5<=(dt.datetime.now(dt.timezone.utc)-observed).total_seconds()<15
    except (ValueError,TypeError):fresh=False
    effective = ('stop_pending' if unresolved else str(result.get('status') or 'unknown') if result else
                 'paused' if request.get('status') == 'paused' else
                 'waiting' if progress.get('phase') == 'waiting' else
                 'queued' if request.get('status') == 'queued' else
                 'running' if fresh and liveness.get('state')=='alive' and request.get('status') in ('starting','running','finishing') else 'unknown')
    recovered = _recovered_status(folder,result)
    if recovered is not None:
        effective = recovered
    recovery = {"available": ((os.name == 'nt' or sys.platform.startswith('linux'))
                             and request.get('scope','self') in ({'self'} if os.name == 'nt' else {'self','host'})
                             and not request.get('device_id') and (not request.get('remote') or request.get('scope') == 'host')
                             and not (folder/'windows-job.json').exists() and recovered is None),
                "witness_recorded": any((folder/name).is_file() for name in
                    ('custody-reboot-witness.json','custody-history-witness.json'))}
    if sys.platform.startswith('linux') and recovered is None and effective in {'unknown','lost','stop_pending'}:
        validator = _validator()
        if validator is not None and hasattr(validator,'history_diagnostic'):
            recovery['diagnostic'] = validator.history_diagnostic(folder)
    process=request.get('process_identity') or {}
    return {
        "id": folder.name, "parent_unit_id": str(request.get("parent_unit_id") or ""),
        "node_id": str(request.get("node_id") or ""),
        "queued_reason": str(request.get("queued_reason") or '') if effective == 'queued' else '',
        "queued_for_memory": effective == 'queued' and request.get('queued_for_memory') is True,
        "role": request.get("role") or result.get("role"),
        "model": progress.get("model") or request.get("model") or result.get("model"),
        "subtask": request.get("brief") or request.get("goal") or "",
        "status": effective,
        "request_status": str(request.get("status") or ""),
        "custody": "recovered_boundary" if recovered is not None else "unresolved_stop" if unresolved else "result" if result else "unknown",
        "custody_recovered": recovered is not None,
        "recovery": recovery,
        "created": request.get("created"), "finished": result.get("finished"),
        "started": process.get('birth') if isinstance(process,dict) and process.get('adapter')=='psutil-v1' else None,
        "observation": observation, "process_liveness": liveness['state'], "liveness": liveness,
        "result_ref": ref, "request_ref": _ref(folder, "request"),
        "dispositions": [{k: r.get(k) for k in ("parent_unit_id", "disposition", "result_sha256", "revision")} for r in receipts],
        "current_disposition": current, "stale_dispositions": stale,
        "payload_refs": _payload_refs(result),
        "stop": {k: stop[k] for k in ("state", "at", "finished") if k in stop},
    }


def _ancestry(agents: list[dict]) -> list[dict]:
    by_id = {r["id"]: r for r in agents}
    def order(row):
        seen, parent, depth = {row["id"]}, row["parent_unit_id"], 0
        while parent:
            if parent in seen or parent not in by_id:
                row["ancestry_unknown"] = True
                break
            seen.add(parent)
            depth += 1
            parent = by_id[parent]["parent_unit_id"]
        row["depth"] = depth
        return depth, str(row.get("created") or ""), row["id"]
    return sorted(agents, key=order)


def _finish(task: dict, task_id: str) -> dict:
    operation = task.get('finish_pending') or task.get('last_finish')
    if not operation:
        return {}
    invalid = {'state': 'unknown'}
    # Only shipped code is loaded; a profile can supply data but never a validator.
    validator = _validator('forge_finish.py')
    if validator is None or task.get('id') != task_id:
        return invalid
    try:
        row = validator.lookup(task, 'finish_operations', operation)
        if (not row or row.get('forge_task_id') != task_id
                or row.get('proposal_id') != (task.get('proposal_id') or '')):
            return invalid
        if task.get('finish_pending'):
            return {'state': 'pending'} if row['state'] in {'checkpointing', 'submitting', 'merging'} else invalid
        if validator.proof(row):
            return {key: row[key] for key in ('state', 'merge_sha', 'verification_id', 'receipt_sha256') if key in row}
    except (ValueError, KeyError, TypeError, AttributeError):
        return invalid
    return invalid


def _team(folder: Path, agents: list[dict]) -> dict:
    """Read one plan, never mesh inboxes, messages or prior-attempt controls."""
    try:
        plan = _read(folder, 'swarm.json')
        if not plan:
            return {}
        if plan.get('version', 1) not in (1, 2) or not isinstance(plan['nodes'], list):
            raise ValueError()
        index = {node['id']: node for node in plan['nodes']}
        if len(index) != len(plan['nodes']) or any(not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', nid) for nid in index):
            raise ValueError()
        physical = {unit['id']: unit for unit in agents}
        mapping, pending, outstanding, stops = {}, [], [], []
        for nid, node in index.items():
            aid = node.get('agent_id') or ''
            unit = physical.get(aid)
            parent, deps = node.get('parent_id') or '', node.get('deps') or []
            if (parent and parent not in index) or not isinstance(deps, list) or any(d not in index for d in deps):
                raise ValueError()
            cancel = node.get('mesh_cancel') or {}
            stop = (cancel.get('state') == 'pending' or (cancel.get('state') == 'already_terminal'
                    and cancel.get('agent_id') and cancel.get('custody_pending', True)))
            if stop:
                stops.append(nid)
            if not unit:
                if not cancel and node.get('status') in {'pending', 'admission_failed', 'blocked_identity', 'starting', 'lost'}:
                    pending.append(nid)
                continue
            if aid in mapping or unit['node_id'] != nid:
                raise ValueError()
            entry = mapping[aid] = {'id': nid, 'parent': parent, 'deps': deps, 'stop_pending': bool(stop),
                                    'stale': node.get('status') == 'stale_dependencies'}
            wait = node.get('mesh_wait') or {}
            if (wait and not cancel and not unit.get('result_ref') and wait.get('agent_id') == aid
                    and node.get('status') in {'running', 'queued', 'starting', 'unknown'}):
                if (wait['mode'] not in {'any', 'all'} or not isinstance(wait['targets'], list)
                        or any(d not in index for d in wait['targets'])):
                    raise ValueError()
                entry['wait'] = {'mode': wait['mode'], 'targets': wait['targets']}
            if unit['status'] == 'done' and not unit.get('current_disposition') and not cancel:
                outstanding.append(nid)
        for aid, entry in mapping.items():
            physical[aid]['mesh'] = entry
        return {'pending': pending, 'awaiting': outstanding, 'stops': stops,
                'started': bool(plan.get('started')), 'max_parallel': plan.get('max_parallel')}
    except (ReadError, TypeError, ValueError, KeyError, AttributeError):
        # A damaged optional plan does not erase physical evidence or stop controls.
        return {'unavailable': True}


def task_detail(tree: Path, task_id: str) -> dict:
    folder = task_dir(tree, task_id)
    task = _read(folder, "task.json")
    agents_path = _inside(folder, folder / "agents")
    try:
        folders = sorted(p for p in agents_path.iterdir() if p.is_dir()) if agents_path.exists() else []
        # Parent/task/agents were validated above; _unit validates each request.
        # Avoid rewalking those identical parents for every participant.
        agents = []
        for p in folders:
            unit = _inside(agents_path, agents_path / identity(p.name))
            # A reserved directory may predate its atomic request. Only the
            # publisher's empty/temp-only shape is unpublished, never a result,
            # a Job binding, or an unreadable request with missing evidence.
            if not (unit / 'request.json').exists() and all(
                    re.fullmatch(r'request\.json\.(?:[0-9]+\.)?[a-z0-9_]+\.tmp', part.name)
                    and part.is_file() and not part.is_symlink() for part in unit.iterdir()):
                continue
            agents.append(_unit(unit, task_id))
    except OSError as exc:
        raise ReadError(f"Forge participants unreadable: {exc}", 503) from exc
    team = _team(folder, agents)
    return {"id": task_id, "goal": task.get("goal") or "", "status": task.get("status") or "unknown",
            'team': team, 'finish': _finish(task, task_id),
            'kind':'review' if task.get('self_review') else 'source_update' if task.get('source_update') else 'work',
            "created": task.get('created') or '',
            "finished": max([str(task.get('finished') or '')] + [str(unit.get('finished') or '') for unit in agents]),
            "priority": task.get("priority"), "control": _read(folder, "control.json"),
            "max_active_workers": task.get("max_active_workers"),
            "agents": _ancestry(agents), "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "process_liveness": "not_probed"}


def tasks(tree: Path, limit: int = 30) -> list[dict]:
    root = Path(tree) / "memory" / ".forge" / "tasks"
    _inside(Path(tree).resolve(), root)
    try:
        folders = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ReadError(f"Forge tasks unreadable: {exc}", 503) from exc
    return [task_detail(tree, p.name) for p in folders[:min(max(int(limit), 1), 100)]]


def activity(tree: Path, limit: int = 20, cursor: str = '') -> dict:
    """All unfinished participants, plus keyset-paged terminal teams.

    Discovery is not cropped by the recent-task page. In particular a terminal
    parent does not hide an unfinished child. Unknown/missing outcomes stay in
    the active set; neither old mtime nor a missing heartbeat buries a worker.
    """
    root = Path(tree) / 'memory' / '.forge' / 'tasks'
    _inside(Path(tree).resolve(), root)
    after = None
    if cursor:
        try:
            value = json.loads(base64.urlsafe_b64decode(cursor.encode('ascii')).decode('utf-8'))
            if not (isinstance(value, list) and len(value) == 2 and all(isinstance(x, str) for x in value)):
                raise ValueError('invalid key')
            after = tuple(value)
        except (ValueError, UnicodeError, TypeError) as exc:
            raise ReadError('Invalid Forge activity cursor') from exc
    try:
        folders = sorted(p for p in root.iterdir() if p.is_dir())
    except FileNotFoundError:
        return {'active': [], 'recent': [], 'next_cursor': None}
    except OSError as exc:
        raise ReadError(f'Forge tasks unreadable: {exc}', 503) from exc
    active, recent = [], []
    for folder in folders:
        row = task_detail(tree, folder.name)
        team = row['team']
        unfinished = team.get('stops') or (team.get('pending') and team.get('started') and row['status'] == 'active')
        if not row['agents'] and not unfinished:
            continue
        if unfinished or any(not unit.get('custody_recovered') and unit['status'] not in _TERMINAL
               for unit in row['agents']):
            active.append(row)
        else:
            recent.append(row)
    key = lambda row: (str(row.get('finished') or row.get('created') or ''), row['id'])
    active.sort(key=lambda row: (str(row.get('created') or ''), row['id']), reverse=True)
    recent.sort(key=key, reverse=True)
    if after is not None:
        recent = [row for row in recent if key(row) < after]
    count = min(max(int(limit), 1), 100)
    page = recent[:count]
    next_cursor = (base64.urlsafe_b64encode(json.dumps(key(page[-1]), ensure_ascii=False).encode('utf-8')).decode('ascii')
                   if len(recent) > count else None)
    return {'active': active, 'recent': page, 'next_cursor': next_cursor}


def payload(tree: Path, task_id: str, unit_id: str, sha256: str, kind: str = "payload", offset: int = 0, limit: int = 8000) -> dict:
    folder = unit_dir(tree, task_id, unit_id)
    if not isinstance(sha256, str) or not _SHA.fullmatch(sha256):
        raise ReadError("Expected an exact payload SHA-256")
    if kind == "payload":
        path = f"payloads/{sha256}.txt"
    elif kind in _RECORDS:
        path = _RECORDS[kind]
    else:
        raise ReadError("Unsupported Forge content kind")
    offset, limit = int(offset), min(max(int(limit), 1), 8000)
    if offset < 0:
        raise ReadError("Forge page offset outside content")
    digest, size, total, pieces = hashlib.sha256(), 0, 0, []
    decoder = codecs.getincrementaldecoder("utf-8")()
    # Verify the whole source but retain only this Unicode page in memory.
    try:
        with _inside(folder, folder / path).open("rb") as stream:
            while True:
                block = stream.read(128 * 1024)
                digest.update(block)
                size += len(block)
                text = decoder.decode(block, final=not block)
                if total < offset + limit and total + len(text) > offset:
                    pieces.append(text[max(0, offset-total):max(0, min(len(text), offset+limit-total))])
                total += len(text)
                if not block:
                    break
    except FileNotFoundError as exc:
        raise ReadError("Forge content not found", 404) from exc
    except OSError as exc:
        raise ReadError(f"Forge content unreadable: {exc}", 503) from exc
    except UnicodeError as exc:
        raise ReadError("Forge content is not UTF-8", 503) from exc
    if digest.hexdigest() != sha256:
        raise ReadError("Forge content changed; refresh its reference before reading", 409)
    if offset > total:
        raise ReadError("Forge page offset outside content")
    end = min(offset + limit, total)
    return {"sha256": sha256, "size_bytes": size, "total_chars": total,
            "offset": offset, "text": "".join(pieces), "next_offset": end if end < total else None}


def events(tree: Path, task_id: str, unit_id: str, offset: int = 0, limit: int = 50, generation: str = "", after_seq: int = 0) -> dict:
    folder = unit_dir(tree, task_id, unit_id)
    progress = _read(folder, "progress.json")
    current = str(progress.get("generation") or "")
    if generation and generation != current:
        raise ReadError("Forge generation changed; reload participant history", 409)
    offset, limit, after_seq = int(offset), min(max(int(limit), 1), 100), int(after_seq)
    if offset < 0 or after_seq < 0 or (offset == 0 and after_seq != 0):
        raise ReadError("Invalid Forge event offset")
    path = _inside(folder, folder / "events.jsonl")
    rows, next_offset, has_more, pending_tail = [], offset, False, False
    try:
        with path.open("rb") as fh:
            if offset > path.stat().st_size:
                raise ReadError("Forge event cursor is no longer available", 409)
            if offset:
                fh.seek(offset - 1)
                if fh.read(1) != b"\n":
                    raise ReadError("Forge event offset is not a record boundary")
            fh.seek(offset)
            while len(rows) < limit:
                start = fh.tell()
                line = fh.readline(256 * 1024 + 1)
                if not line:
                    break
                if len(line) > 256 * 1024:
                    raise ReadError("Forge event record exceeds page limit", 413)
                if not line.endswith(b"\n"):
                    # A currently appended record is not malformed historical data.
                    pending_tail = True
                    fh.seek(start)
                    break
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError) as exc:
                    raise ReadError("Forge event journal is invalid", 503) from exc
                if not isinstance(row, dict) or not isinstance(row.get("seq"), int):
                    raise ReadError("Forge event journal identity is invalid", 503)
                if row["seq"] != after_seq + len(rows) + 1:
                    raise ReadError("Forge event journal sequence changed", 409)
                rows.append(row)
                next_offset = fh.tell()
            has_more = not pending_tail and bool(fh.read(1))
    except FileNotFoundError:
        if offset:
            raise ReadError("Forge event journal no longer available", 409)
    except OSError as exc:
        raise ReadError(f"Forge event journal unreadable: {exc}", 503) from exc
    return {"events": rows, "next_offset": next_offset, "next_after_seq": after_seq + len(rows),
            "has_more": has_more, "pending_tail": pending_tail, "generation": current}
