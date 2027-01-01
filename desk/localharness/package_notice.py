"""A package upgrade has no installer trial, but the agent must still learn it."""
import hashlib
import json
import os
import re
if __package__:
    from .windows_paths import Path, wide
else:
    from windows_paths import Path, wide
import time
import tempfile

def read(path):
    try:
        value=json.loads(Path(path).read_text(encoding='utf-8-sig'))
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError): return {}

def replace_with_retry(source, target):
    """Wait briefly for Windows readers that omit FILE_SHARE_DELETE.

    Keep the old file intact until the one atomic replacement succeeds. A
    permanent permission denial remains an error; no chmod/delete fallback.
    """
    deadline = time.monotonic() + 2.5
    delay = .01
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError as error:
            remaining = deadline - time.monotonic()
            if getattr(error, 'winerror', None) not in (5, 32, 33) or remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, .05)


def write(path,value):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    hidden=False
    if os.name=='nt' and path.exists():
        import ctypes
        flags=ctypes.windll.kernel32.GetFileAttributesW(wide(path))
        hidden=flags!=-1 and bool(flags&2)
    fd, name = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as target:
            json.dump(value, target, ensure_ascii=False, indent=2); target.write('\n')
            target.flush(); os.fsync(target.fileno())
        replace_with_retry(name, path)
        if hidden:
            from .program_state import hidden as retain_hidden
            retain_hidden(path)
    finally:
        Path(name).unlink(missing_ok=True)

def version(value):
    text = value.strip() if isinstance(value, str) else ''
    return text if re.fullmatch(r'\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?', text) else ''

def clean_handoff(program, note, current):
    """Match the durable completed relocation, not a window ACK or folder name."""
    from localharness.desktop_layout import state
    receipt = read(state(program)/'.helene/first-start.json')
    binding = receipt.get('clean_handoff')
    stat = program.stat()
    return (bool(current) and receipt.get('clean_version') == current
            and receipt.get('clean_directory_identity') == [stat.st_dev, stat.st_ino]
            and receipt.get('format') == 'helene-first-start.v1' and receipt.get('state') == 'completed'
            and isinstance(binding, dict) and binding.get('format') == 'helene-clean-switch.v1'
            and note.get('clean_switch') == binding['format'] and note.get('source_policy') == 'clean'
            and binding.get('new') == note.get('new_root') == str(program.resolve())
            and binding.get('old') == note.get('old_root') and binding.get('old') != binding.get('new')
            and all(note.get(key) and binding.get(key) == note[key] for key in
                    ('id', 'old_directory_identity', 'data_paths', 'old_data_paths')))


def _predecessor(tree, program, scope, current):
    """A folder switch is not a profile import. Wait out the rollback window.

    The incoming runner starts *before* the updater has accepted its launch.
    Both 3.7.0 switchers and in-place updates leave the same local receipt.
    Only its selected profile and precisely that former installation can cross
    the scope boundary; no paths from the receipt need to be opened.
    """
    from localharness.program_state import operation_root
    path = operation_root(program,create=False)/'python-migration.json'
    if not path.is_file():
        return scope
    note = read(path)
    if not note:
        return None
    if (note.get('format') != 'helene-python-migration.v1'
            or note.get('new_root') != str(program.resolve())
            or str(Path(tree).resolve()) not in (note.get('data_paths') or [])
            or not (note.get('normal_python_update') or note.get('update_source'))):
        return scope
    if not note.get('startup_proof'):
        return None
    if note.get('state') not in ('completed', 'retirement_incomplete'):
        if not (note.get('state') in ('new_app_started', 'retiring_old')
                and note.get('cleanup_committed') == note.get('id') and note.get('cleanup_errors')
                and clean_handoff(program, note, current)):
            return None
    return hashlib.sha256(str(note.get('old_root') or '').encode()).hexdigest()

PRIOR_PACKAGE = '.helene/previous-package.json'
PRIOR_FORMAT = 'helene-prior-package.v1'


def _imported_tree(desktop, tree, trees):
    # Binding the newly published roster can still relocate an external
    # peer or a returned POSIX primary. Derive only names; never open a path
    # supplied by an import receipt.
    from localharness.profile_move import peer_destination, return_destination
    if not isinstance(trees, list):
        return False
    selected = Path(tree).resolve()
    for raw in trees:
        if not isinstance(raw, str) or not Path(raw).is_absolute():
            continue
        target = Path(raw)
        if peer := peer_destination(desktop, target):
            target = peer / 'data'
        elif returned := return_destination(desktop, target):
            target = returned / 'roots/data'
        if selected == target:
            return True
    return False


def _imported_scope(tree, program, previous):
    # A clean ZIP can adopt an ordinary desktop or the private 3.10 slot
    # without going through the old updater. Require the exact import.
    from localharness import desktop_layout
    if not version(previous.get('version')) or not desktop_layout.portable(program):
        return False
    from localharness.legacy_desktop import FORMAT, RECORD
    desktop = desktop_layout.state(program)
    prior = read(desktop / PRIOR_PACKAGE)
    if (prior.get('format') == PRIOR_FORMAT and prior.get('version') == previous['version']
            and prior.get('scope') and prior['scope'] == previous.get('scope')
            and _imported_tree(desktop, tree, prior.get('trees'))):
        return True
    record = read(desktop / RECORD / 'receipt.json')
    if (previous['version'] != '3.10.0' or record.get('format') != FORMAT
            or not _imported_tree(desktop, tree, record.get('trees'))
            or not all(isinstance(record.get(k), str) for k in ('slot','program'))):
        return False
    old = desktop.parent.parent / '.praxis-desktop' / record['slot'] / record['program']
    return previous.get('scope') == hashlib.sha256(str(old).encode()).hexdigest()


def observe(tree: Path, program: Path, config: dict):
    """False: no definitive version yet; retry without consuming the old receipt."""
    program = Path(program)
    manifest=read(program/'python-app.json')
    if manifest.get('format')=='helene-python-app.v1' and version(manifest.get('version')):
        # Python delivery records its identity without a legacy QA passport. The platform is
        # the one its build passport names (windows-x86_64, linux-x86_64, fedora-x86_64,
        # macos-arm64 …): the release's platform notes are chosen by it. A tree without
        # the passport keeps the old answer. Until 3.1.0 every package said 'windows' here.
        passport={**manifest,'platform':str(read(program/'helene-build.json').get('platform') or 'windows')}
    else:
        passport=read(program/'helene-build.json')
        if passport.get('complete') is not True: return
    current=version(passport.get('version'))
    if not current: return
    state=Path(tree)/'memory/.state'
    from localharness.desktop_layout import state as desktop_state
    scope=hashlib.sha256(str(desktop_state(program).resolve()).encode()).hexdigest()
    previous=read(state/'package-version.json')
    installed=read(program/'helene-install.json')
    predecessor = _predecessor(tree, program, scope, current)
    if predecessor is None:
        return False
    if previous and previous.get('scope') not in (scope, predecessor) and not _imported_scope(tree, program, previous):
        old=''  # a carried home is not an upgrade of its former machine
    else:
        installed_previous = version(installed.get('previous_version')) if installed.get('version') == current else ''
        installed_config = config.get('installed')
        configured = version(installed_config.get('version')) if isinstance(installed_config, dict) else ''
        old=version(previous.get('version')) or installed_previous or (configured if configured != current else '')
    # Older Linux homes did not record installed.version. An established agent
    # still needs the first package inspection, without inventing its former version.
    established_without_version = (not version(previous.get('version')) and not old
        and previous.get('scope') in (None, '', scope) and (state/'born.json').is_file())
    if (old and old!=current) or established_without_version:
        receipt={'kind':'package','desktop':True,'platform':passport.get('platform'),'state':'installed','from_version':old,'to_version':current,
            'scope':scope,'id':hashlib.sha256(f'{scope}:{old}:{current}:{passport.get("commit") or ""}:{previous.get("at") or installed.get("installed_utc") or ""}'.encode()).hexdigest()[:24],
            'at':time.time()}
        write(state/'package-update.json',receipt)
    if previous.get('version')!=current or previous.get('scope')!=scope:
        write(state/'package-version.json',{'scope':scope,'version':current,'at':time.time()})

def pending(tree: Path):
    state=Path(tree)/'memory/.state'
    receipt=read(state/'package-update.json')
    selected=read(state/'package-version.json')
    if (not receipt or receipt.get('scope')!=selected.get('scope')
            or receipt.get('to_version')!=selected.get('version')): return None
    mark=read(state/'package-update-reported.json')
    if mark.get('id')==receipt.get('id') and mark.get('done') is True: return None
    return receipt

def mark(tree: Path, receipt: dict, **how):
    write(Path(tree)/'memory/.state/package-update-reported.json',{'id':receipt['id'],'state':receipt['state'],**how})

def reported(tree: Path): return read(Path(tree)/'memory/.state/package-update-reported.json')
