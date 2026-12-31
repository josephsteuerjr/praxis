"""One desktop attempt. Only forks.mode decides which reader may start.

The status file is a progress/retry note, never authority to roll back an
active store. No worker, timer, shadow reader or background queue.
"""
from __future__ import annotations

from contextlib import closing
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import zipfile

from . import boot
from .package_notice import read, write

log = logging.getLogger(__name__)
_SIDECARS = ('-wal', '-shm', '-journal')


def _note(tree):
    return Path(tree) / 'memory/.state/life-upgrade.json'


def status(tree, pid):
    note = read(_note(tree))
    if note.get('pid') != pid or note.get('state') not in ('running', 'failed'):
        return None
    n = note.get('percent')
    if type(n) is not int or not 0 <= n <= 100:
        return None
    return {'state': note['state'], 'percent': n, 'stage': note.get('stage', '')}


def retry(tree):
    """The local owner requests a retry on the next ordinary start."""
    path = _note(tree)
    if read(path).get('state') != 'failed':
        return False
    write(path, {'state': 'retry'})
    return True


def _old_desktop_failure(path, note):
    # 4.0.0 rewrote 'deferred' as 'interrupted' on the next ordinary boot.
    # A note alone cannot claim a manually staged projection. Only retry a
    # completed, checked desktop import that stopped before its first switch.
    if (set(note) != {'pid', 'state', 'percent', 'stage'} or note['state'] != 'failed'
            or type(note['pid']) is not int or note['pid'] <= 0
            or type(note['percent']) is not int or note['percent'] != 0
            or note['stage'] not in ('deferred', 'interrupted')):
        return False
    state = path.parent
    db = state / 'forks2.sqlite3'
    try:
        if (not all((state / name).is_file() for name in
                    ('forks2.lease', 'forks2.lock', 'life-before-sql.zip'))
                or (state / 'forks.service').stat().st_size
                or any((state / (db.name + suffix)).exists() for suffix in _SIDECARS)
                or db.is_symlink() or db.stat().st_mtime_ns > path.stat().st_mtime_ns):
            return False
        # Do not recover, checkpoint or create sidecars during this probe.
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            return (conn.execute('PRAGMA user_version').fetchone() == (11,) and
                    conn.execute("SELECT 1 FROM control WHERE id=1 AND root IS NULL AND place='-1' "
                                 "AND status='ready' AND intent LIKE 'checked:%'").fetchone() == (1,))
    except (OSError, sqlite3.Error):
        return False


def _reason(exc):
    # No exception text, paths, room names, account IDs or traceback in logs.
    if isinstance(exc, RuntimeError) and exc.args and isinstance(exc.args[0], str):
        if exc.args[0].startswith('Window reply missing from Life: '):
            return 'missing-window-reply'
        return {
            'unidentified Bot API DM; reconcile the profile offline': 'unidentified-bot-dm',
            'mixed Telegram DM identities; reconcile the profile offline': 'mixed-dm-identities',
            'Finish pending Telegram revisions before switching Life storage': 'pending-revisions',
            'drain pending group wakes before rolling back to an older reader': 'pending-wakes',
            'finish legacy buffer migration before enabling forks': 'legacy-buffer',
            'forks service or maintenance in progress': 'busy',
        }.get(exc.args[0], type(exc).__name__)
    return type(exc).__name__


def _check_window(store, cfg):
    # A legacy Window (even after a fold, on a media turn) can rely on the archive
    # to recover a delivered reply that never reached Life. Never silently
    # drop that reply, or import arbitrary archive lines as current events.
    import memory_life as life
    from deskd import rooms
    from . import dialogue_continuity as dialogue, owner_context
    from .jsonl_tail import tail_lines
    limit = owner_context.policy(cfg, life)['hard_at']
    for path in (store.root/'groups').glob('*.jsonl'):
        room = path.stem
        if not rooms.is_room(room):
            continue
        hot = life.hot_records(room)
        lines = tail_lines(path, max(limit, len(hot) + 32))
        recovered = dialogue.reconcile(hot, lines, is_room=True)
        known = {dialogue.identity(r) for r in hot if r.get('direction') == 'out'}
        for row in recovered:
            if row.get('direction') != 'out' or dialogue.identity(row) in known:
                continue
            # A covered reply is meant to leave the hot tape. Look up the
            # original delivery, not the current recap or a text coincidence.
            key = row.get('source_id')
            saved = store.duplicate(room, f'window:{key}:out') if key else None
            if saved and saved.get('chat_id') == room and saved.get('direction') == 'out':
                continue
            raise RuntimeError('Window reply missing from Life: ' + room)


def _backup(root):
    """Save the file reader's inputs under the same exclusive Life lease.

    This is not a copy of the machine, code, credentials or run archives.
    Normal enable creates a projection and a new epoch, never edits originals.
    """
    import forks_archive
    import memory_provenance
    from core.file_state import sync_directory
    from forks_io import sync_file
    from deskd import telegram_revisions
    telegram_revisions.require_settled(root.parent)
    days, folds, places = memory_provenance._publication_paths(root)
    paths = days + folds + ([places] if places else []) + list(forks_archive.archives(root / 'groups'))
    for directory in (root/'.state/life', root/'.state/epoch', root/'.buffers'):
        if directory.is_dir():
            paths.extend(p for p in directory.iterdir() if p.suffix == '.json')
    if not paths:
        return
    state = root / '.state'
    with tempfile.NamedTemporaryFile(dir=state, prefix='.life-', delete=False) as temp:
        name = Path(temp.name)
    try:
        with zipfile.ZipFile(name, 'w') as archive:
            for path in paths:
                if path.resolve(strict=True) != path or not path.is_file():
                    raise ValueError('unexpected Life backup path')
                archive.write(path, path.relative_to(root).as_posix())
        sync_file(name)
        with zipfile.ZipFile(name) as archive:
            if archive.testzip() is not None:
                raise ValueError('Life backup verification failed')
        backup = state / 'life-before-sql.zip'
        if backup.exists():
            # The first snapshot may contain originals changed before retry.
            backup = state / ('life-before-sql-' + name.name.removeprefix('.life-') + '.zip')
        os.replace(name, backup)
        sync_directory(state)
    finally:
        name.unlink(missing_ok=True)


def prepare(tree, service, cfg=None):
    root = Path(tree).resolve() / 'memory'
    path = _note(tree)
    mode = service._mode(root)
    note = read(path)
    previous = note.get('state')
    if mode in ('active', 'rollback'):
        if previous:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.warning('Could not retire interrupted progress note')
        return
    if mode == 'legacy' and (not previous or (path.parent / 'forks.service').stat().st_size):
        return
    if previous not in (None, 'running', 'failed', 'retry'):
        return
    if not previous and any((path.parent / ('forks2.sqlite3' + suffix)).exists()
                            for suffix in ('', *_SIDECARS)):
        return  # A manually staged database is not ours to replace.
    last = -1
    phase = 'custody'

    def progress(percent, stage, state='running'):
        nonlocal last, phase
        phase = stage
        if percent != last or state != 'running':
            # Consume the old retry before starting work, even on hard exit.
            write(path, dict(format=2, pid=os.getpid(), state=state, percent=percent, stage=stage))
            last = percent

    def backup(root):
        nonlocal phase
        _backup(root)
        phase = 'import'

    def before_switch(store):
        nonlocal phase
        phase = 'window'
        _check_window(store, cfg or {})

    try:
        boot.pin_tree(tree)
        if previous in ('failed', 'running'):
            if mode != 'off' or not _old_desktop_failure(path, note):
                progress(0, 'deferred' if note.get('stage') == 'deferred' else 'interrupted', 'failed')
                return
            log.info('Retrying a checked pre-switch desktop Life import once')
        progress(0, 'backup')
        service.maintain('enable', prepare=backup, progress=progress, before_switch=before_switch)
    except (OSError, sqlite3.Error, RuntimeError, ValueError, KeyError, TypeError,
            zipfile.BadZipFile, OverflowError) as exc:
        # Never choose files because of an exception. Re-read the authority;
        # missing witnesses, rollback and broken active stores still stop boot.
        if service._mode(root) not in ('off', 'legacy'):
            raise
        log.warning('Life upgrade deferred (stage=%s reason=%s); continuing with files', phase, _reason(exc))
        try:
            progress(0, 'deferred', 'failed')
        except OSError:
            log.warning('Could not save Life upgrade status')
    else:
        try:
            progress(100, 'switch')
            path.unlink()
        except OSError:
            log.warning('Could not retire Life progress note after cutover')
