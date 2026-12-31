"""Read-only scope discovery before a full move; never follow links silently.

Project candidates need a destination mapping in the reviewed transfer plan.
The presence of a mount or Forge task alone is not permission to copy every
directory reachable by that task. Nothing in this module starts or stops agents.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import stat


def linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info,'st_file_attributes',0)&0x400)


def home_exclusions(root):
    """An existing POSIX main profile can still be the entire Hélène home.

    Keep this independent of desktop modules: the VPS snapshot helper ships
    this module on its own. Never discard names in an ordinary agent tree.
    """
    path = Path(root)
    if path.name in ('Helene', 'data'):
        profile = (Path.home() / 'Helene').resolve()
        stop = ('owner-stop.json', 'owner-stop.json.resume-*', '.private-*')
        if path.resolve() == profile:
            return ('desktop/', 'agents/', '.desktop-download.json', *('data/' + name for name in stop))
        if path.resolve() == profile / 'data':
            return stop
    return ()


def excluded_at(rel, exclusions):
    """The same host-only paths as boot._profile_ignore, including link targets."""
    if not exclusions:
        return False
    name = rel.casefold().rstrip('/')
    for rule in exclusions:
        if rule.endswith('/') and (name + '/').startswith(rule):
            return True
        if rule.endswith('*') and name.startswith(rule[:-1]):
            return True
        if name == rule:
            return True
    return False


def roster_root(config_path):
    root = Path(config_path).resolve().parent
    return root.parent.parent if root.parent.name == 'agents' else root


def desktop_program(config_path, program=None):
    """External desktop configs select data, never an old program to copy/run."""
    root = roster_root(config_path)
    if root.name != 'desktop' or root.parent.name != 'Helene':
        return None
    from localharness import desktop_layout as layout
    if root != (layout.home() / 'desktop').resolve():
        return None
    selected = Path(program or layout.program_for(root)).resolve()
    if not layout.portable(selected) or layout.state(selected).resolve() != root:
        raise ValueError('Открой перенос из распакованной версии Hélène.')
    return selected


def _returned_project(path, data):
    """A returned project is a sibling of this agent, not a free-form path.

    Check both the staging receipt and the local activation. Derive all
    locations from the current data directory, never from a receipt alone.
    """
    if (data is None or data.name != 'data' or data.parent.name != 'roots'
            or path.parent != data.parent or not re.fullmatch(r'project-[1-9][0-9]*', path.name)):
        return False
    unit = data.parent.parent
    prepared = unit / '.payload-ready.json'
    transfer = data / 'memory/.state/server-transfer.json'
    try:
        if prepared.resolve(strict=True) != prepared or transfer.resolve(strict=True) != transfer:
            return False
        ready, row = read_config(prepared), read_config(transfer)
        # A later departure followed by recover_local does not switch trees.
        # Its stopped receipt supersedes, but does not erase, this return.
        if row.get('phase') == 'server-stopped' and 'returned' not in row and not row.get('return'):
            meta = ready.get('metadata')
            key = meta.get('transfer_id') if isinstance(meta, dict) else None
            if not isinstance(key, str) or not re.fullmatch('[a-f0-9]{24}', key) or key == row.get('id'):
                return False
            history = transfer.parent / 'server-transfer-history' / (key + '.json')
            if history.resolve(strict=True) != history:
                return False
            row = read_config(history)
    except (OSError, ValueError, RuntimeError):
        return False
    returned, roots, meta = row.get('returned'), ready.get('roots'), ready.get('metadata', {})
    if not all(isinstance(item, dict) for item in (returned, roots, meta)):
        return False
    return (row.get('phase') == 'server-stopped' and not row.get('return')
            and re.fullmatch('[a-f0-9]{24}', str(row.get('id')))
            and re.fullmatch('[a-f0-9]{16}', str(returned.get('id')))
            and returned.get('home') == str(unit) and ready.get('prepared') is True
            and re.fullmatch('[a-f0-9]{64}', str(returned.get('sha256')))
            and ready.get('sha256') == returned['sha256']
            and roots.get('data') == str(data) and roots.get(path.name) == str(path)
            and all(key not in meta or meta[key] == expected for key, expected in (
                ('transfer_id', row.get('id')), ('return_id', returned.get('id')),
                ('archive_sha', row.get('archive_sha')), ('projects', returned.get('projects')))))


def reserved_project(path, desktop_home, data=None):
    """Even a peer must not select the current or a retired main as a project."""
    return desktop_home is not None and (desktop_home.is_relative_to(path) or
        (path.is_relative_to(desktop_home) and not _returned_project(path, data)))


def desktop_backup(path):
    """Recognize essential_backup snapshots even after a setting or folder change.

    The first local ZIP member is always a roster config. Read only its name,
    not a multi-GB archive or its central directory. Keep unrelated user ZIPs,
    even in backups/ and retained-assets/, and never transfer a partial write.
    """
    name = path.name.casefold()
    if not name.endswith(('.zip', '.zip.tmp')):
        return False
    stamped = re.fullmatch(r'\d{8}-\d{6}-\d{6}-[\w-]*\.zip(?:\.tmp)?', path.name, re.I)
    if stamped and name.endswith('.tmp'):
        return True
    with path.open('rb') as stream:
        header = stream.read(30)
        if len(header) != 30 or not header.startswith(b'PK\x03\x04'):
            return False
        # A renamed snapshot still has the writer's force_zip64 size markers.
        # A user's ordinary ZIP of an installation may start with helene.json.
        if not stamped and header[18:26] != b'\xff' * 8:
            return False
        first = stream.read(int.from_bytes(header[26:28], 'little'))
    return bool(re.fullmatch(rb'(?:agents/[^/]+/)?helene\.json', first))


def inventory(root, *, desktop_data=False):
    """Count ordinary files and empty directories; report every link/error."""
    root=Path(root).absolute()
    result={'path':str(root),'files':0,'bytes':0,'directories':0,'empty_directories':[],
            'links':[],'special':[],'errors':[],'git':[]}
    try:top=root.lstat()
    except OSError as error:
        result['errors'].append({'path':str(root),'error':type(error).__name__});return result
    if linked(top):
        result['errors'].append({'path':str(root),'error':'root_is_link'});return result
    if not stat.S_ISDIR(top.st_mode):
        result['errors'].append({'path':str(root),'error':'root_is_not_directory'});return result
    def failure(error):result['errors'].append({'path':str(error.filename),'error':type(error).__name__})
    excluded = home_exclusions(root)
    for current,dirs,files in os.walk(root,followlinks=False,onerror=failure):
        base=Path(current);relative=base.relative_to(root).as_posix();result['directories']+=1
        if excluded and (base == root or base == root / 'data'):
            prefix = '' if base == root else 'data/'
            dirs[:] = [name for name in dirs if not excluded_at(prefix + name, excluded)]
            files = [name for name in files if not excluded_at(prefix + name, excluded)]
        if not dirs and not files:result['empty_directories'].append(relative)
        keep=[]
        for name in sorted(dirs+files):
            path=base/name;rel=path.relative_to(root).as_posix()
            try:
                info=path.lstat()
                if linked(info):
                    try:target=str(path.resolve(strict=True));error=''
                    except (OSError,RuntimeError):target='';error='unresolved_link'
                    result['links'].append({'path':rel,'target':target,'error':error})
                    continue
                if stat.S_ISDIR(info.st_mode):
                    keep.append(name)
                    if name=='.git':result['git'].append({'path':rel,'kind':'directory'})
                elif stat.S_ISREG(info.st_mode):
                    if desktop_data and desktop_backup(path):
                        result.setdefault('host_backups', []).append(rel)
                        continue
                    result['files']+=1;result['bytes']+=info.st_size
                    if name=='.git':
                        if info.st_size>4096:raise ValueError('oversized_git_pointer')
                        raw=path.read_text(encoding='utf8').strip()
                        if not raw.startswith('gitdir: '):raise ValueError('invalid_git_pointer')
                        gitdir=Path(raw[8:]);gitdir=gitdir if gitdir.is_absolute() else base/gitdir
                        gitdir=gitdir.resolve(strict=True);common=gitdir/'commondir'
                        shared=gitdir
                        if common.exists():
                            if common.stat().st_size>4096:raise ValueError('oversized_git_common_pointer')
                            raw_common=Path(common.read_text(encoding='utf8').strip())
                            shared=(raw_common if raw_common.is_absolute() else gitdir/raw_common).resolve(strict=True)
                        result['git'].append({'path':rel,'kind':'worktree','gitdir':str(gitdir),'common':str(shared)})
                else:result['special'].append({'path':rel,'mode':stat.S_IFMT(info.st_mode)})
            except (OSError,ValueError,RuntimeError) as error:
                result['errors'].append({'path':rel,'error':str(error) if isinstance(error,ValueError) else type(error).__name__})
        dirs[:]=keep
    return result


def read_config(config_path):
    """Same encodings as carry._read_config; standard library only for server helpers."""
    raw=Path(config_path).read_bytes()
    text=raw[3:].decode('utf-8') if raw[:3]==b'\xef\xbb\xbf' else raw.decode('utf-16') if raw[:2] in (b'\xff\xfe',b'\xfe\xff') else raw.decode('utf-8')
    value=json.loads(text)
    if not isinstance(value,dict):raise ValueError('Настройки агента должны быть объектом.')
    return value


def configured_roots(config_path,cfg, *, program=None):
    """Actual data/code/application folders of one configured agent."""
    folder=Path(config_path).resolve().parent
    def at(raw):
        path=Path(raw);return (path if path.is_absolute() else folder/path).resolve()
    selected = desktop_program(config_path, program)
    if selected is not None:
        from localharness.portable_profile import desktop_tree
        root = roster_root(config_path)
        data = desktop_tree(root, cfg.get('tree'), peer=folder != root)
        return {'data': data, 'code': selected / 'tree', 'application': selected / 'app'}
    return {'data':at(str(cfg.get('tree') or 'data')),'code':at(str(cfg.get('code') or 'tree')),
            'application':at(str(cfg.get('app') or 'app/deskapp.py')).parent}


def program_roots(config_path, cfg, program, *, for_copy=True):
    """Older standalone configs can omit the paths to a separate installed programme."""
    roots = configured_roots(config_path, cfg, program=program)
    for field, kind, default in (('code', 'code', 'tree'), ('app', 'application', 'app')):
        if not cfg.get(field) and not roots[kind].is_dir():
            roots[kind] = Path(program).resolve() / default
    if not for_copy:
        return roots
    for source in (roots['code'], roots['application']):
        if roots['data'].is_relative_to(source) or Path(config_path).resolve().is_relative_to(source):
            from localharness import ui_language
            raise ValueError(ui_language.text('server.return.nested_data', ui_language.for_root(Path(program)),
                                              {'path': str(source)}))
    return roots


def discover(config_path):
    """Find actual configured roots plus local project candidates, without copying."""
    config_path=Path(config_path).resolve();cfg=read_config(config_path)
    standard=configured_roots(config_path,cfg)
    home=standard["data"]
    desktop_home = roster_root(config_path).parent if desktop_program(config_path) else None
    roots=[{'kind':'data','path':str(home)},{'kind':'code','path':str(standard['code'])}]
    if standard['application'].is_dir():roots.append({'kind':'application','path':str(standard['application'])})
    candidates={};unavailable=[]
    exclusions = home_exclusions(home)
    def candidate(raw,via):
        if not isinstance(raw,str) or not raw.strip():return
        path=Path(raw)
        if not path.is_absolute():
            unavailable.append({'path':raw,'via':via,'reason':'relative_project_path'});return
        try:resolved=path.resolve(strict=True)
        except (OSError,RuntimeError):
            unavailable.append({'path':raw,'via':via,'reason':'project_unavailable'});return
        if not resolved.is_dir():
            unavailable.append({'path':raw,'via':via,'reason':'project_not_directory'});return
        if resolved.is_relative_to(home) and not excluded_at(resolved.relative_to(home).as_posix(), exclusions):
            return  # already captured inside this agent's own data
        if reserved_project(resolved, desktop_home, home):
            unavailable.append({'path':raw,'via':via,'reason':'desktop_profile'});return
        if any(resolved.is_relative_to(standard[key]) for key in ('code', 'application')):return
        key=os.path.normcase(str(resolved))
        value=candidates.setdefault(key,{'path':str(resolved),'via':[]})
        if via not in value['via']:value['via'].append(via)
    mounts=(cfg.get('sandbox') or {}).get('mounts') or []
    for item in mounts:
        candidate(item if isinstance(item,str) else item.get('path') if isinstance(item,dict) else '', 'sandbox.mounts')
    tasks=home/'memory/.forge/tasks'
    if tasks.is_dir():
        for path in sorted(tasks.glob('*/task.json')):
            try:
                if path.stat().st_size>1024*1024:raise ValueError('oversized_task')
                value=json.loads(path.read_text(encoding='utf8'))
                if not isinstance(value,dict):raise ValueError('invalid_task')
                # Device/host bindings are not portable evidence that a path is
                # on this computer, even if its text resembles a local path.
                if value.get('device_id') or value.get('scope') in ('host','windows') or value.get('root_binding'):
                    unavailable.append({'path':str(value.get('root') or ''),'via':str(path.relative_to(home)),
                                        'reason':'bound_project_requires_mapping'});continue
                candidate(value.get('root'),'forge:'+path.parent.name)
            except (OSError,ValueError) as error:
                unavailable.append({'path':str(path.relative_to(home)),'reason':type(error).__name__})
    scanned=[]
    for root in roots:
        value=inventory(root['path'], desktop_data=desktop_home is not None and root['kind']=='data')
        scanned.append({**value,'kind':root['kind']})
        for link in value['links']:
            if link['target']:candidate(link['target'],root['kind']+':'+link['path'])
    return {'format':'helene.carry.scope.v1','roots':scanned,'projects':list(candidates.values()),
            'unavailable':unavailable,'complete':not unavailable and not candidates and
            all(not row['errors'] and not row['special'] and not row['links'] and
                all(git['kind']=='directory' for git in row['git']) for row in scanned)}
