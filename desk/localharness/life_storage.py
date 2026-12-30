"""Bind the selected edition core to one data tree, independently of its code path.

An ordinary start never migrates storage. Run this file separately, with the
application and all writers stopped, after making a private profile backup.
"""
from __future__ import annotations

import argparse
import atexit
from contextlib import ExitStack
import importlib
import json
import logging
import os
from pathlib import Path
import sys


def _selected(code, name):
    expected = Path(code).resolve() / (name + '.py')
    module = importlib.import_module(name)
    if Path(module.__file__).resolve() != expected:
        raise RuntimeError('Memory module outside the selected core: ' + name)
    return module


def check_core(code, tree):
    """Never interpret an enrolled tree with a pre-protocol preserved core."""
    if (Path(code) / 'forks_service.py').is_file():
        return True
    require_unenrolled(tree)
    return False


ENROLLMENT_MARKERS = ('forks.mode', 'forks.epoch', 'forks.dated.json', 'forks.archive-only.json', 'forks.service')


def enrolled(tree):
    """Even a partial/interrupted enrollment protects queues and originals."""
    state = Path(tree) / 'memory/.state'
    for leaf in ENROLLMENT_MARKERS:
        try:
            size = (state / leaf).stat().st_size
        except FileNotFoundError:
            continue
        if leaf != 'forks.service' or size:
            return True
    return False


def require_unenrolled(tree):
    if enrolled(tree):
        raise RuntimeError('Enrolled Life profile requires a compatible core, including after rollback')


def check_transition(tree, destination, program, code):
    """Check only protocol witnesses. Never walk the profile during update."""
    tree = Path(tree).resolve()
    state = tree / 'memory/.state'
    try:
        mode = (state / 'forks.mode').read_bytes()
    except FileNotFoundError:
        # A missing marker is ordinary only on an unenrolled profile.
        require_unenrolled(tree)
        return
    if mode not in (b'active\n', b'legacy\n'):
        raise RuntimeError('Complete offline Life recovery before updating')
    if mode == b'active\n' and Path(destination).resolve() != tree:
        raise RuntimeError('Return Life to files offline before relocating its data')
    if not (Path(program) / 'app/localharness/life_storage.py').is_file():
        raise RuntimeError('The selected application predates Life storage admission')
    check_core(code, tree)
    if mode == b'active\n':
        import ast
        import sqlite3
        from contextlib import closing
        parsed = ast.parse((Path(code) / 'forks_runtime.py').read_bytes())
        formats = [ast.literal_eval(node.value) for node in parsed.body if isinstance(node, ast.Assign)
                   and any(isinstance(x, ast.Name) and x.id == 'VERSION' for x in node.targets)]
        try:
            with closing(sqlite3.connect((state/'forks2.sqlite3').as_uri()+'?mode=ro', uri=True)) as db:
                version, = db.execute('PRAGMA user_version').fetchone()
                binding = db.execute('SELECT root FROM control WHERE id=1').fetchone()
        except sqlite3.Error as exc:
            raise RuntimeError('Complete offline Life recovery before updating') from exc
        if not version or formats != [version] or binding != (str(tree / 'memory'),):
            raise RuntimeError('Incompatible Life projection; return to files with the current version first')


def check_consolidation(sources, target, program):
    """The Windows legacy importer merges unrelated files, not SQL databases."""
    target = Path(target).resolve()
    roots = {Path(p).resolve() for p in sources} | {target}
    for source in roots:
        if len(roots) > 1:
            require_unenrolled(source)
        else:
            check_transition(source, target, program, Path(program) / 'tree')


def uses_mtproto(telegram):
    return bool(telegram.get('mode') == 'account' and telegram.get('api_id') and telegram.get('api_hash'))


def account_id(cfg):
    telegram = cfg.get('telegram') or {}
    if uses_mtproto(telegram):
        # A saved bot token may be dormant. Bind the actual account only
        # when the selected transport has verified get_me().
        return ''
    prefix, sep, _ = str(telegram.get('bot_token') or '').strip().partition(':')
    return prefix if sep and prefix.isascii() and prefix.isdigit() else ''


def _service(code, tree, cfg):
    life = _selected(code, 'memory_life')
    root = Path(tree).resolve() / 'memory'
    if life.MEM_DIR.resolve() != root or Path(os.environ['PRAXIS_BASE']).resolve() != root.parent:
        raise RuntimeError('Selected memory root does not match the profile')
    _selected(code, 'forks_runtime')
    service = _selected(code, 'forks_service')
    service.bind_account(account_id(cfg))
    return service


def start(code, tree, cfg):
    """Registered before other workers, after tree custody: released in reverse."""
    if not check_core(code, tree):
        return None
    with ExitStack() as stack:
        service = _service(code, tree, cfg)
        try:
            store = stack.enter_context(service.runner())
        except SystemExit as exc:
            if exc.code != 78:
                raise
            raise SystemExit(3) from exc  # permanent configuration refusal on the desktop
        mode = os.getenv('PRAXIS_ACTIVITY_RAM', '1')
        if mode in ('1', 'choice') and (Path(code) / 'activity_service.py').is_file():
            activity = _selected(code, 'activity_service')
            try:
                stack.enter_context(activity.running(tree, lazy=True) if mode == 'choice' else activity.running(tree))
            except (OSError, ValueError, RuntimeError) as exc:
                logging.getLogger(__name__).warning('Activity unavailable: %s', type(exc).__name__)
        owned = stack.pop_all()
        atexit.register(owned.close)
        return store


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('enable', 'verify', 'rollback', 'rebuild', 'migrate-preserving'))
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--offline', action='store_true', required=True)
    parser.add_argument('--backup-confirmed', action='store_true', required=True)
    args = parser.parse_args(argv)
    here = Path(__file__).resolve().parent
    sys.path[:0] = [str(here), str(here.parent)]
    from localharness import boot
    config = args.config.resolve(strict=True)
    cfg = json.loads(boot.read_config_text(config))
    tree = (config.parent / (cfg.get('tree') or 'data')).resolve(strict=True)
    code = (config.parent / (cfg.get('code') or '../../live')).resolve(strict=True)
    for key in ('HELENE_TREE', 'PRAXIS_DESK_TREE', 'PRAXIS_BASE'):
        if os.getenv(key) and Path(os.environ[key]).resolve() != tree:
            parser.error('conflicting tree in ' + key)
    if not (tree / 'memory').is_dir() or not check_core(code, tree):
        parser.error('a prepared profile and a compatible core are required')
    os.environ.update(PRAXIS_BASE=str(tree), HELENE_CONFIG=str(config))
    sys.path.insert(0, str(code))
    with boot.birth_custody(tree, maintenance=True):
        # A portable runtime may already have loaded its LF shim from the
        # shipped core. As in runner, do not import a second global shim.
        import sitecustomize  # noqa: F401
        from deskd import telegram_revisions
        service = _service(code, tree, cfg)
        if args.action != 'verify':
            telegram_revisions.require_settled(tree)
        result = service.maintain(args.action)
        if args.action != 'verify':
            result['check'] = service.maintain('verify')
        print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
