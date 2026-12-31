"""Clickable portable Windows entries; all product lifecycle logic stays Python."""
from pathlib import Path
import subprocess
import hashlib,json,os,shutil,struct,sys,tempfile,tomllib

OBSOLETE_ENTRIES=('Start Helene.vbs','Helene setup and recovery.vbs','Migrate Helene.vbs','Start Hélène.cmd')
INSTRUCTION_FILES=('START-HERE.md',)
OBSOLETE_INSTRUCTIONS=('FIRST-RUN.md','ПЕРВЫЙ-ЗАПУСК.md')


def bootstrap_inputs(desk):
    """Exact source/catalog closure of the selected native bootstrap builder."""
    desk=Path(desk);names=['installer/windows_launcher.rs']
    manifest=desk/'python-launcher/Cargo.toml'
    if manifest.is_file():
        value=tomllib.loads(manifest.read_text(encoding='utf-8'))
        if any(row.get('name')=='helene-bootstrap' for row in value.get('bin',[])):
            names += ['python-launcher/'+name for name in ('Cargo.toml','Cargo.lock','build.rs','lib.rs')]
            names += ['lang/'+lang+'.json' for lang in ('ru','en','fr','zh')]
    result={}
    for name in names:
        path=desk/name
        parents=[desk/parent for parent in path.relative_to(desk).parents]
        linked=any(item.is_symlink() or bool(getattr(item.lstat(),'st_file_attributes',0)&0x400)
                   for item in (path,*parents) if item.exists() or item.is_symlink())
        if not path.is_file() or linked:raise ValueError('Missing or linked bootstrap input: '+name)
        result[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def bootstrap_matches(receipt,desk):
    inputs=bootstrap_inputs(desk)
    return (receipt.get('source_sha256')==inputs['installer/windows_launcher.rs']
            and (len(inputs)==1 or (receipt.get('kind')=='helene-python-bootstrap.v2' and receipt.get('inputs_sha256')==inputs)))


def embed_icon(binary,icon):
    """Bind the shipped product ICO to the tiny PE; no icon helper EXE."""
    import ctypes
    from ctypes import wintypes
    data=Path(icon).read_bytes()
    if len(data)<6:raise ValueError('Truncated application icon')
    reserved,kind,count=struct.unpack_from('<HHH',data)
    if reserved or kind!=1 or not 0<count<256 or len(data)<6+16*count:raise ValueError('Invalid application icon')
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.BeginUpdateResourceW.argtypes=[wintypes.LPCWSTR,wintypes.BOOL];kernel.BeginUpdateResourceW.restype=wintypes.HANDLE
    kernel.UpdateResourceW.argtypes=[wintypes.HANDLE,ctypes.c_void_p,ctypes.c_void_p,wintypes.WORD,ctypes.c_void_p,wintypes.DWORD];kernel.UpdateResourceW.restype=wintypes.BOOL
    kernel.EndUpdateResourceW.argtypes=[wintypes.HANDLE,wintypes.BOOL];kernel.EndUpdateResourceW.restype=wintypes.BOOL
    images=[];group=bytearray(struct.pack('<HHH',0,1,count))
    for index in range(count):
        width,height,colors,zero,planes,bits,size,offset=struct.unpack_from('<BBBBHHII',data,6+16*index)
        if zero or offset<6+16*count or offset+size>len(data) or not size:raise ValueError('Invalid icon image')
        images.append(data[offset:offset+size]);group.extend(struct.pack('<BBBBHHIH',width,height,colors,0,planes,bits,size,index+1))
    handle=kernel.BeginUpdateResourceW(str(Path(binary).resolve()),False)
    if not handle:raise ctypes.WinError(ctypes.get_last_error())
    try:
        for index,payload in enumerate(images):
            buffer=ctypes.create_string_buffer(payload)
            if not kernel.UpdateResourceW(handle,3,index+1,0,buffer,len(payload)):raise ctypes.WinError(ctypes.get_last_error())
        buffer=ctypes.create_string_buffer(bytes(group))
        if not kernel.UpdateResourceW(handle,14,1,0,buffer,len(group)):raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        kernel.EndUpdateResourceW(handle,True);raise
    if not kernel.EndUpdateResourceW(handle,False):raise ctypes.WinError(ctypes.get_last_error())


def launcher(root,binary=None):
    """A tiny native entry, not the previous native product shell."""
    root=Path(root)
    source=Path(__file__).with_name('windows_launcher.rs')
    icon=Path(__file__).resolve().parents[1]/'shell/icons/icon.ico'
    icon_sha=hashlib.sha256(icon.read_bytes()).hexdigest()
    target=root/'helene.exe'
    source_sha=hashlib.sha256(source.read_bytes()).hexdigest()
    inputs=bootstrap_inputs(source.parents[1])
    if binary is not None:
        binary=Path(binary);meta=json.loads(binary.with_name(binary.stem+'-bootstrap.json').read_text(encoding='utf-8'))
        if not bootstrap_matches(meta,source.parents[1]) or meta.get('icon_sha256')!=icon_sha or meta.get('binary_sha256')!=hashlib.sha256(binary.read_bytes()).hexdigest():
            raise ValueError('Windows bootstrap does not match its source-bound receipt')
        if binary.resolve()!=target.resolve():
            target.unlink(missing_ok=True);shutil.copy2(binary,target)
    else:
        if sys.platform!='win32':raise ValueError('Supply the verified Windows bootstrap binary and JSON receipt when assembling on another OS')
        target.unlink(missing_ok=True)  # a donor may share immutable files by link
        if len(inputs)>1:
            with tempfile.TemporaryDirectory(prefix='helene-bootstrap-build-') as folder:
                subprocess.run(['cargo','build','--manifest-path',str(source.parents[1]/'python-launcher/Cargo.toml'),
                    '--locked','--offline','--release','--features','windows-bootstrap','--bin','helene-bootstrap'],
                    env=dict(os.environ,CARGO_TARGET_DIR=folder),check=True,capture_output=True)
                shutil.copy2(Path(folder)/'release/helene-bootstrap.exe',target)
        else:
            subprocess.run(['rustc','--edition=2021','-C','opt-level=s','-C','strip=symbols',
                            '--crate-name','helene_entry',str(source),'-o',str(target)],check=True,capture_output=True)
        embed_icon(target,icon)
    content=target.read_bytes();pe=struct.unpack_from('<I',content,0x3c)[0]
    if content[:2]!=b'MZ' or content[pe:pe+4]!=b'PE\0\0' or struct.unpack_from('<H',content,pe+4)[0]!=0x8664 or struct.unpack_from('<H',content,pe+24+68)[0]!=2:
        raise ValueError('Expected an x64 Windows GUI bootstrap')
    if bootstrap_inputs(source.parents[1])!=inputs or hashlib.sha256(icon.read_bytes()).hexdigest()!=icon_sha:
        raise ValueError('Windows bootstrap inputs changed during its build')
    receipt={'kind':'helene-python-bootstrap.v2' if len(inputs)>1 else 'helene-python-bootstrap.v1','source_sha256':source_sha,
        'binary_sha256':hashlib.sha256(content).hexdigest(),'icon_sha256':icon_sha}
    if len(inputs)>1:receipt['inputs_sha256']=inputs
    target.with_name(target.stem+'-bootstrap.json').write_text(json.dumps(receipt,indent=2),encoding='utf-8')
    return target

def write(root,*,launcher_binary=None):
    root=Path(root)
    def put(name,text):
        p=root/name;p.unlink(missing_ok=True);p.write_text(text,encoding='utf-8')
    launcher(root,launcher_binary)
    # One entry for first launch and setup. Remove compatibility entries from
    # donor archives as well; no Windows Script Host dependency is needed.
    for name in (*OBSOLETE_ENTRIES,*OBSOLETE_INSTRUCTIONS):
        (root/name).unlink(missing_ok=True)
    for name in INSTRUCTION_FILES:put(name,instructions())


def instructions():
    return '''# Hélène for Windows

For manual installation, choose the ZIP starting with `Portable-`.
Extract it to a new folder. Inside the versioned `Helene` folder, open **helene.exe**.
Python and the complete runtime are included.

The launcher shows the startup steps, including the check for older installations.
Connecting an existing local agent's memory is separate from upgrading it.
If an upgrade is needed, follow its progress in the main window.

The desktop ZIP runs directly from the folder you open. Keep it outside
`%USERPROFILE%\\Helene`: that is your profile. The `desktop` folder there
holds settings; the main agent's memory lives in `data`.

To switch builds, quit Hélène completely, extract a compatible ZIP into a new
folder and start it there. No hidden installation chooses the version. Replacing
code does not roll back profile changes or carry over your source edits.
Back up the stopped profile and save any edits before discarding old code.

If the 3.10 updater puts 4.0 inside the old hidden installation, Hélène
shows its progress before starting the agent, creates a program folder in
Downloads and restarts from there. Use that folder for later launches, not
an old shortcut. If you extract 4.0 yourself, Hélène
runs where you opened it. On first launch Hélène checks for
`%USERPROFILE%\\.praxis-desktop` and removes the old installation only after
verifying that its data is safe. If the check fails, keep the old folder for
recovery. Never unpack a ZIP over an older installation or your profile.

Update inside Hélène offers two explicit choices. Clean code uses the new
programme directly. Preserve edits reconciles the selected changes and retains
its review and validation policy.

The programme is portable. Whisper and XTTS are optional in Settings.
No compiler or build tools are needed.
'''
