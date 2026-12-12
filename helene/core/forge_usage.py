"""Append-only task-wide observations; unknown provider spend is never zero."""
from __future__ import annotations
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
import time
from pathlib import Path
import uuid
from forge_runtime import _sync_directory as sync_directory


_INDEX = {}
_MAX_INDEXED_TASKS = 16


@contextmanager
def _lock(directory):
    directory=Path(directory)
    directory.mkdir(parents=True,exist_ok=True)
    with (directory/'.usage.lock').open('a+b') as handle:
        if os.name=='nt':
            import msvcrt
            # A byte-range lock may extend past EOF. Reading its first byte
            # before acquisition races another writer and fails with EACCES.
            deadline = time.monotonic() + 10
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.02)
        else:
            import fcntl
            fcntl.flock(handle.fileno(),fcntl.LOCK_EX)
        yield


def _read_prefix(path: Path, offset: int = 0):
    events = []
    try:
        stream = path.open('rb')
    except FileNotFoundError:
        return events, 0, b''
    with stream:
        stream.seek(offset)
        for raw in stream:
            if not raw.endswith(b'\n'):
                return events, offset, raw
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get('schema') != 1 or not value.get('event_id'):
                raise ValueError('corrupt Forge usage ledger')
            events.append(value)
            offset += len(raw)
    return events, offset, b''


def rows(directory):
    events, _, _ = _read_prefix(Path(directory) / 'usage-ledger.jsonl')
    return events


def _preserve_torn_tail(path: Path, offset: int, tail: bytes) -> None:
    digest = hashlib.sha256(tail).hexdigest()
    evidence = path.parent / f'usage-torn-{offset}-{digest}.bin'
    if evidence.exists():
        if evidence.read_bytes() != tail:
            raise ValueError('Forge usage tail evidence differs from the ledger')
    else:
        temp = evidence.with_name(f'{evidence.name}.{uuid.uuid4().hex}.tmp')
        try:
            with temp.open('xb') as stream:
                stream.write(tail)
                stream.flush()
                os.fsync(stream.fileno())
            temp.replace(evidence)
        finally:
            temp.unlink(missing_ok=True)
    sync_directory(path.parent)
    with path.open('r+b') as stream:
        stream.truncate(offset)
        stream.flush()
        os.fsync(stream.fileno())


def _signature(path: Path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_index(path: Path) -> dict:
    stamp = _signature(path)
    cached = _INDEX.get(path)
    offset = 0
    index = {}
    if cached and stamp:
        previous, candidate = cached
        if stamp == previous or (stamp[:2] == previous[:2] and stamp[2] > previous[2]):
            offset, index = previous[2], candidate
    new_events, end, tail = _read_prefix(path, offset)
    if tail:
        _preserve_torn_tail(path, end, tail)
    for event in new_events:
        ident = event['event_id']
        if ident in index and index[ident] != event:
            raise ValueError('Forge usage ledger has conflicting observations')
        index[ident] = event
    return index


def record(directory, *, unit_id, generation, call_id, kind, usage=None, **evidence):
    directory=Path(directory)
    identity=[directory.name,unit_id,generation,call_id,kind]
    if "attempt" in evidence:
        identity.append(evidence["attempt"])
    digest=hashlib.sha256(json.dumps(identity,separators=(',',':')).encode()).hexdigest()
    value={'schema':1,'event_id':digest,'task_id':directory.name,'unit_id':unit_id,
           'generation':generation,'call_id':call_id,'kind':kind,'usage':usage,
           'at':dt.datetime.now(dt.timezone.utc).isoformat(),**evidence}
    with _lock(directory):
        path = directory.resolve() / 'usage-ledger.jsonl'
        index = _read_index(path)
        prior = index.get(digest)
        if prior:
            if any(prior.get(k)!=value.get(k) for k in value if k!='at'):
                raise ValueError('Forge usage identity bound to different observation')
            return prior
        with path.open('ab') as stream:
            stream.write(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()+b'\n')
            stream.flush();os.fsync(stream.fileno())
        if not index:
            sync_directory(path.parent)
        index[digest] = value
        if len(_INDEX) >= _MAX_INDEXED_TASKS and path not in _INDEX:
            _INDEX.clear()
        _INDEX[path] = (_signature(path), index)
    return value


def summary(directory):
    events=rows(directory)
    calls={}
    unresolved_attempts={}
    total_in=total_out=0
    unknown_usage=0
    for event in events:
        key=(event['unit_id'],event['generation'],event['call_id'])
        attempt = (*key, event.get('attempt', 0))
        if event['kind']=='model_start':
            calls.setdefault(key,'unknown')
            unresolved_attempts[attempt] = key
        elif event['kind']=='model_result':
            calls[key]='observed'
            unresolved_attempts.pop(attempt, None)
            usage=event.get('usage')
            measured = isinstance(usage, dict) and any(
                usage.get(field) for field in ('in', 'out', 'input_tokens', 'output_tokens',
                                                'cache_read', 'cache_write', 'cache_creation'))
            if not isinstance(usage, dict) or (not measured and event.get('usage_reported') is not True):
                unknown_usage += 1
            else:
                total_in+=int(usage.get('in',usage.get('input_tokens',0)) or 0)
                total_out+=int(usage.get('out',usage.get('output_tokens',0)) or 0)
        elif event['kind']=='transport_unknown':
            unresolved_attempts.pop(attempt, None)
            unknown_usage += 1
        elif event['kind']=='transport_refused':
            unresolved_attempts.pop(attempt, None)
    unknown_calls = {key for key, status in calls.items() if status == 'unknown'}
    unknown_calls.update(unresolved_attempts.values())
    return {'schema':1,'events':len(events),'logical_calls':len(calls),
            'unknown_calls':len(unknown_calls),
            'unknown_usage_observations':unknown_usage,'observed_input_tokens':total_in,
            'observed_output_tokens':total_out,'cost':None,'cost_status':'unknown',
            'tree_caps':{'max_total_units':None,'max_depth':None,'max_children':None,
                         'max_tree_iters':None,'max_tree_tokens':None,'max_tree_cost':None}}
