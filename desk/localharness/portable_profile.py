"""Independent profile custody and relocatable configuration for archives."""
from pathlib import Path
import hashlib
import os
import shutil
import uuid


def default_data():
    """New data default only; existing configured profiles never move silently."""
    return Path.home() / 'Helene' / 'data' if os.name=='nt' else Path.home() / 'Helene'


def peer_root(data=None):
    """Beside the default profile, never inside its exports or backups."""
    primary = Path(data) if data is not None else default_data()
    return primary.with_name('agents' if os.name == 'nt' else 'Helene-agents')


def new_peer_tree(root, agent_id, others=()):
    """Choose, but do not create, a distinct home even for a reused roster id."""
    home = peer_root().resolve() / f'{agent_id}-{uuid.uuid4().hex}'
    for path in (root, default_data(), *others):
        path = Path(path).resolve()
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


def bind_program(root):
    """Keep recognized program-owned paths relocatable and preserve profile ID.

    Only named path fields are transformed. Absolute external overrides remain
    external; a missing old data pointer asks for explicit reconnection rather
    than creating a new identity after a folder move.
    """
    from .essential_backup import configs, load
    from .package_notice import read, write
    from .config_transaction import transaction
    from .agents import _default_writer_lock
    from .profile_move import externalize
    root = Path(root).resolve()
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
            identity_file = tree / 'memory/.control/profile-identity.json'
            identity = read(identity_file)
            if prior and identity.get('id') != prior.get('id'):
                raise ValueError('Configured data identity changed; explicitly select the intended profile')
            if not identity:
                identity = {'format': 'helene-profile-identity.v1', 'id': uuid.uuid4().hex}
                write(identity_file, identity)
            if any(row['id'] == identity['id'] for row in profiles.values()):
                raise ValueError('Two agents select the same writable profile; choose separate data folders')
            profiles[name] = {'id': identity['id'], 'path': str(tree)}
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
