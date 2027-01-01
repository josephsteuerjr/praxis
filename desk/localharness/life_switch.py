"""Local desktop Life switch. Run the operation in a fresh helper, not the UI.

The controller stops this agent's writers. We then acquire the desktop lease,
config transaction, tree custody and Life lease. Never restore an old snapshot
on error: only the core knows which side of a cut is authoritative.
"""
from __future__ import annotations

import argparse
import ast
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import zipfile

if not __package__:
    here = Path(__file__).resolve().parent
    sys.path[:0] = [str(here), str(here.parent)]
    __package__ = 'localharness'

from . import life_storage


_TARGETS = {'files': 'legacy', 'sqlite': 'active'}


def supported(code):
    """Check a preserved reader without importing an agent in the controller."""
    try:
        parsed = ast.parse((Path(code) / 'forks_service.py').read_bytes())
    except (OSError, ValueError, SyntaxError):
        return False
    return any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
               and node.value.value == 1 and any(isinstance(t, ast.Name) and t.id == 'DESKTOP_SWITCH'
                                                for t in node.targets) for node in parsed.body)


def status(tree):
    """Reader selected by durable witnesses, *not* an integrity or startup proof."""
    tree = Path(tree)
    state = tree / 'memory/.state'
    try:
        if not (tree / 'memory').is_dir():
            return 'unknown'
        try:
            mode = (state / 'forks.mode').read_bytes()
        except FileNotFoundError:
            # A staged SQL file could be an operator's import. Failed initial
            # desktop attempts already have a distinct, explicit retry path.
            if life_storage.enrolled(tree):
                return 'unknown'
            for suffix in ('', '-journal', '-wal', '-shm'):
                try:
                    (state / ('forks2.sqlite3' + suffix)).lstat()
                except FileNotFoundError:
                    continue
                return 'unknown'
            return 'files'
        if mode not in (b'active\n', b'legacy\n') or not (state / 'forks.service').stat().st_size:
            return 'unknown'
        epoch = (state / 'forks.epoch').read_text('ascii').strip()
        if not re.fullmatch('[0-9a-f]{32}', epoch) or not (state / 'forks.archive-only.json').is_file():
            return 'unknown'
        if mode == b'legacy\n':
            return 'files'
        if (state / 'epoch' / ('sql-' + epoch)).is_dir() and (state / 'forks2.sqlite3').stat().st_size:
            return 'sqlite'
    except (OSError, ValueError):
        pass
    return 'unknown'


def _inventory(tree, config):
    """Include hidden files, SQL sidecars, and empty epoch directories.

    Never descend into generated mount links, another profile or the desktop's
    live session. A link anywhere else or an unreadable entry refuses the cut.
    """
    from . import carry_scope, data_relocation, windows_paths
    tree = windows_paths.Path(tree)
    excluded = carry_scope.home_exclusions(tree)
    ephemeral = data_relocation.EPHEMERAL | {
        'memory/.state/harness.lock', 'memory/.state/forks.service.lock',
        'memory/.control/desktop-session.log',
    }
    result = {}

    def add(path, name):
        info = path.lstat()
        if carry_scope.linked(info):
            if path.parent == tree / 'workspace/mnt':
                return  # the fence reconstructs these from configuration
            raise ValueError('Linked profile entry')
        if stat.S_ISDIR(info.st_mode):
            result[name + '/'] = (path, info.st_dev, info.st_ino)
            for entry in path.iterdir():
                relative = entry.relative_to(tree).as_posix()
                if relative in ephemeral or carry_scope.excluded_at(relative, excluded):
                    continue
                add(entry, name + '/' + entry.name)
        elif stat.S_ISREG(info.st_mode):
            if name != 'helene.json' and carry_scope.desktop_backup(path):
                return  # installation-wide snapshots can contain other profiles
            result[name] = (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        else:
            raise ValueError('Unsupported profile entry')

    add(config, 'helene.json')
    add(tree, 'data')
    return result


def _verify_zip(staged, entries):
    with zipfile.ZipFile(staged) as saved:
        if saved.namelist() != list(entries):
            raise ValueError('Incomplete Life backup')
        for name, (path, *_) in entries.items():
            if not name.endswith('/'):
                with saved.open(name) as archived, path.open('rb') as current:
                    if hashlib.file_digest(archived, 'sha256').digest() != hashlib.file_digest(current, 'sha256').digest():
                        raise ValueError('Life backup mismatch')


def _snapshot(tree, config, folder):
    from core.file_state import sync_directory
    from . import carry_scope, private_files
    from .first_start import plain
    folder = plain(folder)
    if folder.is_relative_to(tree) and not (folder == tree / 'desktop/life-backups'
                                            and 'desktop/' in carry_scope.home_exclusions(tree)):
        raise ValueError('Destination inside profile')
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    entries = _inventory(tree, config)
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
    with tempfile.NamedTemporaryFile(dir=folder, prefix=stamp + '-life-', suffix='.zip.tmp', delete=False) as temp:
        staged = Path(temp.name)
    try:
        private_files.protect_private_temp(str(staged))
        with staged.open('r+b') as out:
            with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED,
                                 compresslevel=1, strict_timestamps=False) as archive:
                for name, (path, *_) in entries.items():
                    archive.write(path, name)
            out.flush()
            os.fsync(out.fileno())
        _verify_zip(staged, entries)
        if _inventory(tree, config) != entries:
            raise ValueError('Profile changed during backup')
        target = staged.with_suffix('')
        if target.exists():
            raise FileExistsError('Life backup already exists')
        staged.replace(target)
        sync_directory(folder)
        return target
    finally:
        staged.unlink(missing_ok=True)


def _active_ready(tree, code):
    # Rollback must not create an empty DB or recover a pending append on its
    # own. Wait for the ordinary reader to regain a verified, settled epoch.
    if life_storage.check_portable(tree, code) != 'active':
        raise RuntimeError('Life mode changed')
    path = tree / 'memory/.state/forks2.sqlite3'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('SELECT status FROM control WHERE id=1').fetchone() != ('ready',):
            raise RuntimeError('Life append not settled')


def _switch(args, result):
    from . import boot, desktop_layout, desktop_supervisor
    from .config_transaction import transaction, read_snapshot
    from .first_start import plain

    config = plain(args.config)
    tree = Path(plain(args.expect_tree))
    program = Path(__file__).resolve().parents[2]
    if not (tree / 'memory').is_dir():
        raise ValueError('Profile unavailable')
    plain(tree / 'memory/.state/forks.service')
    plain(tree / 'memory/.state/forks.service.lock')
    if any(os.getenv(k) and Path(os.environ[k]).resolve() != tree
           for k in ('PRAXIS_BASE', 'PRAXIS_DESK_TREE', 'HELENE_TREE')):
        raise ValueError('Conflicting profile')
    result['error'] = 'busy'
    with transaction(config):
        result['error'] = 'profile'
        cfg, _ = read_snapshot(config)
        if (cfg.get('mode', 'local') != 'local' or cfg.get('return_pending') or cfg.get('setup_complete') is False
                or plain(config.parent / cfg['tree']) != tree):
            raise ValueError('Profile changed')
        # Same selection as runner._agent_code: a portable app always uses
        # its own extraction, not the executable fields of another launch.
        code = (program / 'tree' if desktop_layout.portable(program)
                else (config.parent / (cfg.get('code') or '../../live')).resolve())
        result['error'] = 'unsupported'
        if not supported(code):
            raise RuntimeError('Incompatible core')
        os.environ.update(PRAXIS_BASE=str(tree), HELENE_CONFIG=str(config))
        sys.path.insert(0, str(code))
        result['error'] = 'busy'
        with desktop_supervisor._tree_hold(tree) as mark_clean:
            try:
                with boot.birth_custody(tree, maintenance=True):
                    _cut(args, tree, config, code, cfg, result)
            finally:
                mark_clean()  # no subprocess was created by this helper


def _cut(args, tree, config, code, cfg, result):
    import sitecustomize  # noqa: F401 — runner LF shim
    from . import memory_upgrade
    from deskd import telegram_revisions

    result['error'] = 'mode'
    source = 'files' if args.target == 'sqlite' else 'sqlite'
    if status(tree) != source:
        raise RuntimeError('Unexpected reader')
    service = life_storage._service(code, tree, cfg)

    def backup(root):
        result['error'] = 'mode'
        if root != tree / 'memory' or status(tree) != source:
            raise RuntimeError('Unexpected reader')
        result['error'] = 'pending'
        telegram_revisions.require_settled(tree)
        result['error'] = 'backup'
        result['backup'] = str(_snapshot(tree, config, args.backup_dir))
        result['error'] = 'switch'
        if args.target == 'files':
            _active_ready(tree, code)

    result['error'] = 'switch'
    service.desktop_switch(_TARGETS[args.target], backup=backup,
                           before_switch=lambda store: memory_upgrade._check_window(store, cfg))
    result['error'] = 'verify'
    if not result['backup'] or status(tree) != args.target:
        raise RuntimeError('Switch not confirmed')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--expect-tree', required=True, type=Path)
    parser.add_argument('--backup-dir', required=True, type=Path)
    parser.add_argument('--target', required=True, choices=_TARGETS)
    args = parser.parse_args(argv)
    result = dict(ok=False, mode='unknown', backup='', error='profile')
    try:
        _switch(args, result)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, ImportError, sqlite3.Error,
            zipfile.BadZipFile, OverflowError):
        # Never publish tracebacks, paths of failed entries, or profile contents.
        result['mode'] = status(args.expect_tree)
        if result['mode'] == args.target and result['backup']:
            result['error'] = 'verify'
    else:
        result.update(ok=True, mode=args.target, error='')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
