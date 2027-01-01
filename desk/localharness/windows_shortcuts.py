"""Unicode Windows shell links through IShellLinkW; no script interpreter."""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid


def _guid(text):return (c.c_ubyte*16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _method(pointer,index,*types):
    table=c.cast(pointer,c.POINTER(c.POINTER(c.c_void_p))).contents
    return c.WINFUNCTYPE(c.c_long,c.c_void_p,*types)(table[index])


def _check(status,operation):
    if status<0:
        raise OSError(f'Windows shortcut {operation} failed (HRESULT 0x{status & 0xffffffff:08x})')


@contextmanager
def _apartment():
    ole=c.WinDLL('ole32')
    ole.CoInitializeEx.argtypes=[c.c_void_p,w.DWORD];ole.CoInitializeEx.restype=c.c_long
    initialized=ole.CoInitializeEx(None,2)
    if initialized not in (0,1,-2147417850):_check(initialized,'initialize')
    try:yield ole
    finally:
        if initialized>=0:ole.CoUninitialize()


@contextmanager
def _link():
    with _apartment() as ole:
        ole.CoCreateInstance.argtypes=[c.c_void_p,c.c_void_p,w.DWORD,c.c_void_p,c.POINTER(c.c_void_p)]
        ole.CoCreateInstance.restype=c.c_long
        link=c.c_void_p();persist=c.c_void_p()
        try:
            _check(ole.CoCreateInstance(c.byref(_guid('00021401-0000-0000-c000-000000000046')),None,1,
                c.byref(_guid('000214f9-0000-0000-c000-000000000046')),c.byref(link)),'create')
            query=_method(link,0,c.c_void_p,c.POINTER(c.c_void_p))
            _check(query(link,c.byref(_guid('0000010b-0000-0000-c000-000000000046')),c.byref(persist)),'file interface')
            yield link,persist
        finally:
            if persist:_method(persist,2)(persist)
            if link:_method(link,2)(link)


@contextmanager
def _loaded(path):
    with _link() as (link,persist):
        _check(_method(persist,5,w.LPCWSTR,w.DWORD)(persist,str(path),0),'load')
        yield link,persist


def _binding(link, *, icon=False):
    target=c.create_unicode_buffer(32768);cwd=c.create_unicode_buffer(32768);args=c.create_unicode_buffer(32768)
    _check(_method(link,3,w.LPWSTR,c.c_int,c.c_void_p,w.DWORD)(link,target,len(target),None,4),'read target')
    if not target.value:return None
    _check(_method(link,8,w.LPWSTR,c.c_int)(link,cwd,len(cwd)),'read directory')
    _check(_method(link,10,w.LPWSTR,c.c_int)(link,args,len(args)),'read arguments')
    value={'target':target.value,'cwd':cwd.value,'arguments':args.value}
    if icon:
        location=c.create_unicode_buffer(32768);index=c.c_int()
        _check(_method(link,16,w.LPWSTR,c.c_int,c.POINTER(c.c_int))(
            link,location,len(location),c.byref(index)),'read icon')
        value.update(icon=location.value,index=index.value)
    return value


def read(path):
    path=Path(path)
    if not path.is_file():return None
    with _loaded(path) as (link,_):return _binding(link)


def write(path,target,cwd,arguments='',icon=None):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with _link() as (link,persist):
        for index,value,label in ((20,str(target),'target'),(9,str(cwd),'directory'),(11,arguments,'arguments')):
            _check(_method(link,index,w.LPCWSTR)(link,value),'set '+label)
        if icon:_check(_method(link,17,w.LPCWSTR,c.c_int)(link,str(icon),0),'set icon')
        _check(_method(link,7,w.LPCWSTR)(link,'Hélène portable application'),'set description')
        _check(_method(persist,6,w.LPCWSTR,w.BOOL)(persist,str(path),True),'save')


def _update_folders():
    # Unlike installer discovery, guessing ~/Desktop on a lookup error
    # could strand a link on a redirected drive after the old program goes.
    shell=c.WinDLL('shell32');ole=c.WinDLL('ole32')
    locate=shell.SHGetKnownFolderPath
    locate.argtypes=[c.c_void_p,w.DWORD,w.HANDLE,c.POINTER(c.c_void_p)]
    locate.restype=w.LONG
    ole.CoTaskMemFree.argtypes=[c.c_void_p];ole.CoTaskMemFree.restype=None
    def folder(guid):
        value=c.c_void_p()
        try:
            # KF_FLAG_DONT_VERIFY: obtain the configured name even if the
            # directory isn't present. Check access ourselves without creation.
            if locate(c.byref(_guid(guid)),0x4000,None,c.byref(value))!=0:return None
            return Path(c.wstring_at(value))
        finally:
            if value:ole.CoTaskMemFree(value)
    return (folder('B4BFCC3A-DB2C-424C-B029-7FE99A87C641'),  # Desktop
            folder('A77F5D77-2E2B-44C3-A6A2-ABA601054A51'),  # Programs
            folder('B97D20BB-F46A-4C97-BA10-5E3608430854')) # Startup


def _user_links(folder, *, programs=False, startup=None):
    # Never walk the owner's files under Desktop. In Programs, descend into
    # application groups but inspect Startup separately, without writing it.
    pending=[folder]
    while pending:
        here=pending.pop()
        if here.resolve(strict=True)!=here:raise ValueError('shortcut_folder_redirect')
        for path in list(here.iterdir()):
            shortcut=path.suffix.lower()=='.lnk'
            if (not programs and not shortcut) or path==startup:continue
            # lstat surfaces access errors (3.14 is_file/is_dir do not).
            # Skip name-surrogate reparse tags, not ordinary OneDrive items.
            info=path.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_reparse_tag & 0x20000000:continue
            if programs and stat.S_ISDIR(info.st_mode):pending.append(path)
            elif shortcut and stat.S_ISREG(info.st_mode):yield path


def _expanded(value):
    if '%' not in value:return value
    from winreg import ExpandEnvironmentStrings
    return ExpandEnvironmentStrings(value)


def _replacement(prior,old,new):
    """Use raw paths, not ShellLink.Resolve (which can search for lost files)."""
    from .windows_paths import logical
    def absolute(value):
        return Path(os.path.normpath(logical(_expanded(value))))
    target=absolute(prior['target'])
    args=_expanded(prior['arguments']).replace('/','\\')
    if re.search(re.escape(str(old))+r'''(?=$|[\\\s"'])''',args,re.IGNORECASE):
        raise ValueError('shortcut_arguments_reference_previous_program')
    if target!=old/'helene.exe':
        if any(absolute(prior[key]).is_relative_to(old) for key in ('target','cwd','icon')):
            raise ValueError('shortcut_references_previous_program')
        return None
    result=dict(prior,target=str(new/'helene.exe'))
    for key in ('cwd','icon'):
        source=absolute(prior[key])
        if not source.is_relative_to(old):continue
        destination=new/source.relative_to(old)
        if not (destination.is_dir() if key=='cwd' else destination.is_file()):
            raise ValueError('shortcut_destination_missing:'+key)
        result[key]=str(destination)
    return result


def _version(path):
    info=path.lstat()
    if path.resolve(strict=True)!=path:raise ValueError('shortcut_redirect')
    return info.st_dev,info.st_ino,info.st_nlink,info.st_size,info.st_mtime_ns


def _verify(path,expected):
    with _loaded(path) as (link,_):
        if _binding(link,icon=True)!=expected:raise RuntimeError('shortcut_readback_mismatch')


def _publish(path,staged,backup):
    # ReplaceFile merges NTFS streams and the original ACL; os.replace
    # discards them. Do not ignore merge errors or fall back to a rename.
    replace=c.WinDLL('kernel32',use_last_error=True).ReplaceFileW
    replace.argtypes=[w.LPCWSTR,w.LPCWSTR,w.LPCWSTR,w.DWORD,w.LPVOID,w.LPVOID]
    replace.restype=w.BOOL
    if not replace(str(path),str(staged),str(backup),0,None,None):
        error=c.WinError(c.get_last_error())
        # Windows can fail after moving the original aside. On Windows
        # rename never overwrites a file another writer put at this name.
        try:backup.rename(path)
        except FileNotFoundError:pass
        raise error


def _update_link(path,old,new,changed,*,login=False):
    # Save the loaded Shell Link (including the owner's description, hotkey
    # and display preferences), not a newly created approximation of it.
    version=_version(path)
    staged=None
    try:
        with _loaded(path) as (link,persist):
            prior=_binding(link,icon=True)
            if not prior:return
            desired=_replacement(prior,old,new)
            if not desired:return
            if login:raise ValueError('startup_link_references_previous_program')
            if version[2]!=1:raise ValueError('shortcut_hardlink')
            _check(_method(link,20,w.LPCWSTR)(link,desired['target']),'set target')
            _check(_method(link,9,w.LPCWSTR)(link,desired['cwd']),'set directory')
            if desired['icon']!=prior['icon']:
                _check(_method(link,17,w.LPCWSTR,c.c_int)(link,desired['icon'],desired['index']),'set icon')
            with tempfile.NamedTemporaryFile(dir=path.parent,suffix='.lnk',delete=False) as handle:
                staged=Path(handle.name)
            _check(_method(persist,6,w.LPCWSTR,w.BOOL)(persist,str(staged),False),'save copy')
        _verify(staged,desired)
        _verify(path,prior)
        if _version(path)!=version:raise RuntimeError('shortcut_changed')
        backup=path.with_name(uuid.uuid4().hex+'.bak')
        _publish(path,staged,backup)
        staged=None
        _verify(path,desired)
        changed.append(str(path))
        backup.unlink()
    finally:
        if staged is not None:staged.unlink(missing_ok=True)


def after_update(old,new,*,changed=None):
    """Append verified changes even if a different link vetoes retirement."""
    if changed is None:changed=[]
    if os.name!='nt':return changed
    old,new=Path(old),Path(new)
    if old==new or not all((root/'helene.exe').is_file() for root in (old,new)):
        raise ValueError('shortcut_update_roots')
    failure=None
    # Keep COM initialized between files rather than tearing down and
    # recreating the shell apartment for every entry in the Start menu.
    with _apartment():
        desktop,menu,startup=_update_folders()
        for folder,programs,login in ((desktop,False,False),(menu,True,False),(startup,False,True)):
            try:
                if folder is None:raise ValueError('shortcut_folder_unknown')
                if login:
                    try:folder.lstat()
                    except FileNotFoundError:
                        # A fresh profile need not have a Startup directory.
                        # Do not mistake a disconnected location for one.
                        if folder.parent.resolve(strict=True)==folder.parent:continue
                        raise
                for path in _user_links(folder,programs=programs,startup=startup):
                    try:
                        # The previous login path can still exist if Startup
                        # has since been redirected to a separate location.
                        protected=login or folder==startup or (programs and path.is_relative_to(menu/'Startup'))
                        _update_link(path,old,new,changed,login=protected)
                    except (OSError,ValueError,RuntimeError) as error:
                        if failure is None:failure=error
            except (OSError,ValueError,RuntimeError) as error:
                # One unavailable folder must not prevent the others migrating.
                if failure is None:failure=error
    if failure is not None:raise failure
    return changed


def _retarget(old, program):
    """Only the per-user names our old installer created, never a link scan."""
    from . import python_windows as windows
    from .first_start import linked
    from .migration_windows import shortcut_folders
    desktop, menu = shortcut_folders()[:2]
    menu = menu/'Helene'
    links = [menu/'Helene.lnk', menu/'Stop Helene.lnk']
    if desktop.is_dir():
        links.extend(p for p in desktop.glob('Helene*.lnk')
                     if re.fullmatch(r'Helene(?: \([0-9]+\))?\.lnk', p.name, re.IGNORECASE))
    changed = []
    for link in links:
        if linked(link.parent) or linked(link) or not link.is_file():continue
        prior = windows.shortcut_binding(link)
        if not prior or prior['arguments'] not in ('', '--panic --notify'):continue
        if not windows.shortcut_matches(prior,old/'helene.exe',old,prior['arguments']):continue
        if prior != windows.shortcut_binding(link):continue
        windows.shortcut(link,program/'helene.exe',program,prior['arguments'])
        changed.append(str(link))
    return changed


def after_import(program):
    """One visible UI confirmation after verified retirement, including the updater."""
    from . import desktop_layout, legacy_desktop, login_migration
    from .config_transaction import transaction
    from .first_start import plain, load, _write
    if not desktop_layout.portable(program):return
    program = plain(program)
    folder = plain(desktop_layout.state(program)/legacy_desktop.RECORD)
    receipt = plain(folder/'receipt.json')
    done = plain(folder/'shortcuts.json')
    if not receipt.is_file() or done.exists():return
    with transaction(done):
        if done.exists():return
        value = load(receipt)
        base = desktop_layout.home().parent/'.praxis-desktop'
        slot = legacy_desktop._slot(program,base)
        if (value.get('format') != legacy_desktop.FORMAT or value.get('slot') != slot.name
                or value.get('visible') != str(program) or base.exists()
                or not (program/'helene.exe').is_file()):return
        roots = [legacy_desktop._generation(slot,value['program'])]
        # If the updater had already selected its private successor, the
        # original program can still own the links. Require its saved marker.
        previous = legacy_desktop.RECORD+'/other/program/'+legacy_desktop.MARKER
        if previous in value.get('saved',{}):
            legacy_desktop._require(plain(folder.parent.parent/previous),value['saved'][previous])
            roots.append(slot/'program')
        # A previous login choice is separate from launch/Stop shortcuts.
        # Its existing capture/commit protocol preserves disabled registrations.
        login_migration.capture(program,roots)
        changed = [link for old in roots for link in _retarget(old,program)]
        _write(done,{'program':str(program),'updated':changed},private=True)
