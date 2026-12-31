"""Optional independent MIT praxis-relay. The base application carries no compiler."""
from pathlib import Path
import copy
import json,os,shutil,tempfile,tarfile,zipfile
from .python_platform import runtime_target
from . import desktop_layout

PIN=json.loads(Path(__file__).with_name('relay-release.json').read_text(encoding='utf-8'))
PROJECT=PIN['project']

def audio_enabled(config):
    voice = config.get("voice")
    return (isinstance(voice, dict) and (voice.get("codex_enabled") is True or (
            voice.get("enabled") is True and voice.get("recognition") in ("auto", "astra"))))


def _product(program):
    binary='praxis-relay-headless.exe' if os.name=='nt' else 'praxis-relay-headless'
    bundled=program/'relay-product'/binary
    if not desktop_layout.portable(program) or bundled.is_file():
        return bundled
    # A separately fetched optional transport belongs to this exact asset,
    # not to every extraction the owner may launch (including rollbacks).
    asset=PIN['platforms'].get(runtime_target())
    if not asset:
        return bundled
    from .component_store import _plain
    return _plain(desktop_layout.state(program)/'relay-product'/asset['sha256']/binary)


def executable(program,config=None):
    program=desktop_layout.program_for(program)
    pinned=os.environ.get('HELENE_PINNED_RELAY')
    if pinned and not desktop_layout.portable(program) and Path(pinned).is_absolute() and Path(pinned).is_file():
        # Docker keeps its verified generation outside mutable mounts. A
        # transferred desktop path is not a Linux binary; retain it for return.
        return Path(pinned)
    relay=(config or {}).get('relay') or {}
    if relay.get('executable'):
        path=Path(relay['executable']).expanduser()
        if not path.is_absolute():path=Path(program)/path
        return path.resolve()
    current=_product(program)
    if current.is_file() or desktop_layout.portable(program):return current
    # Preserve already installed owner bytes across upgrades; no re-download.
    legacy=Path(program)/('helene-relay.exe' if os.name=='nt' else 'helene-relay')
    return legacy if legacy.is_file() else current

def status(program):
    installed=executable(program).is_file();asset=PIN['platforms'].get(runtime_target())
    return {'id':'relay','ready':bool(asset),'installed':installed,'download_bytes':asset['size'] if asset else 0,
            'project':PROJECT,'license':'MIT','error':'' if asset or installed else 'Укажи путь к отдельному praxis-relay в настройках подписки.'}

def ensure_configured(program,config,progress=None):
    """Prepare the same optional component before opening a subscription agent."""
    if config.get('mode','local')!='local':return
    relay=config.get('relay') or {};images=config.get('images') or {}
    if relay.get('enabled') is not True and images.get('enabled') is not True and not audio_enabled(config):return
    selected=executable(program,config)
    if selected.is_file():return
    if relay.get('executable'):
        raise FileNotFoundError('Не найдено отдельное praxis-relay. Установи компонент или исправь путь в настройках.')
    def report(row):
        if progress:progress(dict(row,stage='preparing_relay',label='Устанавливаем praxis-relay'))
    report({})
    install(program,report)
    if not executable(program,config).is_file():raise RuntimeError('Установка praxis-relay не завершилась')

def unpack(archive,destination,binary):
    """Select regular payload files; never follow archive paths or links."""
    allowed={binary,'LICENSE','LICENSE-APACHE','NOTICE','BUILD-PASSPORT.json','README.md','PLATFORMS.md'}
    found=set()
    def write(name,size,source):
        name=name.replace('\\','/');parts=name.split('/')
        if any(p in ('..','') for p in parts) or name.startswith('/') or ':' in name:raise ValueError('Unsafe relay archive member')
        leaf=parts[-1]
        if leaf not in allowed:source.close();return
        if leaf in found or not 0<=size<=64*1024*1024:raise ValueError('Invalid relay archive payload')
        found.add(leaf)
        with source as src,(destination/leaf).open('wb') as target:
            shutil.copyfileobj(src,target)
        if (destination/leaf).stat().st_size!=size:raise ValueError('Truncated relay payload')
    if archive.name.endswith('.zip'):
        with zipfile.ZipFile(archive) as bundle:
            for item in bundle.infolist():
                if item.is_dir():continue
                if (item.external_attr>>16)&0o170000==0o120000:raise ValueError('Relay archive symlink')
                write(item.filename,item.file_size,bundle.open(item))
    else:
        with tarfile.open(archive) as bundle:
            for item in bundle.getmembers():
                if item.isdir():continue
                if not item.isfile():raise ValueError('Relay archive contains a special file')
                write(item.name,item.size,bundle.extractfile(item))
    if not {binary,'LICENSE'}<=found:raise ValueError('Relay executable or license missing')
    (destination/binary).chmod(0o755)

def install(program,progress=None):
    program=desktop_layout.program_for(program)
    target=_product(program)
    if desktop_layout.portable(program) and target.is_file():
        return {'installed':True,'path':str(target),'restart_required':True}
    asset=PIN['platforms'].get(runtime_target())
    if asset is None:raise RuntimeError(status(program)['error'])
    from .python_updates import _download
    base=desktop_layout.state(program);home=target.parent;binary=target.name
    from .config_transaction import transaction
    with transaction(base/'relay-product-install'):
        if target.is_file():
            from .program_state import hidden
            hidden(home)
            return {'installed':True,'path':str(target),'restart_required':True}
        base.mkdir(mode=0o700,parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.relay-install-',dir=base) as temporary:
            stage=Path(temporary);archive=stage/asset['name']
            result=_download(asset['url'],archive,asset['sha256'],progress)
            if result['bytes']!=asset['size']:raise ValueError('Standalone relay size differs from the release')
            payload=stage/'product';payload.mkdir();unpack(archive,payload,binary)
            (payload/'provenance.json').write_text(json.dumps({'product':'praxis-relay','version':PIN['version'],'license':'MIT','source_commit':PIN['source_commit'],'release':PROJECT,**asset},indent=2),encoding='utf-8')
            home.mkdir(parents=True,exist_ok=True)
            from .program_state import hidden
            hidden(home)
            for path in payload.iterdir():os.replace(path,home/path.name)
    return {'installed':True,'path':str(target),'restart_required':True}

def prepare_migration(previous,current,configurations,progress=None,cancelled=None):
    """Prepare current transport before retirement, never import legacy code.

    Configurations are snapshots; neither the old config nor data is written.
    An explicit independent executable stays independent. An executable inside
    the retired program becomes the current pinned standalone component.
    """
    previous,current=Path(previous).resolve(),Path(current).resolve()
    result=[];needed=False
    for original in configurations:
        value=copy.deepcopy(original)
        if value.get('mode','local')!='local':
            result.append(value);continue
        relay=value.get('relay') or {};images=value.get('images') or {}
        if not isinstance(relay,dict) or not isinstance(images,dict):
            raise ValueError('relay/images configuration is not an object')
        enabled=relay.get('enabled') is True or images.get('enabled') is True or audio_enabled(value)
        if relay.get('executable'):
            selected=executable(previous,value)
            relay=dict(relay)
            if selected.is_relative_to(previous):
                relay.pop('executable')
            elif selected.is_file():
                relay['executable']=str(selected)
            elif enabled:
                raise FileNotFoundError('Не найдено отдельное реле: '+str(selected)+'. Прежняя программа не удалена.')
            value['relay']=relay
        needed=needed or (enabled and not relay.get('executable'))
        result.append(value)
    if needed:
        if cancelled and cancelled.is_set():raise InterruptedError('Owner stopped migration')
        if not executable(current).is_file():
            if progress:progress({'stage':'preparing_relay','label':'Подготовка подключения'})
            def report(row):
                if cancelled and cancelled.is_set():raise InterruptedError('Owner stopped migration')
                if progress:progress(dict(row,stage='preparing_relay',label='Подготовка подключения'))
            install(current,report)
        if not executable(current).is_file():raise RuntimeError('Текущее реле не подготовлено; прежняя программа не удалена')
    return result


def preserve(previous,current):
    previous,current=Path(previous),Path(current)
    if desktop_layout.portable(current):return
    source=previous/'relay-product';target=current/'relay-product'
    if source.is_dir() and not target.exists():shutil.copytree(source,target)
    for name in ('helene-relay.exe','helene-relay'):
        source=previous/name;target=current/name
        if source.is_file() and not target.exists():shutil.copy2(source,target)
