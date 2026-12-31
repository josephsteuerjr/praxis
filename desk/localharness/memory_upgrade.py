"""One desktop attempt. Only forks.mode decides which reader may start.

The status file is a progress/retry note, never authority to roll back an
active store. No worker, timer, shadow reader or background queue.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import zipfile

from . import boot
from .package_notice import read, write

log = logging.getLogger(__name__)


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
    previous = read(path).get('state')
    if mode in ('active', 'rollback'):
        if previous:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.warning('Could not retire interrupted progress note', exc_info=True)
        return
    if mode == 'legacy' and (not previous or (path.parent / 'forks.service').stat().st_size):
        return
    if not previous and any((path.parent / ('forks2.sqlite3' + suffix)).exists()
                            for suffix in ('', '-wal', '-shm', '-journal')):
        return  # A manually staged database is not ours to replace.
    last = -1

    def progress(percent, stage, state='running'):
        nonlocal last
        if percent != last or state != 'running':
            write(path, dict(pid=os.getpid(), state=state, percent=percent, stage=stage))
            last = percent

    try:
        boot.pin_tree(tree)
        if previous in ('failed', 'running'):
            # A process died before cutover, or this attempt already failed.
            progress(0, 'interrupted', 'failed')
            return
        progress(0, 'backup')
        service.maintain('enable', prepare=_backup, progress=progress,
                         before_switch=lambda store: _check_window(store, cfg or {}))
    except (OSError, sqlite3.Error, RuntimeError, ValueError, KeyError, TypeError,
            zipfile.BadZipFile, OverflowError) as exc:
        # Never choose files because of an exception. Re-read the authority;
        # missing witnesses, rollback and broken active stores still stop boot.
        if service._mode(root) not in ('off', 'legacy'):
            raise
        log.warning('Life upgrade deferred (%s); continuing with files', type(exc).__name__)
        try:
            progress(0, 'deferred', 'failed')
        except OSError:
            log.exception('Could not save Life upgrade status')
    else:
        try:
            progress(100, 'switch')
            path.unlink()
        except OSError:
            log.warning('Could not retire Life progress note after cutover', exc_info=True)
