"""Observe in_doubt only for authenticated local cases, never the whole house.

Read published manifests and a bounded crash tail directly: RunManager.manifest
can repair a WAL, collect orphan results and write a new manifest on a read.
A source can accept many cases. It is never an executing return.
"""
from __future__ import annotations

from pathlib import Path

from core.secrets import credential_floor
from run_context import RUN_STATUSES
from run_manager import EVENT_SCHEMA, SCHEMA, TERMINAL_STATUSES, RunManager
from run_retention import safe_evidence_stream
from work_overview import _json, _mapping, _matches, _stamp

_MAX_MANIFEST = 128 * 1024
_MAX_WAL_TAIL = 16 * 1024
_NAME = r'(?!\.{1,2}$)[A-Za-z0-9_.-]{1,255}'


def _read(fs, path, *, tail=False):
    file = fs.safe(path)
    signature = RunManager._file_signature(file)
    size = signature[1]
    take = min(size, _MAX_WAL_TAIL) if tail else size
    if take > _MAX_MANIFEST or not fs.charge(take):
        raise ValueError('read_limit')
    with safe_evidence_stream(file) as stream:
        stream.seek(size - take)
        data = stream.read(take)
    if len(data) != take or RunManager._file_signature(fs.safe(path)) != signature:
        raise ValueError('changed')
    return data, signature


def _wal_rows(raw, *, clipped, rid, known):
    """Contiguous complete updates after the published cursor, newest first."""
    if type(known) is not int or known < 0:
        raise ValueError('bad_cursor')
    lines = raw.split(b'\n')
    torn = bool(lines.pop())
    if clipped:
        lines = lines[1:]  # The first row may have started before the read window.
    if not lines and known == 0 and not clipped:
        return [], torn
    updates = []
    expect = None
    for line in reversed(lines):
        event = _mapping(_json(line))
        seq, kind = event.get('seq'), event.get('kind')
        if (event.get('schema') != EVENT_SCHEMA or event.get('run_id') != rid
                or type(seq) is not int or seq < 1 or not isinstance(kind, str)
                or (expect is not None and expect != seq) or seq < known):
            raise ValueError('cursor_or_identity')
        if seq == known:
            return updates, torn
        updates.append((kind, event.get('from_status'), event.get('to_status'),
                        event.get('previous_status'), _stamp(event.get('at'))))
        if seq == known + 1:
            return updates, torn
        expect = seq - 1
    raise ValueError('unobserved_cursor')


def _project(fs, directory, rid, manifest, status, at):
    """Unusable suffixes cannot erase published doubt. Never claim coverage."""
    try:
        raw, signature = _read(fs, directory / 'events.jsonl', tail=True)
        updates, torn = _wal_rows(raw, clipped=signature[1] > len(raw), rid=rid,
                                  known=manifest.get('event_seq'))
        state, stamp, source = status, at, 'manifest'
        for kind, before, after, prior, when in reversed(updates):
            if kind == 'status_changed':
                if before != state or not isinstance(after, str) or after not in RUN_STATUSES:
                    raise ValueError('bad_transition')
                state, stamp, source = after, when or stamp, 'wal_tail'
            elif kind == 'resume_stale_reopened':
                if state != 'cancelled':
                    raise ValueError('bad_reopen')
                state, stamp, source = 'paused', when or stamp, 'wal_tail'
            elif kind in ('resume_stale_closed', 'resume_stale_attention'):
                if prior != state:
                    raise ValueError('bad_guard')
                if kind == 'resume_stale_closed':
                    state, stamp, source = 'cancelled', when or stamp, 'wal_tail'
        if torn:
            fs.warn('wal', 'torn')
        return state, stamp, source, torn
    except (OSError, ValueError, RecursionError, OverflowError):
        fs.warn('wal')
        return status, at, 'manifest', True


def _relation(ctx, refs):
    if (ctx.get('scope') != 'owner' or ctx.get('forge_task_id') or ctx.get('work_alarm_id')
            or ctx.get('hourly_pulse_id') or ctx.get('origin_message_ids')):
        raise ValueError('not_local')
    if (ctx.get('kind') == 'chat_turn' and ctx.get('principal_id') == 'unknown'
            and not ctx.get('work_id') and ctx.get('origin_chat_id') == ctx.get('delivery_chat_id')
            and refs == {('source', ctx.get('origin_chat_id'))}):
        return {'relation': 'source'}
    if (ctx.get('kind') == 'task_window' and ctx.get('principal_id') == 'praxis:self'
            and ctx.get('origin_chat_id') is None and ctx.get('delivery_chat_id') is None
            and refs == {('return', ctx.get('work_id'))}):
        return {'relation': 'return', 'work_id': ctx['work_id']}
    raise ValueError('unproven_relation')


def _inspect(fs, directory, rid, refs):
    path = directory / 'manifest.json'
    raw, signature = _read(fs, path)
    manifest = _mapping(_json(raw))
    ctx = _mapping(manifest.get('context'))
    status = manifest.get('status')
    if (manifest.get('schema') != SCHEMA or ctx.get('run_id') != rid
            or not isinstance(status, str) or status not in RUN_STATUSES):
        raise ValueError('invalid_manifest')
    relation = _relation(ctx, refs) if refs is not None else {}
    if status in TERMINAL_STATUSES and not (
            status == 'cancelled' and _mapping(manifest.get('resume_stale_guard')).get('phase') == 'closed'):
        return None
    at = _stamp(manifest.get('updated_at')) or _stamp(manifest.get('created_at'))
    state, at, source, partial = _project(fs, directory, rid, manifest, status, at)
    if RunManager._file_signature(fs.safe(path)) != signature:
        raise ValueError('manifest_changed')
    if state == 'in_doubt':
        return dict(kind='run', id=rid, state=state, group='reconciliation', status_source=source,
                    partial=partial, at=at.isoformat() if at else None, **relation)
    return None


def collect(fs, links):
    """Only probe names already on admitted cards. No unrelated manifests or WALs."""
    refs = {}
    for wid, (source, runs) in links.items():
        refs.setdefault(source['run_id'], set()).add(('source', source['chat_id']))
        for rid in runs:
            refs.setdefault(rid, set()).add(('return', wid))
    if not refs:
        return []
    buckets = fs.ids('runs', _NAME, 'runs', required=True)
    if not buckets or len(buckets) > 256 or len(buckets) * len(refs) > 65536:
        fs.warn('runs', 'incomplete')
        return []
    items = []
    for rid in sorted(refs):
        try:
            if not _matches(_NAME, rid) or credential_floor(rid):
                raise ValueError('invalid_id')
            # An imported id need not encode its month. Do not guess if two
            # buckets contain the same id (even if only one manifest is valid).
            hits = []
            for bucket in buckets:
                directory = Path('runs') / bucket / rid
                try:
                    fs.safe(directory, directory=True)
                except FileNotFoundError:
                    continue
                hits.append(directory)
            if len(hits) != 1:
                raise ValueError('unresolved_run')
            item = _inspect(fs, hits[0], rid, refs[rid])
            if item:
                items.append(item)
        except (ValueError, TypeError, RecursionError, OverflowError, OSError):
            fs.warn('runs')
    return items


def private_census(fs, *, prefix=''):
    """Private self only. Inspect in_doubt metadata, never tool bodies or titles."""
    root = Path('runs')
    import os
    paths, items = {}, []
    for bucket in fs.ids(root, _NAME, 'runs_inventory', max_entries=256):
        for rid in fs.ids(root / bucket, _NAME, 'runs_inventory', required=True, max_entries=65536):
            paths.setdefault(os.path.normcase(rid), []).append((rid, root / bucket / rid))
    for matches in paths.values():
        # Test the literal prefix before manifest/WAL reads, but after grouping
        # aliases: a differently cased duplicate on Windows still conflicts.
        if prefix and not any(rid.startswith(prefix) for rid, _ in matches):
            continue
        if len(matches) != 1:
            fs.warn('runs', 'duplicate')
            continue
        rid, directory = matches[0]
        try:
            if credential_floor(rid):
                raise ValueError('invalid_id')
            item = _inspect(fs, directory, rid, None)
            if item:
                items.append(item)
        except (ValueError, TypeError, RecursionError, OverflowError, OSError):
            fs.warn('runs')
            if fs.remaining <= _MAX_MANIFEST:
                break
    return items
