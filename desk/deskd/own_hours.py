"""Read-only, profile-local index of independent hours in durable run manifests.

The pulse ledger and turn summaries are lossy tails; neither is a second event
source. The run's context is immutable (run_context.RunContext), its top-level
status is not. Keep no goals, summaries, results or rendered captions here.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from threading import Lock

_MONTH = re.compile(r'[0-9]{4}-(?:0[1-9]|1[0-2])')
_RUN = re.compile(r'run-[0-9]{8}T[0-9]{6,12}Z?-[0-9a-f]{8}')
_OUTCOMES = ('done', 'failed', 'blocked', 'paused', 'running', 'cancelled')
_MAX_MANIFEST = 16 * 1024 * 1024
_NOT_HOUR = object()


def instant(value):
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
        if parsed and parsed.tzinfo:
            return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _stamp(path: Path, *, directory=True):
    info = path.lstat()
    if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else
                    stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise OSError('unsafe run entry')
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


@lru_cache(maxsize=8)
def _names(path, version, pattern):
    with os.scandir(path) as entries:
        # Include broken or linked names: _stamp rejects them and marks a gap.
        result = tuple(e.name for e in entries if pattern.fullmatch(e.name))
    if _stamp(path) != version:
        raise OSError('run listing changed')
    return result


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('duplicate field')
    return data


def _read(file, version):
    if version[-1] > _MAX_MANIFEST:
        return None
    with file.open('rb') as source:
        raw = source.read(version[-1] + 1)
    if len(raw) != version[-1] or _stamp(file, directory=False) != version:
        raise OSError('run changed')
    try:
        data = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    ctx = data.get('context') if isinstance(data, dict) else None
    if not isinstance(ctx, dict) or ctx.get('run_id') != file.parent.name:
        return None
    pulse = ctx.get('hourly_pulse_id')
    if (ctx.get('kind') != 'task_window' or ctx.get('principal_id') != 'praxis:self'
            or ctx.get('scope') != 'owner' or ctx.get('origin_chat_id') is not None
            or ctx.get('delivery_chat_id') is not None or ctx.get('origin_message_ids')
            or not isinstance(pulse, str) or not pulse.strip()):
        return _NOT_HOUR
    moment = instant(data.get('created_at'))
    if moment is None:
        return None
    status = data.get('status')
    # An explicit /continue clones the pulse ID, not a new hourly claim.
    # Do not retain an arbitrary string from an untrusted manifest.
    pulse_key = hashlib.sha256(pulse.encode('utf8', 'surrogatepass')).digest()
    return (moment, status if status in _OUTCOMES else 'unknown', pulse_key,
            status not in (*_OUTCOMES, 'in_doubt', 'pending'))


class _Index:
    def __init__(self):
        self.lock = Lock()
        self.buckets = {}
        self.ordinary = set()
        self.watch = {}
        self.ambiguous = False

    def discover(self, root):
        # A new run changes its month, not necessarily the runs directory.
        # Only list a changed month; don't re-open every chat turn when it grows.
        buckets = {}
        incomplete = False
        for name in _names(root, _stamp(root), _MONTH):
            try:
                buckets[root / name] = _stamp(root / name)
            except OSError:
                incomplete = True
        if buckets != self.buckets:
            paths = set()
            for folder, version in list(buckets.items()):
                try:
                    paths.update(folder / name for name in _names(folder, version, _RUN))
                except OSError:
                    incomplete = True
                    del buckets[folder]  # retry even if its timestamp does not change
            counts = Counter(p.name for p in paths)
            self.ambiguous = len(counts) != len(paths)
            self.ordinary.intersection_update(p for p in paths
                if self.buckets.get(p.parent, ())[:2] == buckets[p.parent][:2])
            self.watch = {p: self.watch.get(p, (None, None)) for p in paths
                          if counts[p.name] == 1 and p not in self.ordinary}
            self.buckets = buckets
        return incomplete or self.ambiguous

    def rows(self, root, recent):
        # A fast chat must not queue behind an entire cold historical read.
        # Share discovery and metadata, never hold the lock over manifest I/O.
        with self.lock:
            incomplete = self.discover(root)
            watch = self.watch
            entries = [(p, pair) for p, pair in watch.items()
                       if recent is None or pair[0] is not None or p.name in recent]
            incomplete |= len(entries) != len(watch)
        result = []
        for path, (previous, record) in entries:
            try:
                _stamp(path)
                file = path / 'manifest.json'
                version = _stamp(file, directory=False)
                if previous != version:
                    record = _read(file, version)
                    with self.lock:
                        if self.watch is watch and path in watch:
                            if record is _NOT_HOUR:
                                self.ordinary.add(path)
                                del watch[path]
                            else:
                                watch[path] = version, record
            except OSError:
                incomplete = True
                continue  # creation can precede manifest publication
            if record is None:
                incomplete = True
            elif record is not _NOT_HOUR:
                moment, outcome, pulse, bad_status = record
                incomplete |= bad_status
                result.append((moment, path.name, outcome, pulse))
        # Keep the first observed run, never replace a failed hour by its clone's success.
        distinct = {}
        for moment, name, outcome, pulse in sorted(result):
            distinct.setdefault(pulse, (moment, name, outcome))
        return list(distinct.values()), incomplete or len(distinct) != len(result)


@lru_cache(maxsize=4)
def _index(root, identity):
    return _Index()


def page(tree: Path, limit: int, before: str = '', *, recent=None) -> dict:
    """Exclusive (UTC instant, run ID) keyset; stable across inserts and pruning."""
    limit = max(1, min(limit, 600))
    if before:
        stamp, _, rid = before.partition('!')
        at = instant(stamp)
        if at is None or not _RUN.fullmatch(rid):
            raise ValueError('invalid hour cursor')
    memory = tree.absolute() / 'memory'
    try:
        _stamp(memory)
        root = memory / 'runs'
        index = _index(root, _stamp(root)[:2])
        records, incomplete = index.rows(root, recent)
    except OSError:
        records, incomplete = [], True
    if before:
        records = [r for r in records if r[:2] < (at, rid)]
    selected = records[-limit:]
    def iso(moment):
        return moment.isoformat().replace('+00:00', 'Z')
    rows = [dict(timestamp=iso(t), system=True, kind='own_hour', source_id='hour:' + run,
                 outcome=outcome) for t, run, outcome in selected]
    cursor = iso(selected[0][0]) + '!' + selected[0][1] if len(records) > limit else ''
    return {'rows': rows, 'next_before': cursor, 'incomplete': incomplete}
