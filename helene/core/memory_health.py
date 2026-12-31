"""Fresh, content-free diagnostics and byte-preserving framing repair for life days.

No profile/path parameter. A token binds a proposed change, not permission to
perform it. The tool boundary separately checks the caller for each operation.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime
import hashlib
import io
import json
import os
import re
import stat
import tempfile
from pathlib import Path

import memory_life as life
import memory_provenance as proof
from keat_epoch import ContractError, _sync_directory

_SAMPLE = 16
_MAX_ROW = 4 << 20
_MAX_REPAIR = 32 << 20
_FRAMING = {'missing_final_lf', 'utf8_bom', 'joined_events'}


class _Refusal(Exception):
    """Only constant machine-readable codes, never an exception/path from disk."""


def _day(value):
    try:
        return (type(value) is str and len(value) == 10
                and datetime.date.fromisoformat(value).isoformat() == value)
    except ValueError:
        return False


def _directory(*parts, create=False):
    path = Path(life.MEM_DIR)
    for component in ('', *parts):
        path = path / component
        if create and component:
            path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or _reparse(info):
            raise _Refusal('unsafe_path')
    return path


def _events():
    path = _directory('life', 'events')
    if path != life.EVENTS_DIR:
        raise _Refusal('unsafe_path')
    return path


def _reparse(info):
    return getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _stamp(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _reparse(info):
        raise _Refusal('unsafe_path')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _source(path, stamp):
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags | getattr(os, 'O_NONBLOCK', 0)), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size) != stamp[:3]:
            raise _Refusal('changed')
        yield stream


def _read(path):
    stamp = _stamp(path)
    if stamp[2] > _MAX_REPAIR:
        raise _Refusal('day_too_large')
    with _source(path, stamp) as stream:
        data = stream.read(stamp[2] + 1)
    if len(data) != stamp[2] or _stamp(path) != stamp:
        raise _Refusal('changed')
    return data


class _Report:
    def __init__(self):
        self.issues, self.warnings = [], []
        self.issue_count = self.warning_count = self.nul_bytes = self.nul_runs = 0
        self.records = 0
        self.repairable = True

    def add(self, day, line, reason, *, warning=False, **facts):
        if warning:
            self.warning_count += 1
            sample = self.warnings
        else:
            self.issue_count += 1
            sample = self.issues
        if reason not in _FRAMING:
            self.repairable = False
        if len(sample) < _SAMPLE:
            sample.append(dict(day=day, line=line, reason=reason, **facts))

    def facts(self):
        data = dict(records=self.records, issue_count=self.issue_count, issues=self.issues,
                    warning_count=self.warning_count, warnings=self.warnings,
                    sample_truncated=max(self.issue_count, self.warning_count) > _SAMPLE)
        if self.nul_bytes:
            data.update(nul_bytes=self.nul_bytes, nul_runs=self.nul_runs,
                        needs_original_copy=True, lost_events=None)
        return data


def _valid(row, path):
    try:
        if not proof._valid_event(row, path):
            return False
        # A surrogate escape or non-finite value must not enter the writer's
        # strict UTF-8 surface. Never use these re-encoded bytes for repair.
        json.dumps(row, ensure_ascii=False, allow_nan=False).encode('utf-8')
        proof._revision_rank(row)
        return True
    except (TypeError, ValueError, RecursionError, OverflowError):
        return False


def _split_pair(text, path):
    # Exactly two adjacent complete objects. A quoted '}{' is never a boundary.
    if '}{' not in text:
        return None
    try:
        left, offset = json.JSONDecoder(object_pairs_hook=proof._unique_members).raw_decode(text)
        if not isinstance(left, dict) or text[offset-1:offset+1] != '}{':
            return None
        right = proof._json_object(text[offset:])
        if _valid(left, path) and _valid(right, path):
            return offset, left, right
    except (ValueError, RecursionError):
        pass
    return None


def _scan(path, stream, report, output=None):
    """Use physical LF like publication. Keep the original bytes, including CRLF."""
    day = path.stem
    seen = set()
    line = offset = 0
    while raw := stream.readline(_MAX_ROW + 1):
        line += 1
        start, offset = offset, offset + len(raw)
        if len(raw) > _MAX_ROW:
            raise _Refusal('row_too_large')
        if b'\x00' in raw:
            count = raw.count(b'\x00')
            runs = sum(1 for _ in re.finditer(b'\x00+', raw))
            try:
                suffix = proof._json_object(raw.rpartition(b'\x00')[2].decode('utf-8'))
            except (UnicodeDecodeError, RecursionError):
                suffix = {}
            report.nul_bytes += count
            report.nul_runs += runs
            report.add(day, line, 'nul_gap', byte_offset=start + raw.index(b'\x00'),
                       nul_bytes=count, nul_runs=runs, valid_suffix_event=_valid(suffix, path))
            continue
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError as error:
            report.add(day, line, 'invalid_utf8', byte_offset=start + error.start)
            continue
        bom = line == 1 and text.startswith('\ufeff')
        if bom:
            report.add(day, line, 'utf8_bom')
            text = text[1:]
        if not raw.endswith(b'\n'):
            report.add(day, line, 'missing_final_lf')
            text += '\n'
        if not text.strip() and not bom and raw.endswith(b'\n'):
            if output is not None:
                output.write(raw)
            continue
        try:
            row = proof._json_object(text)
        except RecursionError:
            row = {}
        if row:
            rows = (row,)
        else:
            pair = _split_pair(text, path)
            if not pair:
                report.add(day, line, 'invalid_json')
                continue
            split, *rows = pair
            text = text[:split] + '\n' + text[split:]
            report.add(day, line, 'joined_events')
        # Ordinary evidence uses splitlines(), which additionally recognizes
        # Unicode separators. Never certify a row those two readers disagree on.
        if len(text.splitlines()) != len(rows):
            report.add(day, line, 'ambiguous_separator', warning=True)
        for row in rows:
            # Revealing (or hiding on undo) a conversation would also change
            # its saved cursor and potentially invalidate a dependent recap.
            # A final LF alone leaves the ordinary reader's record set intact.
            if (bom or len(rows) > 1) and row.get('kind') == 'conversation_message':
                report.add(day, line, 'offline_reconciliation_required', warning=True)
            if not _valid(row, path):
                report.add(day, line, 'unindexable_event', warning=True)
            elif row['id'] in seen:
                report.add(day, line, 'duplicate_event', warning=True)
            else:
                seen.add(row['id'])
                report.records += 1
        if output is not None:
            output.write(text.encode('utf-8'))
    return offset


def check():
    """Scan event journals only. A clean framing scan is not a compact proof."""
    report = _Report()
    days = 0
    unavailable = False
    try:
        root = _events()
        stamps = {}
        paths = sorted(p for p in root.iterdir() if p.suffix == '.jsonl')
        for path in paths:
            if not _day(path.stem):
                report.add('', 0, 'unexpected_filename')
                unavailable = True
                continue
            try:
                stamp = _stamp(path)
                with _source(path, stamp) as stream:
                    size = _scan(path, stream, report)
                if size != stamp[2] or _stamp(path) != stamp:
                    raise _Refusal('changed')
                stamps[path] = stamp
                days += 1
            except (_Refusal, OSError) as exc:
                report.add(path.stem, 0, str(exc) if isinstance(exc, _Refusal) else 'io_error')
                unavailable = True
        if not unavailable and (sorted(p for p in _events().iterdir() if p.suffix == '.jsonl') != paths
                                or any(_stamp(p) != stamps[p] for p in paths)):
            raise _Refusal('changed')
    except (_Refusal, OSError) as exc:
        report.add('', 0, str(exc) if isinstance(exc, _Refusal) else 'io_error')
        unavailable = True
    status = 'unavailable' if unavailable else 'damaged' if report.issue_count else 'clean'
    return dict(ok=status == 'clean', status=status, scope='event_framing', days=days,
                **report.facts())


def _token(action, day, original, fixed):
    digest = hashlib.sha256(f'life-framing-v1:{action}:{day}:'.encode())
    for data in (original, fixed):
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def _backup(day, token, *, create=False):
    return _directory('.state', 'life', 'journal-repairs', create=create) / f'{day}-{token}.bak'


def _write(fd, payload):
    with os.fdopen(fd, 'wb') as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _save_original(path, original):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0), 0o600)
    except FileExistsError:
        pass  # Re-applying after an undo: verify, never overwrite a backup.
    else:
        try:
            _write(fd, original)
        except OSError:
            path.unlink(missing_ok=True)
            raise
    if _read(path) != original:
        raise _Refusal('backup_mismatch')
    # journal-repairs, life and .state may all be new. A previous attempt
    # may have reached the same file but failed to commit a directory entry.
    for folder in path.parents[:4]:
        _sync_directory(folder)


def _publish(path, expected, replacement, result):
    fd, name = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
    staged = Path(name)
    try:
        _write(fd, replacement)
        if _read(staged) != replacement:
            raise _Refusal('staging_failed')
        if _events() != path.parent or _read(path) != expected:
            raise _Refusal('changed')
        os.replace(staged, path)
        result['changed'] = True
        _sync_directory(path.parent)
        if _read(path) != replacement:
            raise _Refusal('verification_failed')
    finally:
        staged.unlink(missing_ok=True)


def repair(action='preview', day='', token=''):
    """Derive both sides (even undo) from fresh bytes; compare and commit under the append guard."""
    result = dict(ok=False, status='refused', changed=False)
    if type(action) is not str or action not in ('preview', 'apply', 'undo'):
        return dict(result, reason='invalid_action')
    if not _day(day):
        return dict(result, reason='invalid_day')
    result['day'] = day
    if type(token) is not str or (token != '' if action == 'preview' else
                                  not re.fullmatch('[a-f0-9]{64}', token)):
        return dict(result, reason='invalid_token')
    try:
        path = _events() / f'{day}.jsonl'
        current = _read(path)
        original = _read(_backup(day, token)) if action == 'undo' else current
        report, output = _Report(), io.BytesIO()
        _scan(path, io.BytesIO(original), report, output)
        result.update(report.facts())
        if not report.repairable:
            raise _Refusal('unproven_loss' if report.nul_bytes else 'ambiguous')
        if not report.issue_count:
            raise _Refusal('no_framing_damage')
        fixed = output.getvalue()
        if len(fixed) > _MAX_REPAIR:
            raise _Refusal('day_too_large')
        apply_token = _token('apply', day, original, fixed)
        undo_token = _token('undo', day, original, fixed)
        if action == 'preview':
            return dict(result, ok=True, status='preview', token=apply_token)
        undo = action == 'undo'
        if token != (undo_token if undo else apply_token) or (undo and current != fixed):
            raise _Refusal('stale_token')
        # Parsing can take time. Lock only the commit, rechecking all bytes
        # under the same cross-process lock the actual daily writer acquires.
        import forks_runtime
        import forks_service
        _directory('.state', create=True)
        if forks_service._mode(life.MEM_DIR) in ('active', 'rollback') or forks_runtime.active() is not None:
            raise _Refusal('offline_reconciliation_required')
        # Same lease and lock order as a file-mode append. A cutover must not
        # get between checking a day and replacing it, including on undo.
        with life._file_writer(), life._event_write_guard(path):
            if _events() != path.parent or _read(path) != current:
                raise _Refusal('changed')
            if not undo:
                _save_original(_backup(day, undo_token, create=True), original)
            _publish(path, current, original if undo else fixed, result)
        return dict(result, ok=True, status='undone' if undo else 'applied',
                    **({} if undo else {'token': undo_token}))
    except (_Refusal, OSError, ContractError, RuntimeError) as exc:
        if result['changed']:
            result['status'] = 'unverified'
            if action == 'apply':
                result['token'] = undo_token
        return dict(result, reason=str(exc) if isinstance(exc, _Refusal) else 'io_error')
