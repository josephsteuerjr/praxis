"""Private, program-bound mechanical state; no new sibling litter."""
from .windows_paths import wide, Path
import hashlib,os,re


def _identity(value):
    if not isinstance(value,str) or not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}',value):
        raise ValueError('Invalid operation identity')
    return value


def _plain(path):
    from .posix_paths import system_absolute
    path=system_absolute(path)
    for item in (path,*path.parents):
        if item.is_symlink() or (hasattr(item,'is_junction') and item.is_junction()):
            raise ValueError('Linked programme-state path')
    return path


def hidden(path):
    path=Path(path)
    if os.name=='nt' and path.exists():
        import ctypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.GetFileAttributesW.argtypes=[ctypes.c_wchar_p];kernel.GetFileAttributesW.restype=ctypes.c_ulong
        kernel.SetFileAttributesW.argtypes=[ctypes.c_wchar_p,ctypes.c_ulong];kernel.SetFileAttributesW.restype=ctypes.c_int
        flags=kernel.GetFileAttributesW(wide(path))
        if flags==0xffffffff or not kernel.SetFileAttributesW(wide(path),flags|2):raise ctypes.WinError(ctypes.get_last_error())
    return path


def tidy_program(program):
    """Hide only declared distribution/support entries, never unknown user files."""
    if os.name!='nt':return []
    from .package_notice import read
    program=_plain(program)
    inventory=read(program/'python-package-files.json').get('files') or {}
    names=set()
    for name in inventory:
        parts=Path(name).parts
        if not parts or Path(name).is_absolute() or '..' in parts:raise ValueError('Invalid package visibility inventory')
        names.add(parts[0])
    names.update(('.helene','python-package-files.json','python-migration.json','data-relocation.json',
                  'helene.json','portable-program.json','agent-default.json','.agent-default.lock','window-preferences.json',
                  'owner-stop.json','helene-bootstrap.json','code','code-backup','.source-updates',
                  'code-transition.json','code-transition-plan.json','old-program-retirement.json',
                  'source-materials.json','source-materials-retired.json','.webview','.migration-webview'))
    changed=[]
    for name in sorted(names-{'helene.exe','Helene.exe','START-HERE.md','data','memory','agents','profile','backups'}):
        path=program/name
        if path.exists():
            _plain(path);hidden(path);changed.append(name)
    return changed


def window_control(program,pid,*,role='window',create=False):
    if role not in ('window','migrator') or not isinstance(pid,int) or pid<=0:raise ValueError('Invalid window control identity')
    name=f'.python-{role}-{pid}.json'
    canonical=directory(program,'windows',create=create)/name
    legacy=Path(program).resolve()/name
    return legacy if not create and not canonical.exists() and legacy.is_file() else canonical


def window_controls(program):
    base=directory(program,'windows',create=False)
    return [*base.glob('.python-window-*.json'),*Path(program).glob('.python-window-*.json')]


def root(program,*,create=True):
    from .desktop_layout import state
    program=_plain(program);base=_plain(state(program))/'.helene'
    if base.is_symlink() or (hasattr(base,'is_junction') and base.is_junction()):raise ValueError('Linked private programme state')
    if create:base.mkdir(parents=True,exist_ok=True);hidden(base)
    return base


def legacy_stage(program):
    """3.10 preflight and its incoming reader still share the old ABI."""
    from .desktop_layout import home
    return '.praxis-desktop' in program.parts and program.is_relative_to(home().parent/'.praxis-desktop')


def operation_root(program,*,create=False):
    """Receipts belong to one physical extraction, not to the shared roster.

    Discarding, renaming or replacing the extraction must never attach its
    migration, helper or recovery journal to another application. No lookup
    in this directory ever chooses which application should be started.
    """
    from .desktop_layout import portable
    program=_plain(program)
    if not portable(program):return program
    if legacy_stage(program):
        if create:raise ValueError('A legacy update can only start from its visible release')
        return program
    key=(os.path.normcase(str(program)),_file_id(program),_file_id(program/'python-app.json'))
    folder=_plain(root(program,create=create)/'programs'/hashlib.sha256(repr(key).encode()).hexdigest()[:32])
    if create:folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    return folder


def operation_private(program,*,create=False):
    folder=operation_root(program,create=create)
    if not create and legacy_stage(folder):return _plain(folder/'.helene')
    return root(program,create=create) if folder==_plain(program) else folder


def directory(program,name,*,create=True):
    if not isinstance(name,str) or not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}',name):
        raise ValueError('Invalid programme-state category')
    base=operation_private if name in ('portable-stage','progress','recovery','migrations','updates','clean-settings','login-migration') else root
    path=base(program,create=create)/name
    if path.is_symlink() or (hasattr(path,'is_junction') and path.is_junction()):raise ValueError('Linked programme-state directory')
    if create:path.mkdir(parents=True,exist_ok=True)
    return path


def progress(program,identity,*,create=True):
    identity=_identity(identity)
    return directory(program,'progress',create=create)/(identity+'.json')


def progress_belongs(program,path):
    program,path=_plain(program),_plain(path)
    if path.parent==directory(program,'progress',create=False) and path.suffix=='.json':
        _identity(path.stem);return True
    if path.parent==program.parent and path.name.startswith('.helene-update-') and path.name.endswith('.progress.json'):
        _identity(path.name[len('.helene-update-'):-len('.progress.json')]);return True
    return False


def staging(program,identity,*,folder_switch=False):
    identity=_identity(identity)
    from .desktop_layout import portable
    if portable(program):folder_switch=True
    if os.name=='nt':
        from .first_start import ready
        if folder_switch or ready(program):
            return _release_parent(Path(program).resolve())/('Helene-update-'+identity)
    if folder_switch:
        return Path(program).resolve().parent/('.helene-update-'+identity)
    return directory(program,'updates')/('.helene-update-'+identity)


def temporary_stage(program,path):
    """Legacy UUID paths only. Never grant recursive cleanup of a named release."""
    program,path=_plain(program),_plain(path)
    if not path.name.startswith(('Helene-update-','.helene-update-')):return False
    if _plain(path/'Helene/.helene/portable-stage/binding.json').exists():return False
    if path.name.startswith('Helene-update-'):
        identity=_identity(path.name[len('Helene-update-'):])
        return os.name=='nt' and path==staging(program,identity,folder_switch=True)
    _identity(path.name[len('.helene-update-'):])
    return path.parent in (directory(program,'updates',create=False),program.parent)


_RELEASE = r'[0-9]+\.[0-9]+\.[0-9]+(?:[-.+][A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*)?'
_WRAPPER = re.compile(r'Helene ('+_RELEASE+r')(?: \((?:[2-9]|[1-9][0-9]+)\))?')
_EXPLORER = re.compile(r'portable-helene-([0-9]+\.[0-9]+\.[0-9]+)(?: \([1-9][0-9]*\))?')


def _release_parent(program):
    """Escape previous wrappers, including nested POSIX updates from old senders."""
    from .first_start import branded
    parent=program.parent
    if os.name=='nt':
        # Extract All wraps the versioned ZIP root in the archive stem.
        # A similarly named user directory is not an extraction wrapper.
        outer=_EXPLORER.fullmatch(parent.name.casefold())
        if outer and program.name.casefold()=='helene '+outer[1]:return parent.parent
    if program.name.casefold()=='helene':
        if os.name=='nt' and branded(parent.name):return parent.parent
        while parent.name.startswith(('.helene-update-','Helene-update-')):
            parent=parent.parent
        if _WRAPPER.fullmatch(parent.name):parent=parent.parent
    return parent


def _file_id(path):
    stat=path.stat()
    return [stat.st_dev,stat.st_ino]


def _binding(program,stage,operation,*,source=None):
    return {'format':'helene-release-stage.v1','operation':_identity(operation),
            'old':str(program),'stage':str(stage),'wrapper_id':_file_id(stage),
            'program_id':_file_id(source if source is not None else stage/'Helene')}


def helper_directory(new):
    """The permanent wrapper contains only Helene/. Old senders keep their ABI."""
    from .desktop_layout import portable
    new=Path(new)
    if portable(new):return directory(new,'portable-stage',create=False)
    if new.name=='Helene' and _WRAPPER.fullmatch(new.parent.name):
        folder=directory(new,'portable-stage',create=False)
        if _plain(folder/'binding.json').is_file():return folder
    return new.parent


def release_stage(program,stage,operation,*,owner=None,extraction=None):
    """Publish only a finished clean extraction, before binding any absolute paths."""
    from .package_notice import read,write
    program,stage=_plain(program),_plain(stage)
    operation=_identity(operation)
    if not temporary_stage(program,stage) or stage.name not in ('Helene-update-'+operation,'.helene-update-'+operation):
        raise ValueError('Update extraction does not belong to this operation')
    source=_plain(stage/'Helene')
    version=read(_plain(source/'python-app.json')).get('version')
    # Earlier incoming helpers accept only the old directory protocol. Never
    # interpolate an unknown spelling from a local/legacy build into a path.
    if not isinstance(version,str) or len(version)>96 or not re.fullmatch(_RELEASE,version):return stage
    if tuple(map(int,re.match(r'[0-9]+\.[0-9]+\.[0-9]+',version)[0].split('.')))<(3,7,1):return stage
    parent=_release_parent(program)
    from .desktop_layout import portable
    desktop=portable(source)
    if not desktop:
        private=directory(source,'portable-stage',create=False)
        private.parent.mkdir(exist_ok=True);hidden(private.parent)
        private.mkdir()
        if extraction is not None:write(private/'extraction.json',extraction)
    number=1
    while True:
        destination=parent/('Helene '+version+('' if number==1 else f' ({number})'))
        try:destination.mkdir(mode=0o700)
        except FileExistsError:
            number+=1;continue
        break
    move={'binding':_binding(program,destination,operation,source=source),'scratch_id':_file_id(stage)}
    if desktop and extraction is not None:
        # The target's private state is keyed by its *final* location. Keep
        # the small recovery pointer outside both the ZIP and the job JSON.
        write(directory(program,'updates')/(operation+'.json'),extraction)
    job=getattr(owner,'update_job',None)
    if job:
        # The watcher may rejoin 'preparing' after the old producer has exited.
        # Record both physical identities before the only rename, not afterwards.
        from .desktop_update_request import checkpoint
        checkpoint(owner,job,phase='preparing',staging=str(stage),release_move=move)
    return resume_release(program,stage,operation,move)


def resume_release(program,stage,operation,move):
    """Finish the exact admitted move on either side of rename; never search by name."""
    from .clean_update import roots
    from .package_notice import read,write
    program,stage=_plain(program),_plain(stage)
    proof=move['binding'];destination=_plain(proof['stage'])
    target=_plain(destination/'Helene')
    match=_WRAPPER.fullmatch(destination.name)
    if (not match or destination.parent!=_release_parent(program)
            or stage!=staging(program,operation,folder_switch=True)):
        raise ValueError('Durable update staging identity differs')
    roots(program,target)
    moved=target.exists()
    source=target if moved else _plain(stage/'Helene')
    if (not source.is_dir() or proof!=_binding(program,destination,operation,source=source)
            or read(_plain(source/'python-app.json')).get('version')!=match[1]):
        raise ValueError('Durable update staging identity differs')
    if not moved:
        if _file_id(stage)!=move['scratch_id'] or not temporary_stage(program,stage):
            raise ValueError('Durable update staging identity differs')
        source.rename(target)
        # Never clean a replacement scratch directory on a later rejoin.
        try:
            if _file_id(stage)==move['scratch_id']:stage.rmdir()
        except OSError:pass  # A foreign entry remains in the old scratch folder.
    if proof!=_binding(program,destination,operation):
        raise ValueError('Durable update staging identity differs')
    private=directory(target,'portable-stage')
    from .desktop_layout import portable
    if portable(target):
        saved=_plain(directory(program,'updates',create=False)/(operation+'.json'))
        if saved.is_file():write(private/'extraction.json',read(saved))
    binding=_plain(private/'binding.json')
    if binding.exists():
        if read(binding)!=proof:raise ValueError('Durable update staging identity differs')
    else:write(binding,proof)
    return destination


def release_operation(program,path):
    """A human-readable folder name is not an update identity."""
    from .package_notice import read
    program,path=_plain(program),_plain(path)
    match=_WRAPPER.fullmatch(path.name)
    if not match or path.parent!=_release_parent(program):return None
    new=_plain(path/'Helene')
    if not new.is_dir() or new==program:return None
    proof=read(_plain(directory(new,'portable-stage',create=False)/'binding.json'))
    if not proof.get('operation') or proof!=_binding(program,path,proof['operation']):return None
    if read(_plain(new/'python-app.json')).get('version')!=match[1]:return None
    return proof['operation']


def staging_belongs(program,path,*,operation=None):
    if temporary_stage(program,path):return True
    actual=release_operation(program,path)
    return bool(actual and (operation is None or operation==actual))


def release_wrapper_id(program):
    """Cleanup scope: only our exact container, and only once it is empty."""
    from .package_notice import read
    program=_plain(program)
    if program.name!='Helene' or not _WRAPPER.fullmatch(program.parent.name):return None
    proof=read(_plain(directory(program,'portable-stage',create=False)/'binding.json'))
    if (proof.get('format')=='helene-release-stage.v1' and proof.get('stage')==str(program.parent)
            and proof.get('program_id')==_file_id(program) and proof.get('wrapper_id')==_file_id(program.parent)):
        return proof['wrapper_id']
    return None


def recovery(program,identity):
    identity=_identity(identity)
    return directory(program,'recovery')/('.helene-recovery-'+identity)


def recovery_belongs(program,path,identity):
    path,program=_plain(path),_plain(program)
    return path.name=='.helene-recovery-'+_identity(identity) and path.parent in (
        directory(program,'recovery',create=False),program.parent)


def migration(program,identity,*,create=False):
    identity=_identity(identity)
    return directory(program,'migrations',create=create)/('.helene-migration-'+identity)


def migration_belongs(program,path):
    path,program=_plain(path),_plain(program)
    if not path.name.startswith('.helene-migration-'):return False
    _identity(path.name[len('.helene-migration-'):])
    return path.parent in (directory(program,'migrations',create=False),program.parent)
