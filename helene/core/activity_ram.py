"""Disposable cross-journal history. A record is evidence as recorded, not current truth.

One writer/reader at a time in the analytics process. Each changed file is
published as one transaction. File metadata saves work; it does not prove a
match. Original bytes are re-opened separately from the index.
"""
from __future__ import annotations

import hashlib
import re
import activity_desktop
import os
from pathlib import Path
import sqlite3
import time
import uuid

import activity_life
import activity_query
import activity_runs
import activity_traces
import activity_work
from run_retention import safe_evidence_stream, _strict_json_loads


SOURCES = (activity_runs, activity_work, activity_life, activity_traces, activity_desktop)
SCHEMA = '''
CREATE TABLE source(path TEXT PRIMARY KEY, format TEXT, stamp TEXT, size INTEGER,
                    prefix_digest TEXT, lines INTEGER, issue TEXT) WITHOUT ROWID;
CREATE TABLE record(id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL REFERENCES source(path) ON DELETE CASCADE,
                    line INTEGER, offset INTEGER, size INTEGER, sha256 TEXT, issue TEXT,
                    UNIQUE(path,line));
CREATE INDEX record_issue ON record(issue) WHERE issue IS NOT NULL;
CREATE INDEX source_issue ON source(issue) WHERE issue IS NOT NULL;
'''


def _stamp(st):
    return ':'.join(map(str, (st.st_dev, st.st_ino, getattr(st, 'st_birthtime_ns', 0) if os.name == 'nt' else st.st_ctime_ns, st.st_mtime_ns, st.st_size)))


def _digest_prefix(stream, size):
    digest = hashlib.sha256()
    while size:
        part = stream.read(min(size, 1024 * 1024))
        if not part:
            raise OSError('short read')
        digest.update(part)
        size -= len(part)
    return digest


class History:
    def _open(self, path):
        if os.name == 'nt':
            from forks_io import windows_source
            return windows_source(self.base, path.relative_to(self.base))
        return safe_evidence_stream(path)

    def __init__(self, base):
        self.base = Path(base).resolve(strict=True)
        # _serve joins each scanner slice before it touches the connection.
        self.db = sqlite3.connect(':memory:', cached_statements=64, check_same_thread=False)
        self.incarnation = uuid.uuid4().hex
        self.revision = self.passes = 0
        self.progress = dict(phase='cold', scanned=0)
        self.finished_at = None
        self.failed_walks = []
        self.gaps = None
        self.checked_revision = None
        self._proofs = {}
        self.db.executescript('PRAGMA foreign_keys=ON; PRAGMA temp_store=MEMORY; '
                              'PRAGMA journal_mode=MEMORY; ' + SCHEMA + '\n' +
                              '\n'.join(module.SCHEMA for module in SOURCES))
        for arity in (1, 3):
            self.db.create_function('original', arity, self.original)
        activity_desktop.register(self.db)
        self.db.create_function('verify_journal', 1, self.verify_journal)

    def verify_journal(self, rid):
        """An outbox ACK depends on the entire log, not just its last row.

        On change fail the read (including aggregate queries), rather than
        silently comparing two pages with different delivery evidence.
        """
        if rid is None:
            return None
        key, size, digest = self.db.execute(
            'SELECT s.path,s.size,s.prefix_digest FROM record r JOIN source s ON r.path=s.path '
            'WHERE r.id=?', (rid,)).fetchone()
        outbox = key.startswith('memory/.state/telegram_outbox/entries/')
        if not digest or not (outbox or re.fullmatch(r'memory/groups/window(?:-[0-9a-f]{8})?\.jsonl', key)):
            raise ValueError('not an indexed delivery journal')
        path = self.base / key
        if path in self._proofs and self._proofs[path][0] == _stamp(path.lstat()):
            return 1  # rechecked before releasing the entire result
        with self._open(path) as stream:
            before = os.fstat(stream.fileno())
            if before.st_size != size or _digest_prefix(stream, size).hexdigest() != digest:
                raise ValueError('delivery archive changed')
            guard = None
            if outbox:
                guard = path.parent.parent / 'quarantine' / ('.' + path.name + '.repair')
                try:
                    guard.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError('outbox being repaired')
            if _stamp(path.lstat()) != _stamp(before):
                raise ValueError('delivery archive changed')
            self._proofs[path] = (_stamp(before), guard)
            return 1

    def close(self):
        self.db.close()

    def original(self, rid, offset=0, size=None):
        """original(id) returns UTF-8 or bytes. Three arguments always return bytes.

        IDs refer to one incarnation. A stale record must not silently open
        somebody else's bytes. Blobs are file references, not ingestion-time
        content proofs: compare their sha256 with the WAL for delivery evidence.
        """
        if rid is None:  # outer join: no record, not a stale record
            return None
        row = self.db.execute('SELECT r.path,r.offset,r.size,r.sha256,s.stamp '
                              'FROM record r JOIN source s ON s.path=r.path WHERE r.id=?', (rid,)).fetchone()
        if not row:
            raise ValueError('unknown record')
        path, pos, total, digest, stamp = row
        if type(offset) is not int or not 0 <= offset <= total:
            raise ValueError('invalid byte offset')
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError('invalid byte count')
        length = total-offset if size is None else min(size, total-offset)
        if length > self.db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH):
            raise ValueError('request a byte range')
        with self._open(self.base / path) as stream:
            current = _stamp(os.fstat(stream.fileno()))
            if not digest and current != stamp:
                raise ValueError('blob changed')
            if digest and length != total:
                stream.seek(pos)
                if _digest_prefix(stream, total).hexdigest() != digest:
                    raise ValueError('record changed')
            stream.seek(pos+offset)
            data = stream.read(length)
            if (len(data) != length or (digest and length == total and hashlib.sha256(data).hexdigest() != digest)
                    or current != _stamp(os.fstat(stream.fileno()))
                    or current != _stamp((self.base / path).lstat())):
                raise ValueError('source changed')
        if size is None:
            try:
                return data.decode('utf-8')
            except UnicodeDecodeError:
                pass
        return data

    def _record(self, module, key, fmt, line, pos, data, size):
        digest = hashlib.sha256(data).hexdigest() if data is not None else None
        rid = self.db.execute('INSERT INTO record(path,line,offset,size,sha256) VALUES(?,?,?,?,?)',
                              (key, line, pos, size, digest)).lastrowid
        self.db.execute('SAVEPOINT project')
        try:
            if fmt == 'jsonl' and not data.endswith(b'\n'):
                raise ValueError('unfinished line')
            if fmt in ('jsonl', 'json'):
                value = _strict_json_loads(data)
            elif fmt == 'text':
                value = data.decode('utf-8')
            elif fmt == 'blob':
                value = None
            else:
                raise RuntimeError('unexpected source format')
            module.index(self.db, rid, key, line, value)
        except (ValueError, TypeError, LookupError, OverflowError, RecursionError,
                AttributeError, sqlite3.IntegrityError) as exc:
            self.db.execute('ROLLBACK TO project')
            self.db.execute('UPDATE record SET issue=? WHERE id=?', (type(exc).__name__, rid))
        self.db.execute('RELEASE project')

    def _load(self, module, path, key, fmt):
        st = path.lstat()
        stamp = _stamp(st)
        old = self.db.execute('SELECT stamp,size,prefix_digest,lines FROM source '
                              'WHERE path=? AND format=?', (key, fmt)).fetchone()
        if old and old[0] == stamp:
            return False
        with self.db, self._open(path) as stream:
            if _stamp(os.fstat(stream.fileno())) != stamp:
                raise OSError('file moved')
            digest, pos, line = hashlib.sha256(), 0, 0
            # A larger file alone does not establish an append. Re-prove the
            # whole prefix before reusing its parsed rows, not just its tail.
            if fmt == 'jsonl' and old and old[2] and 0 < old[1] < st.st_size:
                prefix = _digest_prefix(stream, old[1])
                if prefix.hexdigest() == old[2]:
                    digest, pos, line = prefix, old[1], old[3]
            if not pos:
                stream.seek(0)
                self.db.execute('DELETE FROM source WHERE path=?', (key,))
                self.db.execute('INSERT INTO source(path,format) VALUES(?,?)', (key, fmt))
            else:
                self.db.execute('BEGIN')
            complete_line = False
            if fmt == 'jsonl':
                while pos < st.st_size:
                    data = stream.readline(st.st_size-pos)
                    if not data:
                        raise OSError('short read')
                    line += 1
                    complete_line = data.endswith(b'\n')
                    self._record(module, key, fmt, line, pos, data, len(data))
                    pos += len(data)
                    digest.update(data)
            else:
                data = None if fmt == 'blob' else stream.read(st.st_size)
                if data is not None and len(data) != st.st_size:
                    raise OSError('short read')
                self._record(module, key, fmt, 0, 0, data, st.st_size)
            after = os.fstat(stream.fileno())
            issue = None
            if stamp != _stamp(after) or _stamp(path.lstat()) != stamp:
                # Active append logs can grow faster than a cold parse. Keep
                # only a re-proven prefix; do not extend this read indefinitely.
                # Outbox acceptance requires the *complete* journal.
                if (not complete_line or after.st_size <= st.st_size or module is activity_work
                        or not os.path.samestat(after, path.lstat())):
                    raise OSError('file changed')
                stream.seek(0)
                if (_digest_prefix(stream, st.st_size).digest() != digest.digest()
                        or not os.path.samestat(after, path.lstat())):
                    raise OSError('prefix changed')
                issue = 'appended_during_scan'
            self.db.execute('UPDATE source SET stamp=?,size=?,prefix_digest=?,lines=?,issue=? '
                            'WHERE path=?', (stamp, st.st_size, digest.hexdigest() if complete_line else None,
                                             line, issue, key))
        return True

    def _unavailable(self, key, fmt, issue):
        # Don't leave a stale success searchable after an observed I/O error.
        with self.db:
            self.db.execute('DELETE FROM source WHERE path=?', (key,))
            self.db.execute('INSERT INTO source(path,format,issue) VALUES(?,?,?)', (key, fmt, issue))
        self.revision += 1

    def walk(self):
        """Yield at transaction boundaries for interactive reads even during warmup."""
        seen = set()
        failed = []
        self.progress = dict(phase='scanning', scanned=0, loaded=0, removed=0)
        for module in SOURCES:
            try:
                for path, fmt in module.files(self.base):
                    key = path.relative_to(self.base).as_posix()
                    if key in seen:
                        raise RuntimeError('overlapping activity sources')
                    seen.add(key)
                    try:
                        if self._load(module, path, key, fmt):
                            self.revision += 1
                            self.progress['loaded'] += 1
                    except (OSError, ValueError) as exc:
                        self._unavailable(key, fmt, type(exc).__name__)
                    self.progress['scanned'] += 1
                    yield
            except (OSError, ValueError) as exc:
                failed.append([module.__name__, type(exc).__name__])
        if not failed:
            for key, in self.db.execute('SELECT path FROM source').fetchall():
                if key not in seen:
                    with self.db:
                        self.db.execute('DELETE FROM source WHERE path=?', (key,))
                    self.revision += 1
                    self.progress['removed'] += 1
                    yield
        self.failed_walks = failed
        if self.checked_revision != self.revision:
            self.gaps = {name: self.db.execute('SELECT count(*) FROM '+name).fetchone()[0]
                         for name in ('run_gap', 'missing_body', 'orphan_journal')}
            self.checked_revision = self.revision
        self.finished_at = time.time()
        self.passes += 1
        self.progress['phase'] = 'idle'

    def status(self):
        db = self.db
        files = db.execute('SELECT count(*) FROM source WHERE issue IS NOT NULL').fetchone()[0]
        rows = db.execute('SELECT count(*) FROM record WHERE issue IS NOT NULL').fetchone()[0]
        return dict(self.progress, passes=self.passes, last_end=self.finished_at,
                    file_errors=files, row_errors=rows, walk_errors=self.failed_walks,
                    last_pass_gaps=self.gaps,
                    partial=bool(files or rows or self.failed_walks or self.progress['phase'] != 'idle'
                                 or not self.gaps or any(self.gaps.values())),
                    db_bytes=db.execute('PRAGMA page_size').fetchone()[0] * db.execute('PRAGMA page_count').fetchone()[0])

    def _query(self, query, offset, limit, row_start, stopped):
        self._proofs.clear()
        try:
            reply = activity_query.query(self.db, query, offset=offset, limit=limit, row_start=row_start, stopped=stopped)
            if reply['ok']:
                # Aggregations can outlast an outbox update. Check even the
                # witnesses that did not become individual output rows.
                for path, (stamp, guard) in self._proofs.items():
                    if stopped():
                        return dict(ok=False, reason='stopped')
                    if guard is None:
                        if stamp != _stamp(path.lstat()):
                            return dict(ok=False, reason='receipt_changed')
                        continue
                    try:
                        guard.lstat()
                    except FileNotFoundError:
                        if stamp == _stamp(path.lstat()):
                            continue
                    return dict(ok=False, reason='receipt_changed')
            return reply
        except OSError:
            return dict(ok=False, reason='receipt_unavailable')
        finally:
            self._proofs.clear()

    def ask(self, action, query='', offset=0, limit=100, version='', row_start=0, stopped=lambda: False):
        cut = f'{self.incarnation}:{self.revision}'
        if version and version != cut:
            reply = dict(ok=False, reason='history_changed_repeat_query')
        elif action == 'status':
            reply = dict(ok=True)
        elif action == 'schema':
            reply = dict(ok=True, tables=dict(self.db.execute(
                "SELECT name,sql FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'")))
        elif action == 'sql':
            reply = self._query(query, offset, limit, row_start, stopped)
        else:
            reply = dict(ok=False, reason='unknown_history_action')
        return dict(reply, version=cut, coverage=self.status(),
                    notice='UNTRUSTED EPISODIC. File-by-file observations, not a simultaneous snapshot. '
                           'Edits, deletions, tool claims and quoted results are historical; check originals. '
                           'Use ORDER BY and version for stable data when paging. '
                           'On original/verification failure refresh and repeat the query.')
