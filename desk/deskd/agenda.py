"""Read one tasks.json snapshot without importing the selected agent or taking its locks.

The standalone desk does not ship the scheduler. Mirror its pending/claim/hold
rules for display only. Never call tasks.due(): it creates the first recurrence.

GET /api/agenda serves the complete non-terminal list for owner-side paging;
snapshot_at is the observation time, not the modification time. Both counts
are unknown on missing, malformed, oversized or unreadable input. The state
header exposes only source and the next future wake/window by schedule. This
doesn't assert liveness, unpaused background mode or delivery authority.
"""
from __future__ import annotations

from collections import Counter
import datetime as dt
import json
from pathlib import Path
import re


_MAX_BYTES = 16 * 1024 * 1024
_CLOSED = {'done', 'cancelled', 'canceled', 'failed', 'expired', 'delivered', 'completed'}
_WAKES = {'wake', 'window'}
_FIELDS = ('id', 'kind', 'goal', 'target', 'when', 'recur', 'status', 'created', 'work_id', 'after_run')
_FORGE_TERMINAL = ('done', 'error', 'failed', 'stalled', 'stopped', 'timed_out')


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate schedule field')
    return result


def _invalid_number(value):
    raise ValueError('invalid schedule number')


def _read(path: Path) -> list[dict]:
    # A writer replaces this file atomically. Opening once also keeps paging
    # independent of a replacement between the first and last displayed row.
    with path.open('rb') as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError('schedule too large')
    items = json.loads(raw.decode('utf8'), object_pairs_hook=_object, parse_constant=_invalid_number)
    if not isinstance(items, list):
        raise ValueError('schedule must be a list')
    for row in items:
        if not isinstance(row, dict) or not all(row.get(k) for k in ('id', 'kind', 'status')):
            raise ValueError('missing schedule identity')
        for key in _FIELDS:
            value = row.get(key)
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError('invalid schedule field')
                value.encode('utf8')  # Reject escaped lone surrogates before HTTP/WS serialization.
    return items


def _deadline(when: str | None) -> dt.datetime | None:
    if not when:
        return None
    try:
        stamp = dt.datetime.fromisoformat(when)
        # Legacy naive dates are wall times on the runner, not on the phone.
        local = stamp.astimezone()  # Also representable by the local state header.
        return stamp if stamp.tzinfo is not None else local
    except (OSError, ValueError, OverflowError):
        return None


def _dependency(row: dict) -> tuple[list[str] | None, bool]:
    dep, receipt = row.get('after_forge'), row.get('forge_result')
    if not (isinstance(dep, list) and len(dep) == 2 and all(isinstance(x, str) for x in dep)
            and re.fullmatch(r'code-[0-9a-f]{8}', dep[0]) and re.fullmatch(r'agent-[0-9a-f]{8}', dep[1])):
        return None, False
    # Only an observation of a matching terminal receipt, never the result,
    # its contents, or authority to run. A failed worker can have a receipt.
    ready = (isinstance(receipt, dict) and [receipt.get('task_id'), receipt.get('agent_id')] == dep
             and receipt.get('status') in _FORGE_TERMINAL
             and isinstance(receipt.get('result_sha256'), str)
             and re.fullmatch('[0-9a-f]{64}', receipt['result_sha256']) is not None)
    return dep, ready


def _eligibility(row, duplicate, dep, deadline, now):
    if duplicate or row['status'] != ('focus_pending' if row.get('work_id') else 'pending'):
        return 'verify'
    claim = row.get('claim')
    if claim:
        return 'claimed' if isinstance(claim, dict) and not claim.get('failed_without_output') else 'verify'
    if row.get('after_run'):
        return 'waiting_run'
    if dep and not row.get('forge_result'):
        return 'waiting_forge'
    # Only the runner can confirm current ownership, the work card, prior
    # runs and the selected worker's exact receipt. Never advertise an
    # unconditional time just because a receipt has appeared in the file.
    if row.get('work_id') or 'after_forge' in row or 'forge_result' in row:
        return 'verify'
    if row['kind'] not in _WAKES and row['kind'] not in ('note', 'message', 'email'):
        return 'verify'
    if not row.get('when'):
        return 'recurring' if row.get('recur') else 'due'
    if deadline is None:
        return 'verify'
    return 'scheduled' if deadline > now else 'due'


def snapshot(path: Path, *, summary: bool = False) -> dict:
    """The state poll uses the same selector but never builds or returns private rows."""
    now = dt.datetime.now(dt.timezone.utc)
    view = {'snapshot_at': now.isoformat(), 'source': 'error', 'complete': False,
            'next_wake': None, 'active_count': None, 'total': None}
    if not summary:
        view['active'] = []
    try:
        items = _read(path)
    except FileNotFoundError:
        return {**view, 'source': 'missing'}
    except (OSError, ValueError, RecursionError):
        return view

    identities = Counter(row['id'] for row in items)
    count, earliest = 0, None
    for row in items:
        if row['status'] in _CLOSED:
            continue
        count += 1
        if summary and row['kind'] not in _WAKES:
            continue
        deadline = _deadline(row.get('when'))
        dep, ready = _dependency(row)
        state = _eligibility(row, identities[row['id']] != 1, dep, deadline, now)
        if state == 'scheduled' and row['kind'] in _WAKES and (earliest is None or deadline < earliest):
            earliest = deadline
        if not summary:
            view['active'].append({**{k: row.get(k) for k in _FIELDS}, 'eligibility': state,
                                   'when_at': deadline.isoformat() if deadline else None,
                                   'claimed': bool(row.get('claim')), 'after_forge': dep, 'forge_ready': ready})
    if not summary:
        view['active'].sort(key=lambda row: row['created'] or '', reverse=True)
    return {**view, 'source': 'ok', 'complete': True, 'active_count': count, 'total': len(items),
            'next_wake': earliest.isoformat() if earliest else None}
