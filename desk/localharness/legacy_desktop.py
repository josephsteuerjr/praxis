"""One-way exit from the private 3.10 desktop, never an installer.

The caller holds the 4.x first-open transaction.  Admit only this target's
receipted 3.10 generation. Publish the entire *state* directory with one
rename, before unlinking anything. A pending receipt inside that directory
binds every remaining source entry and retained byte across interruptions.
No recursive delete of a former installation, and no execution from it.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time

from . import migration_lifecycle, python_platform
from .config_transaction import transaction
from .essential_backup import load
from .first_start import plain
from .phone_tunnel.platform_support import (
    PlatformSupportError, acquire_file_lock, fsync_directory, release_file_lock,
)
from .private_files import protect_private_temp, write_private
from .windows_paths import Path, reserved, wide

SEED = 'helene-desktop-seed.v1'
FORMAT = 'helene-desktop-import.v1'
RECORD = '.helene/legacy-3.10'
PENDING = RECORD + '/pending.json'
INVENTORY = 'python-package-files.json'
MARKER = '.helene/seed.json'
# Only generations qualified for this one-way bridge can be retired. Apply
# the same list to named releases, active pointers and interrupted renames.
BRIDGE_VERSIONS = ('4.0.0', '4.0.1', '4.0.2', '4.0.3', '4.0.4')
LIVE = {'helene.json', 'agent-default.json', 'window-preferences.json', 'owner-stop.json',
        'kit-birth.json', 'kit-birth.json.claim', 'soul-seed.md', 'portable-program.json',
        '.helene-component-pins.json', '.helene/first-start.json',
        'server-install.json', 'helene.json.server-transfer.json'}
TREES = ('agents', 'agents-attic', 'skills-seed', 'backups', '.helene/settings-backups',
         '.helene/webview', '.webview')


def _id(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _relative(name):
    p = Path(name)
    if (not p.parts or p.anchor or '..' in p.parts or p.as_posix() != name
            or (os.name == 'nt' and any(map(reserved, p.parts)))):
        raise ValueError('Unsafe legacy desktop file name')
    return p


def _require(path, expected):
    if _digest(path) != expected:
        raise ValueError('Legacy desktop file changed; migration stopped: ' + str(path))


def _files(folder, *, device):
    """Never skip unreadable entries or follow directory aliases."""
    for child in folder.iterdir():
        info = child.lstat()
        if (info.st_dev != device or getattr(info, 'st_file_attributes', 0) & 0x400
                or (os.name == 'nt' and reserved(child.name))):
            raise ValueError('Linked or unsafe legacy desktop entry: ' + str(child))
        if stat.S_ISDIR(info.st_mode):
            yield from _files(child, device=device)
        elif stat.S_ISREG(info.st_mode):
            yield child
        else:
            raise ValueError('Special legacy desktop entry: ' + str(child))


def _slot(program, base):
    target = python_platform.target(program)
    flavor = python_platform.distribution(program)
    return plain(base / (target + ('-' + flavor if flavor else '')))


def _wrapper_version(name):
    from .program_state import _WRAPPER
    match = _WRAPPER.fullmatch(name)
    return match[1] if match else None


def _generation(slot, name):
    if name != 'program' and not (isinstance(name, str) and name.endswith('/Helene')
            and _wrapper_version(name.removesuffix('/Helene')) in ('3.10.0', *BRIDGE_VERSIONS)):
        raise ValueError('Unknown legacy desktop generation')
    return plain(slot / name)


def _stock(root, slot, version):
    meta = load(plain(root / 'python-app.json'))
    passport = load(plain(root / INVENTORY))
    files = passport.get('files')
    wrapper = _wrapper_version(root.parent.name)
    if (version not in ('3.10.0', *BRIDGE_VERSIONS) or meta.get('format') != 'helene-python-app.v1' or meta.get('server')
            or (wrapper is not None and wrapper != version)
            or meta.get('delivery') != 'portable' or meta.get('version') != version
            or _slot(root, slot.parent) != slot
            or (version == '3.10.0' and meta.get('portable_seed') != SEED)
            or (version in BRIDGE_VERSIONS and meta.get('desktop_profile') != 'helene-desktop-profile.v1')
            or passport.get('format') != 'helene-python-program-files.v1'
            or passport.get('version') != version or not isinstance(files, dict)
            or not {'python-app.json', 'tree/agent.py', 'app/python_app.py'} <= files.keys()):
        raise ValueError('Unknown desktop installation or package inventory: ' + str(root))
    for name, digest in files.items():
        _relative(name)
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('Malformed desktop package inventory')
    _require(root / 'python-app.json', files['python-app.json'])
    return files


def _unbound_move(old, stage, job):
    """The 3.10 pre-rename checkpoint binds the wrapper and the child."""
    from . import program_state
    move=job.get('release_move') or {}
    if not move:return job.get('staging')==str(stage)
    if job.get('source_mode')!='clean':return False
    identity=job['id']
    scratch=plain(program_state.staging(old,identity,folder_switch=True))
    proof=move.get('binding') or {}
    if not isinstance(proof.get('stage'),str):return False
    wrapper=plain(proof['stage'])
    version=_wrapper_version(wrapper.name)
    if (job.get('staging')!=str(scratch) or stage not in (scratch,wrapper)
            or wrapper.parent!=program_state._release_parent(old) or not wrapper.is_dir()
            or version not in BRIDGE_VERSIONS
            or not move.get('scratch_id')):return False
    source,target=plain(scratch/'Helene'),plain(wrapper/'Helene')
    if source.is_dir()==target.is_dir():return False
    if scratch.exists() and _id(scratch)!=move['scratch_id']:return False
    child=source if source.is_dir() else target
    return (load(plain(child/'python-app.json')).get('version')==version
            and proof==program_state._binding(old,wrapper,identity,source=child))


def _interrupted_stage(old, stage, sender):
    """An interrupted 3.10 unpack is evidence, never an installable package.

    Before the incoming helper runs, an unfinished temporary wrapper has
    no release binding. Only an exact, inactive, owner-admitted job may
    explain it. No inventory exemptions: retain every byte of this folder.
    """
    from . import desktop_update_request as jobs, desktop_layout
    from .portable_profile import desktop_tree
    from .app_migration import discover
    match = re.fullmatch(r'(?:Helene|\.helene)-update-([0-9a-f]{32})', stage.name)
    if not plain(stage).is_dir():return False
    for row in discover(old)['agents']:
        tree = desktop_tree(desktop_layout.home()/'desktop', row['tree'],
                            peer=row['relative']!='helene.json', legacy=True)
        target = plain(jobs.path(tree))
        if not target.is_file():continue
        with transaction(target, timeout_sec=0):
            current=load(target)
            history=plain(target.parent/'desktop-update-jobs')
            candidates=[target]
            if match:
                candidates.append(history/(match[1]+'.json'))
            elif history.is_dir():
                # Named wrappers do not encode an operation ID. Only a
                # matching durable release_move may account for one.
                candidates.extend(p for p in history.iterdir() if re.fullmatch('[0-9a-f]{32}\\.json',p.name))
            for path in candidates:
                if not plain(path).is_file():continue
                value=current if path==target else load(path)
                identity=value.get('id','')
                if (not re.fullmatch('[0-9a-f]{32}',identity) or (match and match[1]!=identity)
                        or (path!=target and (identity!=path.stem or current.get('id')==identity))
                        or (not match and not value.get('release_move'))
                        or value.get('format')!='helene-desktop-update-request.v2'
                        or value.get('from_version')!='3.10.0' or value.get('program')!=str(old)
                        or value.get('tree')!=str(tree) or not value.get('confirmed_by')
                        or not value.get('execution_owner') or value.get('helper')
                        or value.get('source_mode') not in ('clean','preserve')
                        or value.get('phase') not in ('unpacking','staged','preparing','superseded')
                        or not _unbound_move(old,stage,value)):continue
                # A cancelled preserve and the next update click can share
                # the same live sender. Ignore that exact generation only
                # during bridge admission, never during physical retirement.
                live=None
                if (sender and path!=target and value.get('state')=='cancelled'
                        and sender.job==target and sender.job_id==current.get('id')
                        and current.get('program')==str(old) and current.get('tree')==str(tree)
                        and current.get('state')=='running' and current.get('source_mode') in ('clean','preserve')
                        and (current.get('execution_owner') or {}).get('pid')==sender.pid):
                    live=current['execution_owner']
                if (jobs._legacy_observation(value,tree,sender=live)
                        and load(path)==value and load(target)==current):return True
    return False


def _identify(slot, *, sender=None):
    """Return the active root and package hashes for all admitted roots, deepest first."""
    slot = plain(slot)
    pointer = plain(slot / 'active.json')
    # A first-copy crash can leave a completed, marked program before active.json.
    active = load(pointer) if pointer.exists() else None
    old = _generation(slot, active.get('program', '') if active is not None else 'program')
    marker = load(plain(old / MARKER))
    if (marker.get('format') != SEED or not isinstance(marker.get('id'), str)
            or not re.fullmatch('[0-9a-f]{32}', marker['id'])
            or (active is not None and (active.get('format') != SEED or active.get('id') != marker['id']))):
        raise ValueError('The former desktop generation is not confirmed')
    version = load(plain(old / 'python-app.json')).get('version')
    if not active and version != '3.10.0':
        raise ValueError('The private updater did not confirm the new generation')
    stock = {old: _stock(old, slot, version)}
    siblings = list(slot.iterdir())
    updates = plain(old / '.helene/updates')
    if updates.is_dir():
        siblings.extend(p for p in updates.iterdir() if p.name.startswith('.helene-update-'))
    for item in siblings:
        if item.name in ('active.json', 'seed.lock') or old.is_relative_to(item):
            continue
        if item.is_file() and item.name.startswith(('.helene-install-', '.helene-update-', 'update-job-ref-')):
            continue  # Retain this legacy job record as non-shipping state.
        if item.name == 'program' and version in BRIDGE_VERSIONS:
            previous = plain(item)
            binding = load(plain(old / '.helene/portable-stage/binding.json'))
            if (binding.get('format') != 'helene-release-stage.v1' or binding.get('old') != str(previous)
                    or binding.get('stage') != str(old.parent) or binding.get('wrapper_id') != _id(old.parent)
                    or binding.get('program_id') != _id(old)
                    or load(plain(previous / MARKER)).get('format') != SEED):
                raise ValueError('Unconfirmed previous generation beside the active desktop')
            stock[previous] = _stock(previous, slot, '3.10.0')
            continue
        # A 3.10 update can leave an unselected sibling after the new helper
        # publishes to Downloads. Its settings must never become the roster.
        if (_wrapper_version(item.name) not in BRIDGE_VERSIONS
                and not re.fullmatch(r'(?:Helene|\.helene)-update-[\w.-]+', item.name)):
            raise ValueError('Unrecognized desktop contents; keep this folder: ' + str(item))
        other = plain(item / 'Helene')
        path = plain(other / '.helene/portable-stage/binding.json')
        if version=='3.10.0' and not path.exists() and _interrupted_stage(old,item,sender):
            continue  # Exclude from stock: never publish or discard any byte.
        binding = load(path)
        if (binding.get('format') != 'helene-release-stage.v1' or binding.get('old') != str(old)
                or binding.get('stage') != str(item) or binding.get('wrapper_id') != _id(item)
                or binding.get('program_id') != _id(other)):
            raise ValueError('Unconfirmed desktop update folder: ' + str(item))
        incoming = load(plain(other/'python-app.json')).get('version')
        if incoming not in BRIDGE_VERSIONS:
            raise ValueError('Unknown desktop update version')
        stock[other] = _stock(other, slot, incoming)
    # A rejected preserve stage may be inside the active generation.
    return old, dict(sorted(stock.items(), key=lambda pair: -len(pair[0].parts)))


@contextmanager
def _lock(path):
    path = plain(path)
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 1):
        raise ValueError('Unknown legacy lock file: ' + str(path))
    try:
        fd = acquire_file_lock(path, timeout_sec=0)
    except PlatformSupportError as exc:
        raise ValueError('Close the previous Hélène and retry the import') from exc
    try:
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise ValueError('Legacy desktop lock changed')
        os.lseek(fd, 0, os.SEEK_SET)
        if os.read(fd, 2) not in (b'', b'\0'):
            raise ValueError('Unexpected contents in the former lock file')
        yield
    finally:
        release_file_lock(fd)


def _remove_lock(path):
    if plain(path).read_bytes() not in (b'', b'\0'):
        raise ValueError('Unexpected contents in the former lock file')
    path.unlink()


def _profiles(old, slot, desktop, files, stack):
    from .portable_profile import desktop_tree
    configs = {p for p in files if p == old/'helene.json' or
               (p.name == 'helene.json' and p.parent.parent == old/'agents')}
    if old/'helene.json' not in configs and (configs or old/'portable-program.json' in files):
        raise ValueError('The former desktop is missing its primary configuration')
    for path in sorted(configs | {old/'helene.json', old/'window-preferences.json', old/'portable-program.json'}):
        stack.enter_context(transaction(path, timeout_sec=0))
    edits, trees, assets, transfers = {}, set(), set(), {}
    marker = old/'portable-program.json'
    previous = load(marker) if marker in files else {}
    if marker in files and (previous.get('format') != 'helene-portable-program.v1'
                            or not isinstance(previous.get('profiles'), dict) or previous.get('moving')):
        raise ValueError('Unfinished or unknown legacy profile binding')
    for config in sorted(configs):
        value = load(config)
        tree = desktop_tree(desktop, plain(config.parent / (value.get('tree') or 'data')),
                            peer=config.parent != old, legacy=True)
        if value.get('mode') != 'remote' and not tree.is_dir():
            raise ValueError('Reconnect the previous data folder before updating: ' + str(tree))
        prior = previous.get('profiles', {}).get(config.relative_to(old).as_posix())
        if prior and load(plain(tree/'memory/.control/profile-identity.json')).get('id') != prior['id']:
            raise ValueError('Legacy profile identity changed')
        key = hashlib.sha256(str(config).encode()).hexdigest()[:20]
        legacy = config.with_name('.server-transfer-' + key + '.json')
        adjacent = config.with_name('helene.json.server-transfer.json')
        if legacy in files and adjacent not in files:
            transfers[legacy] = adjacent.relative_to(old).as_posix()
        trees.add(str(tree))
        original = json.dumps(value)
        value['tree'] = str(tree)
        for section, key in (('backup', 'dir'), ('voice', 'tts_reference')):
            block = value.get(section)
            if not isinstance(block, dict) or not block.get(key):
                continue
            path = Path(block[key]).expanduser()
            if key == 'tts_reference' and not path.is_absolute() and (tree / path).is_file():
                continue
            source = plain(config.parent / path)
            if source.is_relative_to(old):
                name = source.relative_to(old).as_posix()
                if key == 'dir' and name != 'backups' and not name.startswith('backups/'):
                    if source.exists() and any(p.is_relative_to(source) for p in files):
                        raise ValueError('Separate custom in-program backups before migration: ' + str(source))
                    block.pop(key)
                else:
                    if key == 'tts_reference' and not source.exists() and not path.is_absolute():
                        continue
                    assets.add(source)
                    block[key] = str(desktop / _destination(name))
            elif source.is_relative_to(slot.parent):
                raise ValueError('Asset belongs to another desktop generation')
            elif not path.is_absolute() and key == 'dir':
                block[key] = str(source)
        if json.dumps(value) != original:
            edits[config] = (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode()
    return edits, sorted(trees), assets, transfers


def _quiescent(slot):
    # The 3.10 native entry, bundled interpreter and update helpers all live
    # below the slot. Do not query unrelated command lines or stop processes.
    import psutil
    # On Windows the Downloads child can win the race with its redirector's
    # exit. Waiting on the old bootstrap is bounded; never kill another owner.
    deadline = time.monotonic() + 20
    while any(p.info['exe'] and Path(p.info['exe']).is_relative_to(slot)
              for p in psutil.process_iter(['exe'])):
        if time.monotonic() >= deadline:
            raise ValueError('Exit the previous Hélène and its updater before importing')
        time.sleep(.15)


def _idle(slot, trees, stack, program, desktop, *, primary=None):
    from .boot import dead_local_owner, tree_lock_path
    from .profile_move import check_peer_move
    _quiescent(slot)
    for path in trees:
        tree = plain(path)
        control = tree/'memory/.control'
        stack.enter_context(transaction(control/'desktop-session-launch', timeout_sec=0))
        heartbeat = plain(tree_lock_path(tree))
        if heartbeat.exists() and not dead_local_owner(heartbeat):
            raise ValueError('The previous agent still owns this profile')
        session = plain(control/'desktop-session.json')
        if session.is_file():
            from .session_host import process_state
            if process_state(load(session)) not in ('absent', 'changed'):
                raise ValueError('Close the previous Hélène before importing its desktop')
        service = 'forks.service.lock' if os.name == 'nt' else 'forks.service'
        for relative in ('.desktop-owner.lock', 'memory/.control/desktop-session.lock',
                         'memory/.state/server-transfer.lock', 'memory/.state/' + service):
            if not migration_lifecycle.owner_lease_available(plain(tree / relative)):
                raise ValueError('The previous profile is still in use')
        from . import desktop_update_request as jobs
        # desktop_prior supplies the *verified old programme* instead of a
        # private generation slot. Reconcile it before copying/moving peers.
        ordinary = slot if primary is not None else None
        jobs.supersede_inactive_legacy(tree, ordinary_program=ordinary, primary=primary)
        if ordinary:
            prior = jobs.status(tree)
            if prior.get('program') == str(ordinary) and prior.get('state') in jobs.ACTIVE:
                raise ValueError('Close the previous updater and finish its pending work before importing')
        check_peer_move(program, desktop, tree)


def _destination(name):
    if name in LIVE or name in TREES or name.startswith(tuple(folder + '/' for folder in TREES)):
        return name
    return RECORD + '/files/' + name


def _copy(source, target):
    """Staging is unpublished. Stream even large, unrecognized owner files."""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with target.open('xb'):
        pass
    protect_private_temp(wide(target))
    with source.open('rb') as reader, target.open('r+b') as writer:
        shutil.copyfileobj(reader, writer, length=1024 * 1024)
        writer.flush()
        os.fsync(writer.fileno())


def _batches(files, operation):
    # A full pair of packaged runtimes has many thousands of tiny files.
    # Bound concurrent opens and avoid one pending Future per file.
    names = list(files)
    workers = min(8, os.cpu_count() or 1)
    def run(index):
        for path in names[index::workers]:
            operation(path)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(run, range(workers)))


def _save(stage, old, slot, stock, files, edits, trees, assets, transfers, program):
    saved, modes, source = {}, {}, {}
    def measure(path):
        source[path.relative_to(slot).as_posix()] = _digest(path)
    _batches(files, measure)
    for path in files:
        rel = path.relative_to(slot).as_posix()
        digest = source[rel]
        owner = next((p for p in stock if path.is_relative_to(p)), None)
        name = path.relative_to(owner).as_posix() if owner else rel
        dest = _destination(name) if owner == old else RECORD + '/other/' + rel
        # Never let a package list turn settings into throw-away code.
        if (owner and stock[owner].get(name) == digest and path not in assets and path not in transfers
                and name != INVENTORY and _destination(name) != name):
            continue
        if path in transfers:
            dest = transfers[path]
        if path in edits:
            write_private(stage/dest, edits[path])
            saved[dest] = hashlib.sha256(edits[path]).hexdigest()
            dest = RECORD + '/originals/' + name
        _copy(path, stage/dest)
        saved[dest] = digest
        modes[dest] = stat.S_IMODE(path.stat().st_mode)
    deleted = sorted(name for name in stock[old] if old/name not in files)
    receipt = {'format': FORMAT, 'base_id': _id(slot.parent), 'slot_id': _id(slot),
               'slot': slot.name, 'program': old.relative_to(slot).as_posix(), 'program_id': _id(old),
               'source': source, 'saved': saved, 'modes': modes, 'deleted': deleted, 'trees': trees,
               'visible': str(program)}
    write_private(stage/PENDING, json.dumps(receipt, sort_keys=True).encode())
    for folder, _, _ in os.walk(wide(stage), topdown=False):
        fsync_directory(Path(folder))
    return receipt


def _verify(desktop, receipt):
    for name, digest in receipt['saved'].items():
        _require(plain(desktop / _relative(name)), digest)


def _retire(slot, old, files, receipt):
    # Break the old launcher's marker first. A crash must not revive an old
    # owner with a half-deleted configuration. No new or changed file is swept.
    def remove(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('Former desktop entry changed type: ' + str(path))
        _require(path, receipt['source'][path.relative_to(slot).as_posix()])
        if not os.path.samestat(info, path.lstat()):
            raise ValueError('Former desktop entry was replaced: ' + str(path))
        try:
            path.unlink()
        except PermissionError:
            from .data_files import unlink_regular
            unlink_regular(path)
    marker = old / MARKER
    if marker in files:
        remove(marker)
    _batches(files - {marker}, remove)


def _import_locked(slot, desktop, program, stopped):
    pending = plain(desktop/PENDING)
    resume = pending.is_file()
    if resume:
        receipt = load(pending)
        if (receipt.get('format') != FORMAT or receipt.get('slot') != slot.name
                or receipt.get('slot_id') != _id(slot) or receipt.get('base_id') != _id(slot.parent)):
            raise ValueError('The former desktop was replaced during import')
        old = _generation(slot, receipt['program'])
        if old.exists() and receipt['program_id'] != _id(old):
            raise ValueError('The former installation directory was replaced')
    else:
        if desktop.exists():
            raise ValueError('Both old and new desktop state exist; resolve the conflict before importing')
        old, stock = _identify(slot)
    roster = old/'.agent-default.lock'
    with ExitStack() as stack:
        if old.exists():
            stack.enter_context(_lock(roster))
        files = set(_files(slot, device=slot.stat().st_dev)) - {slot/'seed.lock', roster}
        if resume:
            _idle(slot, receipt['trees'], stack, program, desktop)
            _verify(desktop, receipt)
            for path in files:
                if path.relative_to(slot).as_posix() not in receipt['source']:
                    raise ValueError('New files appeared during desktop retirement')
        else:
            previous = slot/'program'
            if old != previous and previous in stock:
                for path in files:
                    if path.is_relative_to(previous):
                        name = path.relative_to(previous).as_posix()
                        if (name in ('helene.json', 'owner-stop.json') or re.fullmatch(
                                r'agents/[^/]+/helene\.json', name)) and old/name not in files:
                            raise ValueError('The new desktop is missing part of the former roster')
            edits, trees, assets, transfers = _profiles(old, slot, desktop, files, stack)
            _idle(slot, trees, stack, program, desktop)
            # On POSIX the primary agent may still own ~/Helene as a git
            # worktree. Even an interrupted stage must be excluded from it.
            scratch = plain(desktop.parent/'agents')
            scratch.mkdir(mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.desktop-import-', dir=scratch) as temp:
                stage = Path(temp)/'desktop'
                stage.mkdir(mode=0o700)
                receipt = _save(stage, old, slot, stock, files, edits, trees, assets, transfers, program)
                _verify(stage, receipt)
                if (load(stage/PENDING) != receipt or _identify(slot) != (old, stock)
                        or set(_files(slot, device=slot.stat().st_dev)) != files | {slot/'seed.lock', roster}):
                    raise ValueError('The former installation changed during desktop import')
                _quiescent(slot)
                if desktop.exists():
                    raise ValueError('Desktop state appeared during migration')
                if stopped is not None and stopped():
                    raise InterruptedError('Desktop migration stopped before publication')
                stage.rename(desktop)
                fsync_directory(desktop.parent)
                _verify(desktop, receipt)
        if stopped is not None and stopped():
            raise InterruptedError('Desktop migration stopped before retirement')
        from . import desktop_status
        desktop_status.cleanup()
        _retire(slot, old, files, receipt)
    if roster.exists():
        _remove_lock(roster)
    for here, directories, _ in os.walk(wide(slot), topdown=False):
        for name in directories:
            (Path(here)/name).rmdir()


def migrate(program, home, *, stopped=None):
    """Return False if absent, True on retirement; any exception stops launch."""
    home = plain(home)
    base, desktop = plain(home.parent/'.praxis-desktop'), plain(home/'desktop')
    pending = plain(desktop/PENDING)
    if not base.exists() and not pending.exists():
        return False
    program = plain(program)
    if program.is_relative_to(base) or base.is_relative_to(program):
        raise ValueError('Launch a fresh extraction outside the previous desktop')
    slot = _slot(program, base)
    if base.exists():
        if not base.is_dir() or any(p != slot for p in base.iterdir()):
            raise ValueError('Ambiguous former desktop folder: ' + str(base))
        retiring = slot.exists()
        if retiring:
            if not slot.is_dir():
                raise ValueError('Unknown legacy desktop target')
            with _lock(slot/'seed.lock'):
                _import_locked(slot, desktop, program, stopped)
            _remove_lock(slot/'seed.lock')
            slot.rmdir()
        elif not pending.exists() or load(pending).get('base_id') != _id(base):
            raise ValueError('Unknown former desktop directory: ' + str(base))
        base.rmdir()
        fsync_directory(base.parent)
        if retiring:
            from . import desktop_status
            desktop_status.cleaned()
    receipt = load(pending)
    if receipt.get('format') != FORMAT or receipt.get('slot') != slot.name:
        raise ValueError('Unknown desktop import receipt')
    _verify(desktop, receipt)
    receipt.pop('source')  # hashes of stock files only matter until deletion
    write_private(pending.with_name('receipt.json'), json.dumps(receipt, sort_keys=True).encode())
    pending.unlink()
    fsync_directory(pending.parent)
    return True
