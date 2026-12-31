"""Detach old packaged homes on the first *committed*, idle desktop launch.

Clean switches already move them. A preserve overlay must retain the old paths
through startup proof and rollback. Its next ordinary bind owns the roster and
portable-program.json; the one pending rename travels in that same receipt.
"""
from contextlib import ExitStack
import errno
import os
import re
import uuid

from .essential_backup import configs, load, tree_path
from .package_notice import read, write
from .first_start import _write, plain
from .windows_paths import Path


def _idle(tree, *, relocating=True):
    from . import desktop_update_request as jobs, migration_lifecycle
    transfer = tree/'memory/.state/server-transfer.json'
    if relocating and transfer.exists() and read(transfer).get('phase') != 'server-stopped':
        return False
    from .boot import dead_local_owner, tree_lock_path
    # Leave the dead heartbeat in place for the runner to recover after moving.
    lock = tree_lock_path(tree)
    service = 'forks.service.lock' if os.name == 'nt' else 'forks.service'
    return ((not os.path.lexists(lock) or dead_local_owner(lock))
            and (not relocating or jobs.status(tree).get('state') not in jobs.ACTIVE)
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


def _return_path(tree):
    """The 3.x server helper staged each new return beside its predecessor.

    Derive the addresses from the selected tree alone, not from a receipt's
    arbitrary path. A checked chain will authorize one outer rename.
    """
    path = [tree]
    while tree.name == 'data' and tree.parent.name == 'roots':
        unit = tree.parent.parent
        match = re.fullmatch(r'(Helene|data)-r[a-f0-9]{8}(?:-(?:[2-9]|[1-9][0-9]+))?', unit.name)
        if not match:
            break
        tree = unit.with_name(match[1])
        path.append(tree)
    return path[::-1]


def peer_destination(folder, tree):
    original = _return_path(tree)[0]
    target = _peer_home(folder, original)
    if target:
        return target / tree.parent.relative_to(original.parent)


def _peer_home(folder, tree):
    """Two legacy layouts: 3.10 peers, and a 3.9 clean switch's retained peers."""
    if tree.name != 'data':
        return None
    home = folder.parent
    base = tree.parent.parent
    if base == home.parent / 'Helene-agents' and tree.parent.name not in ('removed', 'legacy-settings'):
        return home / 'agents' / tree.parent.name
    retained = base.parent
    if (base.name == 'agents' and retained.parent in (home, home.parent)
            and re.fullmatch('retained-[a-f0-9]{32}', retained.name)):
        return home / 'agents' / (tree.parent.name + '-' + retained.name[9:])
    return None


def _peer_idle(tree, *, previous_tree=None):
    from . import desktop_update_request as jobs, migration_lifecycle
    transfer = plain(tree / 'memory/.state/server-transfer.json')
    if not (_idle(tree, relocating=False) and migration_lifecycle.owner_lease_available(transfer.with_suffix('.lock'))):
        return False
    if transfer.exists():
        row = load(transfer)
        # A completed deployment still holds local launch. Its receipt and
        # archive move with the offline profile without resuming either side.
        if row.get('phase') not in ('server-stopped', 'ready') or row.get('return'):
            return False
    job = jobs.status(tree)
    if job.get('state') not in jobs.ACTIVE:
        return True
    from .portable_update_bridge import moving_job
    if moving_job(tree, job):
        return True
    jobs.supersede_inactive_legacy(tree, previous_tree=previous_tree)
    return jobs.status(tree).get('state') not in jobs.ACTIVE


def return_destination(folder, tree):
    """3.10 put a POSIX main return next to ~/Helene, not inside it."""
    path = _return_path(tree)
    if len(path) > 1 and path[0] == folder.parent:
        return folder / 'returns' / tree.parent.parent.relative_to(folder.parent.parent)


def _return_archive(source):
    # Retry numbers belong to staging homes only; all use one download.
    return source.with_name('-'.join(source.name.split('-', 2)[:2]) + '.payload')


def _return_idle(tree, *, previous_tree=None):
    from .session_host import process_state
    descriptor = plain(tree / 'memory/.control/desktop-session.json')
    return (_peer_idle(tree, previous_tree=previous_tree) and (not descriptor.exists()
            or process_state(load(descriptor)) in ('absent', 'changed')))


def _later_departure(record):
    # recover_local closes the later outbound job without replacing the
    # returned tree. Its original activation is still in transfer history.
    return record.get('phase') == 'ready' or (record.get('phase') == 'server-stopped'
        and not record.get('return') and 'returned' not in record)


def check_return_chain(original, tree, *, require_origin=True, verify_archives=True):
    """Verify every retired predecessor against the next snapshot.

    On the second deployment the live receipt is replaced and the previous
    return is archived under its transfer id. Do not select by date or glob.
    """
    from .carry_inventory import file_sha256
    from . import migration_lifecycle, session_host
    path = _return_path(tree)
    if len(path) < 2 or path[0] != original:
        raise ValueError('Previous desktop selects a different profile')
    for before, current in zip(path, path[1:]):
        source = current.parent.parent
        payload = _return_archive(source)
        prior = plain(before / 'memory/.state/server-transfer.json')
        former = load(prior) if prior.exists() else {}
        state = plain(current / 'memory/.state')
        if require_origin or len(path) > 2 or former:
            if (former.get('phase') != 'returned-retired'
                    or not re.fullmatch('[a-f0-9]{24}', former.get('id', ''))):
                raise ValueError('Unconfirmed predecessor of server return: ' + str(before))
            descriptor = plain(before / 'memory/.control/desktop-session.json')
            if (not _idle(before, relocating=False)
                    or not migration_lifecycle.owner_lease_available(plain(prior.with_suffix('.lock')))
                    or descriptor.exists() and session_host.process_state(load(descriptor)) not in ('absent','changed')):
                raise RuntimeError('A previous server return is still in use')
        record = load(plain(state / 'server-transfer.json'))
        if current != tree or _later_departure(record):
            if not former or record.get('id') == former['id'] or not re.fullmatch('[a-f0-9]{24}', record.get('id', '')):
                raise ValueError('Unconfirmed server return history')
            record = load(plain(state / 'server-transfer-history' / (former['id'] + '.json')))
        returned = record.get('returned') or {}
        ready = load(plain(source / '.payload-ready.json'))
        identity = returned.get('id', '')
        if (record.get('phase') != 'server-stopped' or record.get('return')
                or not re.fullmatch('[a-f0-9]{24}', record.get('id', ''))
                or former and record['id'] != former['id']
                or former.get('return') and former['return'].get('id') != identity
                or not re.fullmatch('[a-f0-9]{16}', identity)
                or payload.name != before.name + '-r' + identity[:8] + '.payload'
                or returned.get('home') != str(source) or returned.get('previous_data') != str(before)
                or returned.get('archive') != str(payload / 'payload.zip')
                or ready.get('prepared') is not True or ready.get('roots', {}).get('data') != str(current)
                or not re.fullmatch('[a-f0-9]{64}', returned.get('sha256', ''))
                or returned['sha256'] != ready.get('sha256')):
            raise ValueError('Unrecognized server return: ' + str(current))
        if verify_archives and plain(payload).exists():
            with plain(payload / 'payload.zip').open('rb') as archive:
                if file_sha256(archive) != returned['sha256']:
                    raise ValueError('Changed server return archive: ' + str(payload))


def _return_units(tree, target):
    """Move the outer verified return and its download; later ones nest inside."""
    from .clean_update import directory_identity
    path = _return_path(tree)
    source = path[1].parent.parent
    payload = _return_archive(source)
    check_return_chain(path[0], tree, require_origin=False)
    units = [source]
    if plain(payload).exists():
        units.append(payload)
    parent = next(p for p in target.parents if plain(p).exists())
    for path in units:
        if path.stat().st_dev != parent.stat().st_dev:
            raise ValueError('Keep the returned profile on the same volume before upgrading')
        if plain(target.parent / path.name).exists():
            raise ValueError('Conflicting server return: ' + str(path))
    return {path.name: directory_identity(path) for path in units}


def _rebase_transfer(old, new, rebase):
    """The active receipt and the matching project roots travel together."""
    transfer = plain(new / 'memory/.state/server-transfer.json')
    if not transfer.exists():
        return
    record = load(transfer)
    path = _return_path(old)
    records = {transfer: record}
    if len(path) > 1:
        if _later_departure(record):
            prior = plain(Path(rebase(str(path[-2]))) / 'memory/.state/server-transfer.json')
            identity = load(prior).get('id', '')
            if not re.fullmatch('[a-f0-9]{24}', identity):
                raise ValueError('Server return history changed during migration')
            history = plain(transfer.parent / 'server-transfer-history' / (identity + '.json'))
            record = records[history] = load(history)
        returned = record['returned']
        marker = plain(new.parent.parent / '.payload-ready.json')
        ready = load(marker)
        roots = {key: rebase(path) for key, path in ready['roots'].items()}
        if (roots.get('data') != str(new) or ready.get('sha256') != returned.get('sha256')
                or rebase(returned.get('home')) != str(new.parent.parent)):
            raise ValueError('Returned project roots changed during migration')
        if roots != ready['roots']:
            _write(marker, dict(ready, roots=roots), private=True)
    for receipt, row in records.items():
        returned = row.get('returned') or {}
        for block in (row, returned, returned.get('code') or {}):
            for key, value in block.items():
                block[key] = rebase(value)
        _write(receipt, row, private=True)


def adopt_return(program, folder, marker):
    """Move the whole verified payload together so relative project links survive.

    Both its old and future session addresses are held until config publication.
    Journal same-volume renames; never re-stage old archive bytes over newer life.
    """
    from .agents import _default_writer_lock
    from .clean_update import directory_identity
    from .config_transaction import transaction
    from .life_storage import check_transition
    config = plain(folder / 'helene.json')
    old = Path(load(config).get('tree') or '')
    moving = read(marker).get('moving') or {}
    if moving.get('kind') == 'desktop-return':
        old = Path(moving['tree'])
    target = return_destination(folder, old)
    if target is None:
        return
    old, target = plain(old), plain(target)
    source = _return_path(old)[1].parent.parent
    new = target / 'roots/data'
    target = folder / 'returns' / source.name
    with ExitStack() as stack:
        for tree in (old, new):
            stack.enter_context(transaction(tree / 'memory/.control/desktop-session-launch'))
        stack.enter_context(_default_writer_lock(folder))
        stack.enter_context(transaction(config))
        stack.enter_context(transaction(marker))
        value = load(config)
        previous = load(marker) if marker.exists() else {
            'format': 'helene-portable-program.v1', 'id': uuid.uuid4().hex, 'profiles': {}, 'program': str(program)}
        binding = previous.get('moving')
        if (previous.get('format') != 'helene-portable-program.v1' or not isinstance(previous.get('profiles'), dict)
                or value.get('tree') not in (str(old), str(new))
                or (binding and (binding.get('kind') != 'desktop-return' or binding.get('tree') != str(old)))):
            raise ValueError('Changed profile during server return migration')
        if not binding and value['tree'] == str(new):
            return  # another launch completed this move
        birth = plain(config.with_name('kit-birth.json'))
        ticket = load(birth) if birth.exists() else None
        if ticket is not None and (ticket.get('schema') != 1 or ticket.get('tree') not in (str(old), str(new))):
            raise ValueError('Birth receipt belongs to a different profile')
        prior = previous['profiles'].get('helene.json')
        if not binding:
            if (value.get('mode') == 'remote'
                    and load(plain(old / 'memory/.state/server-transfer.json')).get('phase') != 'ready'):
                raise ValueError('Unconfirmed remote profile during server return migration')
            if prior and prior['id'] != load(plain(old / 'memory/.control/profile-identity.json')).get('id'):
                raise ValueError('Configured data identity changed before relocation')
            units = check_peer_move(program, folder, old)
            binding = previous['moving'] = {'kind':'desktop-return', 'tree':str(old), 'units':units}
            write(marker, previous)
        units = binding['units']
        if source.name not in units or set(units) - {source.name, _return_archive(source).name}:
            raise ValueError('Unexpected server return migration target')
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name, identity in units.items():
            before, after = plain(source.parent / name), plain(target.parent / name)
            current = before if before.exists() else after
            if (not current.is_dir() or directory_identity(current) != identity
                    or (before.exists() and after.exists())):
                raise ValueError('Server return changed during migration')
            if name == source.name and not _return_idle(plain(current / old.relative_to(source)),
                                                         previous_tree=old if current == after else None):
                raise RuntimeError('Finish the server transfer before switching versions')
            if current == before:
                before.rename(after)
        from .portable_update_bridge import moved_profile
        moved_profile(old, new)
        check_transition(new, new, program, program / 'tree')
        def rebase(path):
            if isinstance(path, str) and Path(path).is_relative_to(source.parent):
                rel = Path(path).relative_to(source.parent)
                if rel.parts and rel.parts[0] in units:
                    return str(target.parent / rel)
            return path
        _rebase_transfer(old, new, rebase)
        if ticket is not None:
            write(birth, dict(ticket, tree=str(new)))
        for section, key in (('backup', 'dir'), ('voice', 'tts_reference')):
            block = value.get(section)
            if isinstance(block, dict) and key in block:
                block[key] = rebase(block[key])
        _write(config, dict(value, tree=str(new)), private=True)
        if prior:
            prior['path'] = str(new)
        del previous['moving']
        write(marker, previous)


def check_peer_move(program, folder, tree):
    """Preflight before retiring a legacy installation, then again at bind."""
    from .life_storage import check_transition
    target = return_destination(folder, tree)
    if target:
        if not _return_idle(tree):
            raise RuntimeError('Finish the server transfer before switching versions')
        check_transition(tree, target / 'roots/data', program, program / 'tree', recover=True)
        return _return_units(tree, folder / 'returns' / _return_path(tree)[1].parent.parent.name)
    destination = peer_destination(folder, tree)
    if destination is None:
        return
    original = _return_path(tree)[0]
    if not plain(tree).is_dir() or plain(_peer_home(folder, original)).exists():
        raise ValueError('Missing or conflicting peer data: ' + str(tree))
    if not _return_idle(tree):
        raise RuntimeError('Finish the peer transfer before switching versions')
    if original != tree:
        check_return_chain(original, tree)
    check_transition(tree, destination / 'data', program, program / 'tree', recover=True)


def desktop_peers(program, folder, rows, marker, previous):
    """Adopt only configured legacy peer homes; never scan a user's siblings.

    On POSIX 3.10 put each peer in ~/Helene-agents/<id>-<nonce>/data.
    The parent also holds its backups. Move this unit intact, journalled in the
    roster's existing receipt until both config and one-use birth agree again.
    """
    from .clean_update import directory_identity
    from .life_storage import check_transition

    moving = previous.get('moving')
    if moving and moving.get('kind') != 'desktop-peer':
        raise ValueError('Finish the previous profile transfer before switching versions')
    candidates = {}
    for config, value in rows.items():
        raw = value.get('tree')
        if not raw or not Path(raw).is_absolute():
            continue
        tree = plain(raw)
        if not _idle(tree, relocating=False):
            raise RuntimeError('A previous writer still holds this profile; exit it before switching versions')
        name = config.relative_to(folder).as_posix()
        resuming = moving and moving['name'] == name
        if config.parent == folder:
            continue
        old = plain(moving['tree']) if resuming and 'tree' in moving else (
            plain(moving['source']) / 'data' if resuming else tree)
        source = _return_path(old)[0].parent
        target = _peer_home(folder, source / 'data')
        if not target:
            continue
        target = plain(target)
        new = target / old.relative_to(source)
        if (tree not in (old, new)
                or resuming and (moving['source'] != str(source) or moving['target'] != str(target))):
            raise ValueError('Selected peer changed during relocation')
        candidates[name] = (config, source, target, old, new)
    if moving and moving['name'] not in candidates:
        raise ValueError('Missing peer during profile relocation')
    for name in sorted(candidates, key=lambda n: bool(moving and moving['name'] != n)):
        config, source, target, old, new = candidates[name]
        binding = previous.get('moving')
        if binding:
            moved = not source.exists() and target.is_dir()
            if moved and directory_identity(target) != binding.get('copy_id', binding['source_id']):
                raise ValueError('Relocated profile identity differs')
            if not _return_idle(old) or not _return_idle(new, previous_tree=old if moved else None):
                raise RuntimeError('Finish the peer transfer before switching versions')
        birth = plain(config.with_name('kit-birth.json'))
        ticket = load(birth) if birth.exists() else None
        if ticket is not None and (ticket.get('schema') != 1 or ticket.get('tree') not in (str(old), str(new))):
            raise ValueError('Birth receipt belongs to a different profile')
        if not binding:
            prior = previous['profiles'].get(name)
            if prior and prior['id'] != read(old / 'memory/.control/profile-identity.json').get('id'):
                raise ValueError('Configured data identity changed before relocation')
            check_peer_move(program, folder, old)
            previous['moving'] = {'kind': 'desktop-peer', 'name': name, 'source': str(source), 'tree': str(old),
                                  'target': str(target), 'source_id': directory_identity(source)}
            write(marker, previous)
        _move(source, target, previous, marker)
        from .portable_update_bridge import moved_profile
        moved_profile(old, new)
        check_transition(new, new, program, program / 'tree')
        def rebase(path):
            if isinstance(path, str) and Path(path).is_relative_to(source):
                return str(target / Path(path).relative_to(source))
            return path
        _rebase_transfer(old, new, rebase)
        if ticket is not None and ticket['tree'] != str(new):
            write(birth, dict(ticket, tree=str(new)))
        for path, value in rows.items():
            changed = False
            if path == config and value['tree'] != str(new):
                value['tree'] = str(new)
                changed = True
            for section, key in (('backup', 'dir'), ('voice', 'tts_reference')):
                block = value.get(section)
                if isinstance(block, dict) and block.get(key):
                    selected = Path(block[key]).expanduser()
                    if selected.is_relative_to(source):
                        block[key] = str(target / selected.relative_to(source))
                        changed = True
            if changed:
                _write(path, value, private=True)
        if name in previous['profiles']:
            previous['profiles'][name]['path'] = str(new)
        del previous['moving']
        write(marker, previous)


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
            folder = plain(destination(root))
            if not folder.is_relative_to(root):
                for archive in plain(old_backups).glob('*.zip'):
                    if re.fullmatch(r'\d{8}-\d{6}-\d{6}-[\w-]+\.zip', archive.name) and not archive.is_symlink():
                        target = folder/archive.name
                        if not target.exists() and archive.is_file():
                            move(archive,target)
