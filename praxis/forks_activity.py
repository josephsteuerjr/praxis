"""Disposable private activity catalogue. An operator can enable background updates.

The database nominates runs, never facts to display, bodies, or permissions.
Refresh one publication after a close or late append, or reconcile the archive.
No writes from the model reader or on the RunManager path.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, closing
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid

import forks_activity_facts as facts
import forks_run_review as review
import forks_runs as runs
from run_retention import EvidenceNotFound, _discovery_directory, read_evidence_bytes

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS catalogue(owner TEXT PRIMARY KEY, format INTEGER);
CREATE TABLE IF NOT EXISTS run(id TEXT PRIMARY KEY, version TEXT, kind TEXT, status TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS message(run_id TEXT REFERENCES run ON DELETE CASCADE,
    direction TEXT, mid INTEGER, PRIMARY KEY(run_id, direction, mid)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS step(run_id TEXT REFERENCES run ON DELETE CASCADE,
    seq INTEGER, kind TEXT, tool TEXT, outcome TEXT, result_id TEXT, model TEXT,
    PRIMARY KEY(run_id,seq)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS result_lookup ON step(run_id,result_id) WHERE kind='tool_result';
CREATE INDEX IF NOT EXISTS by_model ON step(run_id,model) WHERE model IS NOT NULL;
CREATE INDEX IF NOT EXISTS by_tool ON step(tool,outcome,run_id);
CREATE INDEX IF NOT EXISTS by_outcome ON step(outcome,run_id);
CREATE INDEX IF NOT EXISTS by_model_name ON step(model,run_id);
CREATE INDEX IF NOT EXISTS by_message ON message(direction,mid,run_id);
CREATE INDEX IF NOT EXISTS by_created ON run(created,id);
CREATE TABLE IF NOT EXISTS progress(slot INTEGER PRIMARY KEY, generation TEXT, phase TEXT, at INTEGER);
'''


def _marker(owner):
    runs._require(isinstance(owner, str) and re.fullmatch('[1-9][0-9]{0,31}', owner))
    return 'forks-activity-access-' + owner


class CatalogueStopped(RuntimeError):
    pass


def _state(root, owner):
    # Absence predates background access and permits reviewed joins only.
    # Invalid or unreadable markers never double as absence.
    try:
        value = read_evidence_bytes(root / '.state' / _marker(owner), max_bytes=32).decode('ascii')
    except EvidenceNotFound:
        return 'manual', 'legacy'
    if value == 'sealed':
        return 'sealed', ''
    if re.fullmatch('m[0-9a-f]{31}', value):
        return 'manual', value
    runs._require(re.fullmatch('[0-9a-f]{32}', value))
    return 'on', value


def ticket(root, owner, *, wide=False):
    mode, epoch = _state(root, owner)
    if mode == 'sealed':
        raise CatalogueStopped('activity_catalogue_stopped')
    return epoch if not wide or mode == 'on' else ''


def permission(root, owner):
    mode, epoch = _state(root, owner)
    return epoch if mode == 'on' else ''


def _describe(mode):
    return dict(mode=mode, enabled=mode == 'on', background_on_restart=mode == 'on',
                manual_refresh=mode != 'sealed', reviewed_joins=mode != 'sealed',
                wide_lookup=mode == 'on', original_access='separate_review')


def access(root, owner, setting):
    import fcntl
    name = _marker(owner)
    runs._require(setting in ('on', 'off', 'manual', 'sealed'))
    with _discovery_directory(root) as directory:
        review._mkdir(directory, '.state')
    with _discovery_directory(root / '.state') as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if setting == 'sealed':
            review._publish(directory, name, b'sealed')
            mode = 'sealed'
        else:
            mode, _ = _state(root, owner)
            if setting == 'on':
                # Explicit reopen. Prepare the schema before publishing a grant.
                with _index(root, owner, write=True, preparing=True):
                    pass
                if mode != 'on':
                    review._publish(directory, name, uuid.uuid4().hex.encode('ascii'))
                mode = 'on'
            elif mode == 'on' or (mode == 'sealed' and setting == 'manual'):
                review._publish(directory, name, ('m' + uuid.uuid4().hex[1:]).encode('ascii'))
                mode = 'manual'
        runs._require(_state(root, owner)[0] == mode)
    return dict(access=setting, **_describe(mode))


def mark(root, owner, generation, phase):
    runs._require(generation and phase in ('scanning', 'caught_up', 'retrying', 'stopped'))
    with _index(root, owner, write=True, generation=generation) as db:
        db.execute('INSERT OR REPLACE INTO progress VALUES(1,?,?,?)', (generation, phase, int(time.time())))


def indexed_ids(root, owner, *, generation=None):
    with _index(root, owner, generation=generation) as db:
        return {rid for rid, in db.execute('SELECT id FROM run')}


@contextmanager
def _index(root, owner, *, write=False, generation=None, preparing=False):
    # Trusted local profile, same private boundary as operator selection. Pin
    # the directory while SQLite uses the filename for its rollback journal.
    runs._require(isinstance(owner, str) and re.fullmatch('[1-9][0-9]{0,31}', owner))
    state = root / '.state'
    if write:
        with _discovery_directory(root) as directory:
            review._mkdir(directory, '.state')
    if not preparing:
        epoch = ticket(root, owner, wide=generation is not None)
        if generation is not None:
            runs._require(epoch and epoch == generation)
    name = f'forks-activity-{owner}.sqlite3'
    with _discovery_directory(state) as directory:
        if write:
            try:
                os.mkdir(name + '.d', 0o700, dir_fd=directory)
            except FileExistsError:
                pass
        with _discovery_directory(state / (name + '.d')) as private:
            info = os.fstat(private)
            runs._require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
            # Closing a second fd to a SQLite file can release this process's
            # POSIX record locks. Only open a new file, never an existing one.
            if write:
                try:
                    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=private)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            info = os.stat(name, dir_fd=private, follow_symlinks=False)
            runs._require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                          and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
            mode = 'rw' if write else 'ro'
            uri = f'file:/proc/self/fd/{private}/{name}?mode={mode}'
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute('PRAGMA trusted_schema=OFF')
                db.execute('PRAGMA foreign_keys=ON')
                db.execute('PRAGMA temp_store=MEMORY')
                if write:
                    db.executescript('BEGIN IMMEDIATE;\n' + _SCHEMA)
                    db.execute('INSERT OR IGNORE INTO catalogue VALUES(?,1)', (owner,))
                else:
                    db.execute('BEGIN')
                runs._require(db.execute('SELECT owner,format FROM catalogue').fetchall() == [(owner, 1)])
                # BEGIN IMMEDIATE may have waited while access was revoked.
                if not preparing:
                    runs._require(ticket(root, owner) == epoch)
                with db:
                    yield db
                    if write and not preparing:
                        # The CLI serializes revoke with this short commit, not WAL reads.
                        import fcntl
                        fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        runs._require(ticket(root, owner) == epoch)
                        db.commit()


def _replace(db, row):
    rid = row['run_id']
    db.execute('DELETE FROM run WHERE id=?', (rid,))
    db.execute('INSERT INTO run VALUES(?,?,?,?,?)', (rid, row['version'], row['kind'], row['status'], row['created_at']))
    for direction, key in [('in', 'origins'), ('out', 'sent')]:
        db.executemany('INSERT INTO message VALUES(?,?,?)', ((rid, direction, mid) for mid in row[key]))
    db.executemany('INSERT INTO step VALUES(?,?,?,?,?,?,?)', (
        (rid, s['seq'], s['kind'], s.get('tool'), s.get('outcome'), s.get('result_id'), s.get('model'))
        for s in row['steps']))


def refresh(base, owner, ids=None, *, generation=None, _expected=None):
    """One transaction. Full reconciliation is explicit; a delta never scans neighbours."""
    base = Path(base).absolute()
    root = base / 'memory'
    updated = excluded = 0
    retry, duplicates, published = [], [], []
    missing = {}
    if generation is None:
        with _discovery_directory(root) as directory:
            review._mkdir(directory, '.state')
    epoch = generation if generation is not None else _expected or ticket(root, owner)
    with _index(root, owner, write=True, generation=generation) as db:
        runs._require(ticket(root, owner) == epoch)
        if ids is None:
            ids = review._existing(root / 'runs')
            db.execute('DELETE FROM run')
        for rid in dict.fromkeys(ids):
            runs._require(ticket(root, owner) == epoch)
            if not isinstance(rid, str) or not re.fullmatch('[a-zA-Z0-9_.-]+', rid):
                excluded += 1
                continue
            try:
                snapshot, row = facts.load(base, owner, rid)
                from forks_activity_scope import eligible
                runs._require(eligible(snapshot, row, report_missing=generation is not None))
            except (*runs._UNAVAILABLE, OverflowError, IndexError) as exc:
                if isinstance(exc, runs.AmbiguousManifest):
                    duplicates.append(rid)
                elif generation is not None and (member := runs._missing_member(exc)):
                    missing[rid] = member
                if runs._io_failure(exc):
                    if generation is None:
                        raise  # manual failure has no retry queue; roll back the entire cut
                    retry.append(rid)
                db.execute('DELETE FROM run WHERE id=?', (rid,))
                excluded += 1
                continue
            _replace(db, row)
            if generation is not None:
                published.append(rid)
            updated += 1
    result = dict(updated=updated, excluded_or_unavailable=excluded)
    if generation is not None:
        result.update(retry_ids=retry, duplicate_ids=duplicates, published_ids=published, missing=missing)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True, type=Path)
    parser.add_argument('--owner-id', required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--all', action='store_true')
    source.add_argument('--status', action='store_true', help='Last sweep mark, not a heartbeat or a coverage guarantee')
    source.add_argument('--access', choices=['on', 'off', 'manual', 'sealed'],
                        help='on: wide lookup and background on restart; off: stop both; sealed: also stop reviewed joins and builds; manual: resume reviewed joins and manual builds only. No body grants.')
    source.add_argument('--run', action='append')
    source.add_argument('--pending', action='store_true', help='Read existing review watch hints without consuming them')
    args = parser.parse_args(argv)
    try:
        if args.access:
            runs._require(os.name == 'posix')
            print(json.dumps(access(args.base.absolute() / 'memory', args.owner_id, args.access)))
            return 0
        if args.status:
            root = args.base.absolute() / 'memory'
            mode, generation = _state(root, args.owner_id)
            last = None
            if mode == 'on':
                with _index(root, args.owner_id, generation=generation) as db:
                    last = db.execute('SELECT phase,at FROM progress WHERE slot=1 AND generation=?', (generation,)).fetchone()
            runs._require(_state(root, args.owner_id) == (mode, generation))
            print(json.dumps(dict(**_describe(mode), last_sweep_or_stop=last)))
            return 0
        expected = None
        ids = args.run
        if args.pending:
            runs._require(re.fullmatch('[1-9][0-9]{0,31}', args.owner_id))
            expected = ticket(args.base.absolute() / 'memory', args.owner_id)
            inbox = args.base / 'memory' / '.state' / review._inbox(args.owner_id)
            with _discovery_directory(inbox) as directory:
                ids = [read_evidence_bytes(inbox / n, max_bytes=255).decode('ascii')
                       for n in os.listdir(directory) if re.fullmatch('[a-f0-9]{32}', n)]
        print(json.dumps(refresh(args.base, args.owner_id, ids, _expected=expected)))
        return 0
    except CatalogueStopped:
        print(json.dumps(dict(error='activity_catalogue_stopped')))
        return 1
    except (*runs._UNAVAILABLE, sqlite3.Error, OverflowError):
        print(json.dumps(dict(error='activity_refresh_unconfirmed')))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
