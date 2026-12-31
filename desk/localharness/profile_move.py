"""Detach old packaged homes on the first *committed*, idle desktop launch.

Clean switches already move them. A preserve overlay must retain the old paths
through startup proof and rollback. Its next ordinary bind owns the roster and
portable-program.json; the one pending rename travels in that same receipt.
"""
from contextlib import ExitStack
import errno
import os
import uuid

from .essential_backup import configs, load, tree_path
from .package_notice import read, write
from .first_start import _write, plain
from .windows_paths import Path


def _idle(tree):
    from . import desktop_update_request as jobs, migration_lifecycle
    transfer = tree/'memory/.state/server-transfer.json'
    if transfer.exists() and read(transfer).get('phase') != 'server-stopped':
        return False
    from .boot import dead_local_owner, tree_lock_path
    # Leave the dead heartbeat in place for the runner to recover after moving.
    lock = tree_lock_path(tree)
    service = 'forks.service.lock' if os.name == 'nt' else 'forks.service'
    return ((not os.path.lexists(lock) or dead_local_owner(lock))
            and jobs.status(tree).get('state') not in jobs.ACTIVE
            and all(migration_lifecycle.owner_lease_available(tree/name) for name in
                    ('.desktop-owner.lock', 'memory/.control/desktop-session.lock', 'memory/.state/'+service)))


def _move(source, target, receipt, marker):
    from .clean_update import directory_identity
    from .first_start import _move as transfer
    binding = receipt['moving']
    if source.is_dir():
        if directory_identity(source) != binding['source_id']:
            raise ValueError('Previous profile directory changed during relocation')
        if 'copy_id' not in binding:
            if target.exists():
                raise ValueError('Profile destination is already occupied')
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                source.rename(target)
            except OSError as exc:
                if exc.errno != errno.EXDEV and getattr(exc, 'winerror', None) != 17:
                    raise
                target.mkdir()
                binding['copy_id'] = directory_identity(target)
                write(marker, receipt)
        if 'copy_id' in binding:
            if directory_identity(target) != binding['copy_id']:
                raise ValueError('Profile destination changed during transfer')
            transfer(source, target, strict=True)
    if directory_identity(target) != binding.get('copy_id', binding['source_id']):
        raise ValueError('Relocated profile identity differs')


def externalize(root, previous):
    from .runner_startup import committed_program
    root = Path(root)
    manifest = read(root/'python-app.json')
    if manifest.get('format') != 'helene-python-app.v1' or manifest.get('server') or not (root/'helene.json').is_file():
        return
    pending = previous.get('moving') or {}
    if not committed_program(root):
        if pending:
            raise RuntimeError('A previous profile transfer has not finished')
        return
    rows = {path: load(path) for path in configs(root) if path.is_file()}
    homes = {path: tree_path(path, value) for path, value in rows.items() if value.get('tree')}
    internal = [path for path, tree in homes.items() if tree.is_relative_to(root)
                and rows[path].get('mode') != 'remote']
    if pending and str(homes.get(root/pending['name'])) not in (pending['source'], pending['target']):
        raise ValueError('Selected profile changed during relocation')
    old_backups = root/'backups'
    main = root/'helene.json'
    previous_backups = (main in homes and rows[main].get('mode') != 'remote'
                        and not (rows[main].get('backup') or {}).get('dir') and old_backups.is_dir())
    if not internal and not previous_backups:
        return
    from . import life_storage, portable_profile, session_host
    from .app_migration import code_path
    from .clean_update import directory_identity
    from .config_transaction import transaction
    marker = root/'portable-program.json'
    control = session_host.control_path(root)
    with ExitStack() as stack:
        locks = {control, *(tree/'memory/.control/desktop-session.json' for tree in homes.values())}
        for path in sorted(locks, key=lambda p: os.path.normcase(str(p))):
            stack.enter_context(transaction(path.with_name('desktop-session-launch')))
        descriptor = read(control)
        if (descriptor and session_host.process_state(descriptor) in ('alive', 'unknown')) or not _idle(control.parents[2]):
            if pending:
                raise RuntimeError('Previous profile transfer still needs exclusive access')
            return
        for config in sorted(internal, key=lambda p: p.relative_to(root).as_posix() != pending.get('name')):
            source, value = homes[config], rows[config]
            name = config.relative_to(root).as_posix()
            prior = (previous.get('profiles') or {}).get(name)
            code = code_path(config, value)
            if (source == root or code.is_relative_to(source) or source.is_relative_to(code)
                    or source.relative_to(root).parts[0].lower() in {'app','runtime','code','tree','.helene','.git'}
                    or any(p.is_relative_to(source) for p in rows)
                    or any(p != config and (tree.is_relative_to(source) or source.is_relative_to(tree))
                           for p, tree in homes.items())):
                raise ValueError('Separate mixed or overlapping profile roots before moving data')
            plain(config); plain(config.parent/value['tree'])
            birth = config.with_name('kit-birth.json')
            ticket = load(plain(birth)) if birth.exists() else None
            moving = pending if pending.get('name') == name else None
            if moving:
                target = plain(moving['target'])
                if (moving['source'] != str(source) or target.is_relative_to(root)
                        or not (target == portable_profile.default_data() or target.is_relative_to(portable_profile.peer_root()))):
                    raise ValueError('Interrupted profile transfer has different roots')
            else:
                if value.get('return_pending') or not (source/'memory').is_dir() or not _idle(source):
                    continue
                identity = read(source/'memory/.control/profile-identity.json')
                if prior and prior['id'] != identity.get('id'):
                    raise ValueError('Configured data identity changed before relocation')
                target = plain(portable_profile.default_data())
                if config.parent != root or target.exists() or target.is_relative_to(root) or root.is_relative_to(target):
                    target = plain(portable_profile.new_peer_tree(root, config.parent.name if config.parent != root else 'main', homes.values()))
                moving = {'name': name, 'source': str(source), 'target': str(target), 'source_id': directory_identity(source)}
            if ticket and (ticket.get('schema') != 1 or ticket.get('tree') not in (str(source), str(target))):
                raise ValueError('Birth receipt belongs to a different profile')
            if not _idle(source) or not _idle(target):
                raise RuntimeError('Profile has a writer during relocation')
            if 'copy_id' not in moving and source.is_dir():
                life_storage.check_transition(source, target, root, code, recover=True)
            if not previous:
                previous.update(format='helene-portable-program.v1', id=uuid.uuid4().hex, program=str(root))
            previous['moving'] = moving
            write(marker, previous)
            _move(source, target, previous, marker)
            life_storage.check_transition(target, target, root, code)
            if ticket:
                write(birth, dict(ticket, tree=str(target)))
            for section, key in (('backup', 'dir'), ('voice', 'tts_reference')):
                block = value.get(section)
                if isinstance(block, dict) and block.get(key):
                    path = (config.parent/Path(block[key]).expanduser()).resolve()
                    if path.is_relative_to(source):
                        block[key] = str(target/path.relative_to(source))
            _write(config, dict(value, tree=str(target)), private=True)
        if previous_backups:
            # Move only the backup files we recognize. Never merge arbitrary
            # contents of a directory the user might also have used manually.
            from .essential_backup import destination
            from .first_start import _move as move
            import re
            folder = plain(destination(root))
            if not folder.is_relative_to(root):
                for archive in plain(old_backups).glob('*.zip'):
                    if re.fullmatch(r'\d{8}-\d{6}-\d{6}-[\w-]+\.zip', archive.name) and not archive.is_symlink():
                        target = folder/archive.name
                        if not target.exists() and archive.is_file():
                            move(archive,target)
