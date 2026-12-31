"""One-way exit for a 4.0 package delivered inside 3.10's private slot.

Only an identified package can publish. The private intent binds one newly
reserved wrapper and its child across the rename, not a preferred application:
normal launches never consult it. The *visible* entry owns migration/retirement.
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys

from . import desktop_layout, legacy_desktop as legacy, python_platform
from .config_transaction import transaction
from .first_start import Places, plain
from .phone_tunnel.platform_support import fsync_directory
from .private_files import write_private
from .windows_paths import Path

FORMAT = 'helene-desktop-download.v1'
RECEIPT = '.desktop-download.json'
PARTIAL = '.helene-partial'


def _downloads():
    if os.name == 'nt':
        return Places.current().downloads
    home = desktop_layout.home().parent
    if sys.platform.startswith('linux'):
        # Read the XDG assignment as data, never source a shell file.
        config = Path(os.environ.get('XDG_CONFIG_HOME') or home/'.config')
        if not config.is_absolute():
            config = home/'.config'
        try:
            text = (config/'user-dirs.dirs').read_text(encoding='utf-8')
        except FileNotFoundError:
            text = ''
        for line in text.splitlines():
            match = re.fullmatch(r'\s*XDG_DOWNLOAD_DIR\s*=\s*"((?:[^"\\]|\\.)*)"\s*(?:#.*)?', line)
            if match:
                value = re.sub(r'\\(.)', r'\1', match[1])
                if value.startswith('$HOME/'):
                    return home/value[6:].lstrip('/')
                if Path(value).is_absolute():
                    return Path(value)
    return home/'Downloads'


def _plan(program, home, overlay):
    """Use only stock names/bytes, plus the old updater's reviewed code delta."""
    base = home.parent/'.praxis-desktop'
    if not program.is_relative_to(base) or not desktop_layout.portable(program):
        raise ValueError('Not a hidden portable desktop package')
    python_platform.require_runtime(program)
    slot = legacy._slot(program, base)
    _, stocks = legacy._identify(slot)
    if program not in stocks:
        raise ValueError('Unconfirmed private desktop update')
    files = stocks[program]
    payload = {}
    for name, digest in files.items():
        top = name.partition('/')[0].casefold()
        if (top in {'.helene', '.praxis-desktop', '.git', 'data', 'desktop', 'profile', 'memory', 'downloads', 'logs',
                    'local_auth', 'workspace', 'code',
                    'auth.json', 'credentials.json', '.env', 'python-migration.json', 'bootstrap-seed.json',
                    'data-relocation.json', 'source-admission-state.json', legacy.INVENTORY}
                or top in legacy.LIVE or top in legacy.TREES or '\\' in name
                or (top.startswith('.env.') and top != '.env.example')):
            raise ValueError('Package inventory contains local state: ' + name)
        payload[name] = (program/name, digest)
    passport = plain(program/legacy.INVENTORY)
    raw = passport.read_bytes()
    inventory = json.loads(raw)
    version = inventory.get('version')
    if (inventory.get('files') != files or version not in legacy.BRIDGE_VERSIONS
            or version != legacy.load(plain(program/'python-app.json')).get('version')):
        raise ValueError('Hidden package inventory changed')
    payload[legacy.INVENTORY] = (passport, hashlib.sha256(raw).hexdigest())
    for name, change in (overlay or {}).items():
        if not name.startswith(('app/', 'tree/')) or '\\' in name:
            raise ValueError('Desktop update repair leaves the reviewed code surface')
        legacy._relative(name)
        if change is None:
            payload.pop(name, None)
        else:
            source, digest = change
            if not Path(source).is_absolute() or not re.fullmatch('[a-f0-9]{64}', digest):
                raise ValueError('Invalid desktop source repair')
            payload[name] = (plain(source), digest)
    required = {'app/python_app.py', 'tree/agent.py'}
    if os.name == 'nt':
        required.update(('helene.exe', 'runtime/pythonw.exe', 'app/windows_start.py'))
    else:
        required.update(('runtime/bin/python3', 'Helene.app/Contents/MacOS/Helene'
                         if sys.platform == 'darwin' else 'helene'))
    if not required <= payload.keys() or len({Path(p) for p in payload}) != len(payload):
        raise ValueError('Incomplete or ambiguous portable desktop package')
    for folder in {source.parent for source, _ in payload.values()}:
        plain(folder)
    hashes = {name: digest for name, (_, digest) in payload.items()}
    fingerprint = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    key = {'format': FORMAT, 'source_id': legacy._id(program), 'payload': fingerprint, 'version': version}
    return key, payload


def _wrapper(downloads, version, number):
    return downloads / ('Helene ' + version + ('' if number == 1 else f' ({number})'))


def _bound(intent, key, downloads):
    """A number alone never authorizes reuse of an existing Downloads folder."""
    number = intent.get('number')
    if intent.get('format') != FORMAT or type(number) is not int or number < 1:
        raise ValueError('Unknown desktop download receipt')
    # A 4.0.0 receipt predates the version field, but still binds exact bytes.
    if any(intent.get(k, '4.0.0' if k == 'version' else None) != v for k, v in key.items()):
        return None
    wrapper = plain(_wrapper(downloads, key['version'], number))
    if not wrapper.is_dir() or legacy._id(wrapper) != intent.get('wrapper_id'):
        return None
    final = plain(wrapper/'Helene')
    current = final if final.exists() else plain(wrapper/PARTIAL)
    if current.is_dir() and legacy._id(current) == intent.get('program_id'):
        return current
    return None


def _reserve(receipt, key, downloads):
    if receipt.exists():
        old = _bound(json.loads(receipt.read_bytes()), key, downloads)
        if old is not None:
            return old
    downloads.mkdir(mode=0o700, parents=True, exist_ok=True)
    number = 1
    while True:
        wrapper = _wrapper(downloads, key['version'], number)
        try:
            wrapper.mkdir(mode=0o700)
            break
        except FileExistsError:
            number += 1
    stage = wrapper/PARTIAL
    stage.mkdir(mode=0o700)
    intent = dict(key, number=number, wrapper_id=legacy._id(wrapper), program_id=legacy._id(stage))
    fsync_directory(wrapper)
    fsync_directory(downloads)
    write_private(receipt, json.dumps(intent).encode())
    return stage


def _regular(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & 0x400):
        raise ValueError('Linked or special desktop package file: ' + str(path))
    return info


def _copy(source, target, digest):
    """Only extend an exact prefix left by an interrupted unpublished copy."""
    info = _regular(source)
    with source.open('rb') as reader:
        if hashlib.file_digest(reader, 'sha256').hexdigest() != digest:
            raise ValueError('Desktop package changed: ' + str(source))
        reader.seek(0)
        resume = target.exists()
        if resume:
            _regular(target)
            with target.open('rb') as partial:
                while block := partial.read(1024 * 1024):
                    if reader.read(len(block)) != block:
                        raise ValueError('Partial desktop copy changed: ' + str(target))
        with target.open('ab' if resume else 'xb') as writer:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
    if os.name != 'nt':
        target.chmod(0o644 | (info.st_mode & 0o111))


def _transfer(folder, payload, *, copying):
    parents = {Path(name).parent for name in payload}
    for parent in parents:
        directory = plain(folder/parent)
        if copying:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def transfer(name):
        source, digest = payload[name]
        target = folder/name
        if copying:
            _copy(source, target, digest)
        else:
            _regular(source)
            legacy._require(source, digest)
        mode = _regular(target).st_mode
        if os.name != 'nt' and (mode & 0o777) != (0o644 | (source.stat().st_mode & 0o111)):
            raise ValueError('Desktop executable permissions differ')
        legacy._require(target, digest)

    legacy._batches(payload, transfer)
    actual = {p.relative_to(folder).as_posix() for p in legacy._files(folder, device=folder.stat().st_dev)}
    if actual != payload.keys():
        raise ValueError('Unexpected files in the portable application copy')
    if os.name != 'nt':
        if copying:
            for path in sorted({p for parent in parents for p in (parent, *parent.parents)},
                               key=lambda p: -len(p.parts)):
                fsync_directory(folder/path)
        entry = 'Helene.app/Contents/MacOS/Helene' if sys.platform == 'darwin' else 'helene'
        if not all(os.access(folder/name, os.X_OK) for name in (entry, 'runtime/bin/python3')):
            raise ValueError('The desktop launcher or runtime is not executable')


def publish(program, *, overlay=None, stopped=None):
    """Return the finished absolute visible root. Never import or delete here."""
    home, program = plain(desktop_layout.home()), plain(program)
    with transaction(home/'desktop-first-open', timeout_sec=240):
        key, payload = _plan(program, home, overlay)
        downloads = plain(_downloads())
        if any(downloads.is_relative_to(p) for p in (home, home.parent/'.praxis-desktop')):
            raise ValueError('Keep Downloads outside the desktop profile and previous installation')
        receipt = plain(home/RECEIPT)
        folder = _reserve(receipt, key, downloads)
        copying = folder.name == PARTIAL
        _transfer(folder, payload, copying=copying)
        intent = json.loads(receipt.read_bytes())
        if _bound(intent, key, downloads) != folder:
            raise ValueError('Desktop publication folder changed')
        if copying and os.name == 'nt':
            from .program_state import tidy_program
            tidy_program(folder)
        if stopped and stopped():
            raise InterruptedError('Owner stopped before desktop publication')
        if copying:
            final = folder.parent/'Helene'
            if os.path.lexists(final):
                raise FileExistsError(final)
            folder.rename(final)
            fsync_directory(final.parent)
            if _bound(intent, key, downloads) != final:
                raise ValueError('Desktop publication identity changed')
            return final
        return folder


def verify(program, destination, *, overlay=None):
    """Recheck an exact publication before handoff; do not make a new copy."""
    home, program = plain(desktop_layout.home()), plain(program)
    key, payload = _plan(program, home, overlay)
    intent = json.loads(plain(home/RECEIPT).read_bytes())
    destination = plain(destination)
    if destination.name != 'Helene' or _bound(intent, key, plain(_downloads())) != destination:
        raise ValueError('Unconfirmed desktop download destination')
    _transfer(destination, payload, copying=False)


def redirect(program, arguments):
    """None: normal visible launch. Otherwise hand off to the native entry."""
    program = plain(program)
    home = plain(desktop_layout.home())
    base = home.parent/'.praxis-desktop'
    if program.name == PARTIAL:
        raise ValueError('The desktop copy is not ready; restart the original update')
    if not program.is_relative_to(base):
        return None
    pending = plain(home/'desktop'/legacy.PENDING)
    if pending.is_file():
        # A partial retirement no longer has a trusted hidden package. Offer
        # the bound visible path as a hint only; never execute from a receipt.
        from .package_notice import read
        target = read(pending).get('visible') or 'a complete desktop extraction'
        raise ValueError('Continue the interrupted desktop transfer from ' + str(target))
    if any(arg.split('=', 1)[0] == '--migration' for arg in arguments):
        raise ValueError('An update handoff must be completed by its original updater')
    status = nullcontext()
    if arguments != ['--prepare-only']:
        from . import desktop_status
        status = desktop_status.show('downloads')
    with status:
        overlay = None
        if plain(program/'.helene/source-choice.json').is_file():
            from . import portable_update_bridge
            overlay = portable_update_bridge.overlay(program)
        target = publish(program, overlay=overlay)
    os.environ.pop('HELENE_SOURCE_UPDATE_RUNTIME', None)
    if os.name != 'nt':
        from .portable_seed import launch
        if 'LD_LIBRARY_PATH' in os.environ:
            paths = [p for p in os.environ.pop('LD_LIBRARY_PATH').split(':')
                     if p and not Path(p).is_relative_to(base)]
            if paths:
                os.environ['LD_LIBRARY_PATH'] = ':'.join(paths)
        return launch(target, arguments)  # exec: no remaining hidden interpreter
    from . import bootstrap_ready
    from .update_process import python_launch
    # The visible Rust launcher owns its own readiness/failure event. A join
    # here would deadlock import against both still-loaded hidden executables.
    bootstrap_ready.attach()
    # Keep user arguments intact; only the launcher path and cwd are ours.
    command, cwd = python_launch([str(target/'helene.exe')], target)
    # Win32 also limits the image name parsed from the command line when
    # lpApplicationName is null, even if it has an extended-length prefix.
    subprocess.Popen([*command, *arguments], executable=command[0], cwd=cwd)
    bootstrap_ready.signal()  # acknowledge the handoff only, then exit immediately
    return 0
