"""Independent profile custody and relocatable configuration for archives."""
from contextlib import ExitStack
from .windows_paths import Path
from . import desktop_layout
import hashlib
import os
import shutil
import uuid


def default_data():
    """New data default only; existing configured profiles never move silently."""
    return Path.home() / 'Helene' / 'data' if os.name=='nt' else Path.home() / 'Helene'


def peer_root(data=None, *, program=None):
    """4.0 reserves ~/Helene/agents; older profiles keep their original layout."""
    if program is not None and desktop_layout.portable(program):
        return desktop_layout.home() / 'agents'
    primary = Path(data) if data is not None else default_data()
    return primary.with_name('agents' if os.name == 'nt' else 'Helene-agents')


def new_peer_tree(root, agent_id, others=()):
    """Choose, but do not create, a distinct home even for a reused roster id."""
    base = peer_root(program=root)
    desktop = desktop_layout.portable(root)
    if desktop:
        from .first_start import plain
        base = plain(base)
    home = base.resolve() / f'{agent_id}-{uuid.uuid4().hex}'
    for path in (root, *others, default_data()):
        path = Path(path).resolve()
        if desktop and path == base.parent:
            # Legacy POSIX main stores its memory directly under ~/Helene.
            # Its desktop and agents subtrees are reserved, not primary data.
            continue
        if home.is_relative_to(path) or path.is_relative_to(home):
            raise ValueError('Keep agent data outside the program and other profiles: ' + str(home))
    return home / 'data'


def forget_peer(root, config):
    """Retire the binding of an absent peer under the roster writer lock.

    Removal can be followed by creation before another bind_program pass.
    Never relax the profile identity check on a live config to handle this.
    """
    from .essential_backup import load
    from .package_notice import write
    from .config_transaction import transaction
    marker = root / 'portable-program.json'
    if not marker.exists():
        return
    with transaction(marker):
        value = load(marker)
        if value.get('format') != 'helene-portable-program.v1' or config.exists():
            raise ValueError('Cannot retire a live or unknown profile binding')
        name = config.relative_to(root).as_posix()
        if name in value.get('profiles', {}):
            del value['profiles'][name]
            write(marker, value)


def rebase_program(value, program):
    """Bind only the executable fields. Never infer the program from a profile."""
    from .agents import DEFAULT_PYTHON
    program = Path(program).resolve()
    return dict(value, python=str(program / DEFAULT_PYTHON), code=str(program / 'tree'),
                app=str(program / 'app/deskapp.py'), runner=str(program / 'app/localharness/runner.py'))


def desktop_tree(folder, raw, *, peer=False, legacy=False):
    """Check a desktop data pointer, never a request to create or copy data."""
    from .first_start import plain
    if not isinstance(raw, (str, os.PathLike)) or not Path(raw).is_absolute():
        raise ValueError('Select the existing profile data folder under ~/Helene')
    tree = plain(raw)
    folder = Path(folder)
    home = folder.parent
    if any(tree != root and tree.is_relative_to(root) for root in (folder / 'returns', folder / 'imports')):
        return tree
    peers = home / 'agents'
    if peer:
        if tree != peers and tree.is_relative_to(peers):
            return tree
        if legacy:
            from .profile_move import peer_destination
            if peer_destination(folder, tree) is not None:
                return tree
    elif tree.is_relative_to(home) and not (tree.is_relative_to(folder) or tree.is_relative_to(peers)):
        return tree
    elif legacy:
        from .profile_move import return_destination
        if return_destination(folder, tree):
            return tree  # check_peer_move verifies both receipts before retirement
    raise ValueError('Import the existing agent into ~/Helene before opening this profile: ' + str(tree))


def _desktop_config(value, program, folder, previous):
    revised = rebase_program(value, program)
    relay = value.get('relay')
    if isinstance(relay, dict) and relay.get('executable'):
        # A previous package-local relay is not a user-selected independent
        # installation. Use the current component, never execute a retired copy.
        path = Path(relay['executable']).expanduser()
        old = Path(previous.get('program') or program)
        if (not path.is_absolute() or path.is_relative_to(old) or path.is_relative_to(program)
                or path.is_relative_to(folder.parent.parent / '.praxis-desktop')):
            revised['relay'] = {key: item for key, item in relay.items() if key != 'executable'}
    return revised


def _identity(tree, prior, profiles, *, strict=False):
    from .essential_backup import load
    from .package_notice import read, write
    identity_file = tree / 'memory/.control/profile-identity.json'
    if strict:
        from .first_start import plain
        identity_file = plain(identity_file)
        identity = load(identity_file) if identity_file.exists() else None
        if identity is not None and (not isinstance(identity.get('id'), str) or not identity['id']):
            raise ValueError('Invalid data identity: ' + str(tree))
    else:
        identity = read(identity_file)
    if prior and (identity or {}).get('id') != prior.get('id'):
        raise ValueError('Configured data identity changed; explicitly select the intended profile')
    if not identity:
        identity = {'format': 'helene-profile-identity.v1', 'id': uuid.uuid4().hex}
        write(identity_file, identity)
    if any(row['id'] == identity['id'] for row in profiles.values()):
        raise ValueError('Two agents select the same writable profile; choose separate data folders')
    return {'id': identity['id'], 'path': str(tree)}


def _bind_desktop(program, folder, launch_locked):
    """Serialize check and rebase against both other extractions and a live owner."""
    from . import agents, component_store, session_host, profile_move
    from .config_transaction import transaction
    from .essential_backup import configs, load
    from .first_start import plain
    from .package_notice import write

    folder = plain(folder)
    if program.is_relative_to(folder.parent) or folder.parent.is_relative_to(program):
        raise ValueError('Keep the program folder outside the Hélène profile')
    marker = plain(folder / 'portable-program.json')
    # The session address itself follows main.tree. Bring the old POSIX
    # return home before asking the session layer for that address.
    if not launch_locked:
        profile_move.adopt_return(program, folder, marker)
    with ExitStack() as launch:
        control = session_host.control_path(program)
        if not launch_locked:
            launch.enter_context(transaction(control.with_name('desktop-session-launch')))
        if session_host.ensure_available(program):
            return load(marker) if marker.exists() else {}
        with ExitStack() as held:
            held.enter_context(agents._default_writer_lock(folder))
            if not plain(folder / 'helene.json').is_file():
                raise ValueError('Saved data pointer is missing; select your existing profile')
            plain(folder / 'agents')
            paths = [plain(p) for p in configs(folder)]
            for config in paths:
                held.enter_context(transaction(config))
            held.enter_context(transaction(marker))
            if session_host.control_path(program) != control:
                raise RuntimeError('Selected profile changed during launch; try again')
            previous = load(marker) if marker.exists() else {
                'format': 'helene-portable-program.v1', 'id': uuid.uuid4().hex,
                'profiles': {}, 'program': str(program)}
            if (previous.get('format') != 'helene-portable-program.v1'
                    or not isinstance(previous.get('profiles'), dict)):
                raise ValueError('Unknown program/profile binding; choose the existing profile explicitly')
            rows = {path: load(path) for path in paths}
            for config, value in rows.items():
                desktop_tree(folder, value.get('tree'), peer=config.parent != folder, legacy=True)
            profile_move.desktop_peers(program, folder, rows, marker, previous)
            profiles, pending = {}, {}
            for config, value in rows.items():
                revised = _desktop_config(value, program, folder, previous)
                if revised != value:
                    pending[config] = revised
                if value.get('mode') == 'remote' or (config.parent == folder and value.get('setup_complete') is False):
                    continue  # no local identity until the owner actually creates it
                tree = desktop_tree(folder, value.get('tree'), peer=config.parent != folder)
                if not tree.is_dir():
                    raise ValueError('Configured data folder is unavailable; reconnect it explicitly: ' + str(tree))
                name = config.relative_to(folder).as_posix()
                prior = previous['profiles'].get(name)
                if not prior and not (tree/'memory/.control/profile-identity.json').exists():
                    # A 3.x export can predate the first bind. Its server copy
                    # has no ID: do not mint one on the frozen local half only.
                    transfer = plain(tree/'memory/.state/server-transfer.json')
                    if transfer.exists() and not load(transfer).get('returned'):
                        continue
                profiles[name] = _identity(tree, prior, profiles, strict=True)
            for config, value in pending.items():
                agents._write_config(config, value)
            result = dict(previous, program=str(program), profiles=profiles)
            if result != previous or not marker.exists():
                write(marker, result)
        component_store.migrate_pins(program)
        return result


def bind_program(root, *, launch_locked=False):
    """Keep recognized program-owned paths relocatable and preserve profile ID.

    On 4.0 desktop the selected extraction owns every executable path. Legacy
    packages retain their external overrides. A missing old data pointer asks
    for explicit reconnection instead of creating a new identity after a move.
    """
    from .essential_backup import configs, load
    from .package_notice import read, write
    from .config_transaction import transaction
    from .agents import _default_writer_lock
    from .profile_move import externalize
    root = Path(root).resolve()
    folder = desktop_layout.state(root)
    if folder != root:
        return _bind_desktop(root, folder, launch_locked)
    marker = root / 'portable-program.json'
    with _default_writer_lock(root), transaction(marker):
        previous = read(marker)
        if previous and previous.get('format') != 'helene-portable-program.v1':
            raise ValueError('Unknown program/profile binding; choose the existing profile explicitly')
        old = Path(previous.get('program', str(root)))
        if previous and not (root / 'helene.json').is_file():
            raise ValueError('Saved data pointer is missing; select your existing profile, do not create another identity')
        externalize(root, previous)
        profiles = {}
        pending = []
        for config in configs(root):
            if not config.is_file():
                continue
            value = load(config)
            if value.get('mode') == 'remote':
                continue
            revised = dict(value)
            for key in ('tree', 'code', 'python', 'app', 'runner'):
                raw = revised.get(key)
                if not isinstance(raw, str) or not raw:
                    continue
                path = Path(raw)
                if path.is_absolute() and path.is_relative_to(old):
                    revised[key] = os.path.relpath(root / path.relative_to(old), config.parent)
            backup = revised.get('backup')
            if isinstance(backup, dict) and isinstance(backup.get('dir'), str):
                path = Path(backup['dir'])
                if path.is_absolute() and path.is_relative_to(old):
                    revised['backup'] = dict(backup, dir=os.path.relpath(root / path.relative_to(old), config.parent))
            relay=revised.get('relay')
            if isinstance(relay,dict) and isinstance(relay.get('executable'),str):
                path=Path(relay['executable']).expanduser()
                if path.is_absolute() and path.is_relative_to(old):
                    # Relay resolver uses installation root, not agent config dir.
                    revised['relay']=dict(relay,executable=path.relative_to(old).as_posix())
            raw = revised.get('tree')
            if not isinstance(raw, str) or not raw:
                raise ValueError('Profile pointer missing; select the existing data folder')
            tree = Path(raw)
            tree = (tree if tree.is_absolute() else config.parent / tree).resolve()
            name = config.relative_to(root).as_posix()
            prior = (previous.get('profiles') or {}).get(name)
            if not tree.is_dir():
                # Only a legacy in-program secondary could be published without a home.
                # A consumed birth receipt or a previously bound profile must never recreate lost data.
                birth = read(config.parent / 'kit-birth.json')
                if (prior or config.parent.parent != root / 'agents' or tree != config.parent / 'data'
                        or birth.get('schema') != 1 or birth.get('source') != 'agents.create'
                        or birth.get('state') != 'prepared' or birth.get('tree') != str(tree)):
                    raise ValueError('Configured data folder is unavailable; reconnect it explicitly: ' + str(tree))
                tree.mkdir(exist_ok=True)
            profiles[name] = _identity(tree, prior, profiles)
            if revised != value:
                pending.append((config, revised))
        for config, value in pending:
            write(config, value)
        value = {'format': 'helene-portable-program.v1', 'id': previous.get('id') or uuid.uuid4().hex,
                 'program': str(root), 'profiles': profiles}
        if value != previous:
            write(marker, value)
        return value


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def detach_links(source, destination, relocated):
    # A portable profile cannot depend on a package path or another worktree.
    # Keep local links local; materialize external links without following cycles.
    for path in list(destination.rglob('*')):
        if not path.is_symlink():continue
        original=source/path.relative_to(destination)
        target=original.resolve(strict=True)
        if original.parent.resolve().is_relative_to(target):
            raise ValueError('Cyclic profile link requires attention: '+str(original))
        replacement=None
        for before,after in relocated.items():
            if target.is_relative_to(before):
                replacement=after/target.relative_to(before);break
        path.unlink()
        if replacement is not None:
            path.symlink_to(os.path.relpath(replacement,path.parent),target_is_directory=target.is_dir())
        elif target.is_dir():
            # Reject cycles before copytree follows a link. A clear refusal
            # retains the installed application and never authorizes removal.
            for child in target.rglob('*'):
                if child.is_symlink() and child.parent.resolve().is_relative_to(child.resolve(strict=True)):
                    raise ValueError('Cyclic external profile link: '+str(child))
            shutil.copytree(target,path,symlinks=False)
        else:shutil.copy2(target,path)


def verify_copy(source,destination,progress=None):
    ephemeral={'.desktop-owner.lock','.python-desktop-status'}
    pairs=[]
    for path in source.rglob('*'):
        relative=path.relative_to(source)
        if path.name in ephemeral or path.name.startswith(('.python-desktop-status.','.python-window-')):continue
        if relative == Path('.git') and path.is_file():continue  # independent worktree repository
        other=destination/relative
        if path.is_file():pairs.append((path,other))
    from .parallel_files import verify_pairs
    verify_pairs(pairs,progress)


def relative_config(value,config,root):
    if desktop_layout.portable(root):
        return rebase_program(value, root)
    value=dict(value)
    for key in ('tree','code','python','app','runner'):
        if not value.get(key):continue
        path=Path(value[key])
        if path.is_absolute() and path.is_relative_to(root):
            value[key]=os.path.relpath(path,config.parent)
    backup=value.get('backup')
    if isinstance(backup,dict) and backup.get('dir'):
        path=Path(backup['dir'])
        if path.is_absolute() and path.is_relative_to(root):
            value['backup']=dict(backup,dir=os.path.relpath(path,config.parent))
    return value
