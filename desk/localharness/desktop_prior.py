"""Import the last ordinary 3.9/3.10 desktop, never its program.

No sibling search or shortcut registration. A discarded extraction leaves only
its primary profile, which ordinary first-start already knows how to reconnect.
The caller holds desktop-first-open. Publish the entire roster in one rename;
in particular a 3.9 peer's embedded data must never depend on the old folder.
"""
from contextlib import ExitStack, nullcontext
import hashlib
import json
import os
import sys
import tempfile

from . import desktop_status, legacy_desktop as legacy, portable_profile, session_exit, session_host
from .config_transaction import transaction
from .essential_backup import load
from .first_start import plain
from .package_notice import PRIOR_FORMAT, PRIOR_PACKAGE, read, version
from .phone_tunnel.platform_support import fsync_directory
from .private_files import write_private
from .windows_paths import Path, wide


def _previous(program, profile, data, *, discarded=False):
    """Use the selected session, or a unique path-bound Exit when it is absent."""
    control = plain(data / 'memory/.control')
    if not control.is_dir():
        return None

    def candidate(record, exit_path=None):
        name = record.get('program')
        if not isinstance(name, str) or not Path(name).is_absolute():
            return None
        root = Path(name)
        if ('..' in root.parts or any(p.casefold() == '.praxis-desktop' for p in root.parts)
                or (os.name == 'nt' and root.drive.startswith('\\\\'))):
            return None
        old = plain(root)
        if (str(old) != name or any(old.is_relative_to(p) or p.is_relative_to(old)
                                    for p in (profile, program))):
            return None
        if exit_path and session_exit.profile_path(old, data) != exit_path:
            return None
        if discarded:
            return old if not old.exists() else None
        meta = read(plain(old / 'python-app.json'))
        if (meta.get('format') != 'helene-python-app.v1' or meta.get('server')
                or meta.get('version') not in ('3.9.0', '3.10.0')
                or meta.get('desktop_profile') or not plain(old / 'helene.json').is_file()):
            return None
        value = load(old / 'helene.json')
        tree = portable_profile.desktop_tree(profile / 'desktop', plain(old / (value.get('tree') or 'data')), legacy=True)
        if tree != data:
            from .profile_move import check_return_chain
            check_return_chain(data, tree, verify_archives=False)
        return old

    session = plain(control / 'desktop-session.json')
    if session.exists():
        owner = load(session)
        if owner.get('format') == session_host.FORMAT and owner.get('tree') == str(data):
            # Do this even if the old ZIP went away. A blocked attempt must
            # not create an empty desktop/ and thereby consume the import.
            if session_host.process_state(owner) not in ('absent', 'changed'):
                raise ValueError('Close the previous Hélène before importing its desktop')
            return candidate(owner)  # never fall back to a still older Exit
        return None
    if discarded:return None  # only the selected session, never a historical Exit
    found = set()
    for path in control.glob('programme-exit-*.json'):
        item = read(plain(path))
        if item.get('format') == session_exit.FORMAT and (old := candidate(item, path)):
            found.add(old)
    if len(found) > 1:
        raise ValueError('More than one previous desktop selects this profile')
    return next(iter(found), None)


def _configs(old):
    yield old / 'helene.json'
    peers = plain(old / 'agents')
    if peers.is_dir():
        for child in sorted(peers.iterdir()):
            if plain(child).is_dir() and plain(child / 'helene.json').is_file():
                yield child / 'helene.json'


def _plan(program, old, desktop, configs):
    """Return source -> destination, edits and the exact homes to fence."""
    copies, edits, trees, embedded = {}, {}, set(), {}
    marker = plain(old / 'portable-program.json')
    previous = load(marker) if marker.exists() else {'program': str(old), 'profiles': {}}
    if marker.exists() and (previous.get('format') != 'helene-portable-program.v1'
                            or not isinstance(previous.get('profiles'), dict) or previous.get('moving')):
        raise ValueError('Finish the previous profile relocation first')

    def include(path):
        path = plain(path)
        if path.is_file():
            copies[path] = path.relative_to(old)
        elif path.is_dir():
            for source in legacy._files(path, device=old.stat().st_dev):
                copies[source] = source.relative_to(old)
        elif path.exists():
            raise ValueError('Unexpected desktop document: ' + str(path))

    for name in ('agent-default.json', 'window-preferences.json', 'owner-stop.json',
                 '.helene-component-pins.json', 'portable-program.json', 'server-install.json',
                 '.helene/settings-backups', 'agents-attic', '_state/attic'):
        include(old / name)
    for config in configs:
        directory = config.parent
        for name in ('kit-birth.json', 'kit-birth.json.claim', 'soul-seed.md', 'skills-seed', 'backups',
                     'helene.json.server-transfer.json'):
            include(directory / name)
        key = hashlib.sha256(str(config).encode()).hexdigest()[:20]
        sidecar = plain(directory / ('.server-transfer-' + key + '.json'))
        adjacent = directory / 'helene.json.server-transfer.json'
        if sidecar.is_file() and adjacent not in copies:
            copies[sidecar] = adjacent.relative_to(old)
        value = load(config)
        tree = plain(directory / (value.get('tree') or 'data'))
        prior = previous['profiles'].get(config.relative_to(old).as_posix())
        target = tree
        birth = directory / 'kit-birth.json'
        ticket = load(birth) if birth in copies else {}
        if birth in copies:
            if ticket.get('schema') != 1 or ticket.get('tree') != str(tree):
                raise ValueError('Birth receipt belongs to another profile')
            if ticket.get('state') not in ('complete', 'partial'):
                # This old installation stays usable. Copying an unused birth
                # permission would let two programs independently consume it.
                raise ValueError('Finish creating the agent in the previous Hélène before switching: ' + str(directory))
        if directory != old and tree == directory / 'data':
            target = desktop / 'imports' / directory.name / 'data'
            embedded[tree] = target
            if birth in copies:
                edits[birth] = dict(ticket, tree=str(target))
            if not tree.is_dir():
                raise ValueError('Missing previous peer data: ' + str(tree))
        else:
            portable_profile.desktop_tree(desktop, tree, peer=directory != old, legacy=True)
            if not tree.is_dir() and value.get('mode') != 'remote':
                raise ValueError('Missing previous agent data: ' + str(tree))
        if prior and load(plain(tree / 'memory/.control/profile-identity.json')).get('id') != prior['id']:
            raise ValueError('Previous profile identity changed')
        if tree in trees:
            raise ValueError('Two previous agents select the same profile')
        trees.add(tree)
        value['tree'] = str(target)
        for section, key in (('backup', 'dir'), ('voice', 'tts_reference')):
            block = value.get(section)
            if not isinstance(block, dict) or not block.get(key):
                continue
            path = Path(block[key]).expanduser()
            if key == 'tts_reference' and not path.is_absolute() and (tree / path).is_file():
                continue
            source = plain(directory / path)
            if source.is_relative_to(tree):
                block[key] = str(target / source.relative_to(tree))
            elif source.is_relative_to(old):
                if key == 'dir':
                    if not any(source.is_relative_to(p / 'backups') for p in (directory, old)):
                        raise ValueError('Separate custom in-program backups before migration')
                    block[key] = str(desktop / source.relative_to(old))
                elif source.is_file():
                    if source not in copies:
                        copies[source] = Path('references') / source.relative_to(old)
                    block[key] = str(desktop / copies[source])
            elif key == 'dir':
                block[key] = str(source)
        edits[config] = portable_profile._desktop_config(value, program, desktop, dict(previous, program=str(old)))
    return copies, edits, trees, embedded


def _copy_peer(source, target, program, stopped):
    from .data_files import inventory
    from .life_storage import check_transition
    target.mkdir(mode=0o700, parents=True)
    if plain(source / '.git').is_file():
        raise ValueError('Separate the previous peer worktree before migrating')
    directories, files, aliases = inventory(source)
    if aliases:
        raise ValueError('Separate linked files in the previous peer before migrating')
    for name in directories[1:]:
        (target / name).mkdir(mode=0o700)
    stamps = {}
    def copy(path):
        if stopped and stopped():
            raise InterruptedError('Desktop migration stopped')
        destination = target / path.relative_to(source)
        legacy._copy(path, destination)
        legacy._require(destination, legacy._digest(path))
        if os.name != 'nt':
            destination.chmod(0o600 | (path.stat().st_mode & 0o100))
        stamps[path] = path.stat().st_mtime_ns
    legacy._batches(files, copy)
    dirs, after, aliases = inventory(source)
    if aliases or set(dirs) != set(directories) or stamps != {p: p.stat().st_mtime_ns for p in after}:
        raise ValueError('Peer data changed during migration')
    check_transition(target, target, program, program / 'tree', recover=True)


def _record_package(folder, scope, version, trees):
    # The previous scope was the extraction, not ~/Helene/desktop. No
    # executable path from this receipt will be opened by the new runtime.
    prior = dict(format=PRIOR_FORMAT, scope=scope, version=version, trees=sorted(trees))
    write_private(folder / PRIOR_PACKAGE, json.dumps(prior).encode())


def adopt(program, profile, *, stopped=None):
    """Copy only known, idle previous settings. Never retire an ordinary ZIP."""
    program, profile = plain(program), plain(profile)
    desktop = plain(profile / 'desktop')
    if desktop.exists():
        return False
    data = profile / 'data' if os.name == 'nt' else profile
    old = _previous(program, profile, data)
    if old is None:
        if read(plain(data / 'memory/.state/server-transfer.json')).get('phase') == 'returned-retired':
            raise ValueError('Restore the previous Hélène folder to reconnect the agent returned from the server')
        # A refused clean handoff can outlive the sender's extraction. Only
        # reconcile that exact job; do not recreate or import the missing ZIP.
        from . import desktop_update_request as jobs
        job = jobs.status(data)
        if job.get('state') in jobs.ACTIVE and job.get('from_version') in ('3.9.0','3.10.0'):
            discarded = _previous(program, profile, data, discarded=True)
            if discarded and str(discarded) == job.get('program'):
                with ExitStack() as stack:
                    legacy._idle(discarded, [data], stack, program, desktop, primary=data)
        # First start can reconnect just the primary after the ZIP has been
        # discarded or replaced in place. _previous checked the last session's
        # owner above. Do not recover any settings or trust a historical Exit.
        session = read(plain(data / 'memory/.control/desktop-session.json'))
        name = session.get('program')
        if (session.get('format') == session_host.FORMAT and session.get('tree') == str(data)
                and isinstance(name, str) and Path(name).is_absolute()):
            prior = read(plain(data / 'memory/.state/package-version.json'))
            scope = hashlib.sha256(name.encode()).hexdigest()
            if prior.get('scope') == scope and version(prior.get('version')).startswith('3.'):
                _record_package(desktop, scope, prior['version'], [str(data)])
        return False
    status = nullcontext() if '--prepare-only' in sys.argv else desktop_status.show('profile')
    with status, ExitStack() as stack:
        stack.enter_context(legacy._lock(old / '.agent-default.lock'))
        configs = list(_configs(old))
        for path in [*configs, old / 'window-preferences.json', old / 'portable-program.json']:
            stack.enter_context(transaction(path, timeout_sec=0))
        plan = _plan(program, old, desktop, configs)
        copies, edits, trees, embedded = plan
        legacy._idle(old, [data, *sorted(trees - {data})], stack, program, desktop, primary=data)
        scratch = plain(profile / 'agents')  # excluded from legacy POSIX primary git
        scratch.mkdir(mode=0o700, exist_ok=True)
        temp = stack.enter_context(tempfile.TemporaryDirectory(prefix='.desktop-prior-', dir=scratch))
        stage = Path(temp) / 'desktop'
        stage.mkdir(mode=0o700)
        for source, target in embedded.items():
            _copy_peer(source, stage / target.relative_to(desktop), program, stopped)
        for source, name in copies.items():
            if source not in edits:
                legacy._copy(source, stage / name)
        for source, value in edits.items():
            target = stage / source.relative_to(old)
            write_private(target, (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode())
            if load(target) != value:
                raise ValueError('Desktop settings copy differs')
        for source, name in copies.items():
            if source not in edits:
                legacy._require(stage / name, legacy._digest(plain(source)))
        _record_package(stage, hashlib.sha256(str(old).encode()).hexdigest(),
                        load(old / 'python-app.json')['version'],
                        [value['tree'] for path, value in edits.items()
                         if path in configs and value.get('mode') != 'remote'])
        legacy._quiescent(old)
        if (desktop.exists() or _previous(program, profile, data) != old or list(_configs(old)) != configs
                or _plan(program, old, desktop, configs) != plan):
            raise ValueError('Previous desktop changed during import')
        if stopped and stopped():
            raise InterruptedError('Desktop migration stopped before publication')
        for folder, _, _ in os.walk(wide(stage), topdown=False):
            fsync_directory(Path(folder))
        stage.rename(desktop)
        fsync_directory(profile)
        return True
