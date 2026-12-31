"""Legacy 3.10 seed protocol, retained for earlier migration receipts only.

Copy declared distribution files once. Never refresh a running installation
from the seed: even a newer archive must not replace authored files or settings.
The existing update owner advances active.json after accepting its successor.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import uuid

from . import package_notice
from .first_start import plain
from .ui_language import NativeValueError
from .windows_paths import Path, reserved, wide

FORMAT = 'helene-desktop-seed.v1'
BASE = '.praxis-desktop'
MARKER = '.helene/seed.json'
INVENTORY = 'python-package-files.json'


def _profile():
    if os.name == 'nt':
        from .first_start import Places
        return Places.current().profile
    return Path.home()


def _home(root):
    from .python_platform import target, distribution
    flavor = distribution(root)
    name = target(root) + ('-' + flavor if flavor else '')
    return plain(_profile().resolve() / BASE / name)


def _record(path):
    value = package_notice.read(plain(path))
    if value.get('format') != FORMAT or not value.get('id'):
        raise NativeValueError('first_unknown_receipt', 'Unknown first-start receipt')
    return value


def managed(root):
    """Only a private generation (initial copy or updater's sibling wrapper)."""
    root = Path(root)
    if BASE not in root.parts:
        return False
    home = _home(root)
    root = plain(root)
    return root == home / 'program' or (root.name == 'Helene' and root.parent.parent == home)


def _active(home):
    path = home / 'active.json'
    if not os.path.lexists(path):
        return None
    active = _record(path)
    generation = plain(home / active['program'])
    if (not generation.is_relative_to(home) or not managed(generation)
            or _record(generation / MARKER)['id'] != active['id']):
        raise NativeValueError('first_receipt_changed', 'Previous application receipt changed')
    return generation


def current():
    """Called by a packaged desktop interpreter, including a fresh extraction."""
    return _active(_home(Path(__file__).resolve().parents[2]))


@contextmanager
def _exclusive(home):
    from .phone_tunnel.platform_support import acquire_file_lock, release_file_lock
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = acquire_file_lock(home / 'seed.lock', timeout_sec=240)
    try:
        yield
    finally:
        release_file_lock(fd)


def _publish(home, root, marker):
    from .phone_tunnel.platform_support import fsync_directory
    package_notice.write(home / 'active.json', {'format': FORMAT, 'id': marker['id'],
                         'program': root.relative_to(home).as_posix()})
    fsync_directory(home)


def activate(root, *, previous=None):
    """Commit a private successor before retiring OLD. Idempotent on retry."""
    root = Path(root)
    if not managed(root):
        return False
    home = _home(root)
    with _exclusive(home):
        old = _active(home)
        if old == root:
            return True
        if old is None or previous is None or old != Path(previous):
            raise NativeValueError('first_owner_changed', 'Data ownership changed during startup')
        marker = {'format': FORMAT, 'id': uuid.uuid4().hex}
        package_notice.write(plain(root / MARKER), marker)
        _publish(home, root, marker)
        return True


def _selected_data(program):
    from .first_start import load
    config = load(plain(program / 'helene.json'))
    return plain(program / config.get('tree', 'data'))


def _retained_primary(old, data, root):
    """A crash can leave the primary renamed before the handoff is complete."""
    from . import clean_update, first_start
    from .python_source_updater import prepared_install_path
    value = clean_update.identity(old, root, package_notice.read(plain(prepared_install_path(root))))
    note = package_notice.read(plain(root / 'python-migration.json'))
    witness = package_notice.read(plain(first_start.receipt(root)))
    target = _selected_data(root)
    if (note.get('seed_adoption') is not True or note.get('remove_old') is not False
            or any(note.get(key) != value['note'].get(key) for key in (
                'id', 'old_root', 'new_root', 'old_directory_identity', 'old_data_paths', 'data_paths',
                'seed_adoption', 'remove_old'))
            or note['old_data_paths'][0] != str(data) or note['data_paths'][0] != str(target)
            or clean_update.data_source(value, target) != data
            or witness.get('format') != first_start.FORMAT or witness.get('state') not in ('handoff', 'completed')
            or witness.get('data') != str(target)
            or witness.get('clean_version') != package_notice.read(plain(root / 'python-app.json')).get('version')
            or witness.get('clean_directory_identity') != clean_update.directory_identity(root)
            or witness.get('clean_handoff') != clean_update.relocation_binding(value)):
        raise NativeValueError('first_owner_changed', 'Data ownership changed during startup')
    return target


def _binding(program, *, successor=None):
    from .clean_update import directory_identity
    data = current = _selected_data(program)
    if data.is_relative_to(program):
        if successor is not None:
            if not data.exists():
                current = _retained_primary(program, data, successor)
            else:
                from .first_start import receipt
                witness = package_notice.read(plain(receipt(successor)))
                if witness.get('clean_handoff') and witness.get('state') == 'completed':
                    raise NativeValueError('first_owner_changed', 'Data ownership changed during startup')
        else:
            # Seed custody follows the same directory, never a copy. Refuse
            # another volume before binding the wizard or moving any peers.
            from .portable_profile import default_data
            parent = plain(default_data().parent)
            while not parent.exists() and parent != parent.parent:
                parent = parent.parent
            if directory_identity(data)[0] != directory_identity(parent)[0]:
                raise ValueError('Keep the previous embedded profile on the same volume as the new data home')
    # Keep the original configured name and compare the actual directory ID,
    # even when the admitted move was of a parent of the primary tree.
    return {'program': str(program), 'program_id': directory_identity(program),
            'data': str(data), 'data_id': directory_identity(current)}


def previous(root):
    """Source for the non-deleting handoff; also survives partial preparation."""
    root = Path(root)
    if not managed(root) or not (root / MARKER).is_file():
        return None
    binding = _record(root / MARKER).get('previous')
    if not binding:
        return None
    old = plain(binding['program'])
    if _binding(old, successor=root) != binding:
        raise NativeValueError('first_owner_changed', 'Data ownership changed during startup')
    return old


def connected(root):
    """Only explicit Connect can supersede a blank POSIX wizard receipt."""
    root = Path(root)
    return (managed(root) and (root / MARKER).is_file()
            and _record(root / MARKER).get('connected') is True)


def connect_previous(root, data):
    """When the user selects a non-default profile, look for its whole roster."""
    root, data = Path(root), plain(data)
    if not managed(root) or not (root / MARKER).is_file():
        return None
    home = _home(root)
    with _exclusive(home):
        marker = _record(root / MARKER)
        if marker.get('previous'):
            if connected(root) and marker['previous']['data'] == str(data):
                return previous(root)
            raise NativeValueError('first_owner_changed', 'Data ownership changed during startup')
        old = _prior(None, data)
        if old is None or old == root:
            return None
        if (_active(home) != root or (root / 'python-migration.json').exists()
                or (root / 'kit-birth.json').exists() or (root / 'portable-program.json').exists()
                or (root / 'agents').exists()
                or package_notice.read(root / 'helene.json').get('setup_complete') is not False):
            raise NativeValueError('first_owner_changed', 'Data ownership changed during startup')
        marker.update(previous=_binding(old), connected=True)
        package_notice.write(root / MARKER, marker)
        return old


def _prior(seed, data=None):
    """Prefer the selected profile's session. Never rank installations by date."""
    from . import first_start
    if data is None:
        data = plain(_profile() / ('Helene/data' if os.name == 'nt' else 'Helene'))
    control = data / 'memory/.control'
    if not data.is_dir():
        return None
    from . import session_exit, session_host

    def candidate(root):
        root = plain(root)
        if not (root / 'python-app.json').is_file() or not (root / 'helene.json').is_file():
            return None
        cfg = first_start.load(plain(root / 'helene.json'))
        tree = plain(root / cfg.get('tree', 'data'))
        if tree != data:
            # A server return keeps the original Stop home, but transfers
            # ownership to a new data directory beside it.
            former = package_notice.read(data / 'memory/.state/server-transfer.json')
            receipt = package_notice.read(tree / 'memory/.state/server-transfer.json')
            if not (former.get('phase') == 'returned-retired' and former.get('id')
                    and former['id'] == receipt.get('id')
                    and (receipt.get('returned') or {}).get('previous_data') == str(data)):
                raise NativeValueError('first_config_data', 'Previous-version settings point to different data')
        if cfg.get('setup_complete') is False and not first_start.agent_exists(tree):
            if (root / 'kit-birth.json').exists():
                raise NativeValueError('first_previous_owner', 'Previous data ownership is unconfirmed')
            return None
        return root

    owner = package_notice.read(control / 'desktop-session.json')
    if owner.get('format') == session_host.FORMAT and owner.get('program') and owner.get('tree') == str(data):
        root = candidate(owner['program'])
        if root:
            return root
    found = set()
    for path in control.glob('programme-exit-*.json'):
        item = package_notice.read(path)
        if (item.get('format') == session_exit.FORMAT and item.get('program')
                and session_exit.profile_path(item['program'], data) == path):
            found.add(candidate(item['program']))
    found.discard(None)
    # A cold profile transfer may omit the session. Limit any fallback to
    # receipted siblings selecting the same data. Never retire these folders.
    if not found and seed is not None:
        from types import SimpleNamespace
        folder = seed.parent
        if seed.name.casefold() == 'helene' and first_start.branded(folder.name):
            folder = folder.parent
        for sibling in folder.iterdir():
            if not first_start.branded(sibling.name) or first_start.linked(sibling) or not sibling.is_dir():
                continue
            for root in (sibling, sibling / 'Helene'):
                if (root != seed and first_start.ready(root, SimpleNamespace(data=data))
                        and (old := candidate(root))):
                    found.add(old)
    if len(found) > 1:
        raise NativeValueError('first_previous_owner', 'Previous data ownership is unconfirmed')
    return next(iter(found), None)


def _incomplete():
    return NativeValueError('first_archive_incomplete', 'Extract the complete archive into a new folder')


def _copy(seed, stage, meta):
    """The refreshed ZIP inventories every payload file; omit undeclared extras."""
    raw = plain(seed / INVENTORY).read_bytes()
    inventory = json.loads(raw)
    files = inventory['files']
    windows = meta['target'].startswith('windows-')
    entry = ('helene.exe' if windows else 'Helene.app/Contents/MacOS/Helene'
             if meta['target'].startswith('macos-') else 'helene')
    required = {'python-app.json', 'app/python_app.py', 'tree/agent.py', entry,
                'runtime/pythonw.exe' if windows else 'runtime/bin/python3'}
    if (inventory.get('format') != 'helene-python-program-files.v1'
            or inventory.get('version') != meta.get('version') or not required.issubset(files)):
        raise _incomplete()
    stage.mkdir(mode=0o700)
    directories = set()
    for name in files:
        relative = Path(name)
        if (relative.drive or relative.root or '..' in relative.parts or '\\' in name
                or ':' in name or (os.name == 'nt' and any(map(reserved, relative.parts)))):
            raise _incomplete()
        directories.update(relative.parents)
    for directory in sorted(directories, key=lambda p: len(p.parts)):
        if directory.parts:
            source = seed / directory
            if not source.is_dir() or source.is_symlink() or getattr(source, 'is_junction', lambda: False)():
                raise _incomplete()
            (stage / directory).mkdir(mode=0o700)

    def copy(name):
        source, target = seed / name, stage / name
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise _incomplete()
        digest = hashlib.sha256()
        with source.open('rb') as src, target.open('xb') as dst:
            while block := src.read(1024 * 1024):
                digest.update(block)
                dst.write(block)
        if digest.hexdigest() != files[name]:
            raise _incomplete()
        if os.name != 'nt':
            target.chmod(0o644 | (info.st_mode & 0o111))

    # Bounded batches; a launcher need not retain one future per runtime file.
    workers = min(8, os.cpu_count() or 1)
    names = list(files)
    def batch(index):
        for name in names[index::workers]:
            copy(name)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(batch, range(workers)))
    (stage / INVENTORY).write_bytes(raw)


def prepare(root):
    """Return the installation, never writing even a receipt to the extraction."""
    root = Path(root).resolve()
    if any(os.path.lexists(root / name) for name in (
            'helene.json', 'agents', 'portable-program.json', 'python-migration.json',
            'bootstrap-seed.json', '.helene', 'data-relocation.json', 'kit-birth.json',
            'agent-default.json', 'owner-stop.json', 'window-preferences.json')):
        return root
    meta = package_notice.read(root / 'python-app.json')
    if meta.get('portable_seed') != FORMAT or meta.get('delivery') != 'portable' or meta.get('server'):
        return root
    home = _home(root)
    # A direct extraction into the user's home can itself be named Helene.
    # Never advertise it as disposable if the default profile would be inside.
    from .portable_profile import peer_root
    primary = _profile().resolve() / ('Helene/data' if os.name == 'nt' else 'Helene')
    if any(path.is_relative_to(root) or root.is_relative_to(path)
           for path in (home, primary, peer_root(primary))):
        raise NativeValueError('first_separate_program', 'Extract the application into a separate folder')
    with _exclusive(home):
        active = _active(home)
        if active is not None:
            return active
        program = home / 'program'
        if not os.path.lexists(program):
            old = _prior(root)
            binding = _binding(old) if old else None
            stage = home / ('.copy-' + uuid.uuid4().hex)
            try:
                _copy(root, stage, meta)
                package_notice.write(stage / MARKER, {'format': FORMAT, 'id': uuid.uuid4().hex,
                                      'previous': binding})
                stage.rename(program)
            finally:
                if stage.exists():
                    shutil.rmtree(wide(stage))
        # A crash between rename and pointer publication left a complete copy.
        _publish(home, program, _record(program / MARKER))
        return program


def launch(root, arguments):
    """Native re-entry keeps Cocoa identity, private Qt paths and UI readiness."""
    root = Path(root)
    if sys.platform == 'win32':
        from . import bootstrap_ready
        # Rust waits for its Python child. An exec on Windows would retire that
        # child too early. Join the private bootstrap (not the whole session).
        bootstrap_ready.attach()
        status = subprocess.run([str(root / 'helene.exe'), *arguments], cwd=root).returncode
        bootstrap_ready.signal(failed=bool(status))
        return status
    if sys.platform == 'darwin':
        entry = root / 'Helene.app/Contents/MacOS/Helene'
    else:
        entry = root / 'helene'
        # The private wrapper supplies its own runtime closure. No dependency
        # on the old, potentially already discarded extraction may remain.
        if 'LD_LIBRARY_PATH' in os.environ:
            seed = Path(__file__).resolve().parents[2]
            paths = [item for item in os.environ['LD_LIBRARY_PATH'].split(':')
                     if not Path(item).is_relative_to(seed)]
            if paths:os.environ['LD_LIBRARY_PATH'] = ':'.join(paths)
            else:del os.environ['LD_LIBRARY_PATH']
    os.chdir(root)
    os.execv(str(entry), [str(entry), *arguments])


def bootstrap(root, arguments, *, interactive=False):
    """None means continue this entry; an integer is the final exit code."""
    if any(arg.split('=', 1)[0] in ('--panic', '--session-job') for arg in arguments):
        return None
    from . import desktop_layout
    if desktop_layout.portable(root):
        from .desktop_downloads import redirect
        result = redirect(root, arguments)
        if result is not None:
            return result
        if interactive:
            from . import desktop_status
            desktop_status.begin(arguments)
        legacy = desktop_layout.home().parent / '.praxis-desktop'
        if os.path.lexists(legacy) and arguments != ['--prepare-only']:
            from . import desktop_status
            with desktop_status.show('profile'):
                desktop_layout.prepare(root)
        else:
            desktop_layout.prepare(root)
        if arguments == ['--prepare-only']:
            from .bootstrap_ready import signal
            signal()
            return 0
        return None
    if any(arg.split('=', 1)[0] == '--migration' for arg in arguments):
        return None
    target = prepare(root)
    if target != root:
        return launch(target, arguments)
    if arguments == ['--prepare-only']:
        # Native unattended qualification must exercise both launchers without
        # creating an agent, starting a window or manufacturing UI readiness.
        if not managed(root) or _active(_home(root)) != root:
            raise _incomplete()
        from .bootstrap_ready import signal
        signal()
        return 0
    return None
