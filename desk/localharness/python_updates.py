"""Python desktop updates: download beside Helene, apply into its working folder."""
import sys
import hashlib
import ipaddress
import json
import os
if __package__:
    from .windows_paths import Path, wide
else:
    from windows_paths import Path, wide
import re
import subprocess
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
import threading

_update_guard = threading.Lock()
_update_targets = set()
_waiting_updates = {}

def update_agent_request(owner):
    from .desktop_update_request import status
    from .authored_baseline import capabilities
    value=status(owner.current().tree)
    return {**value,**capabilities(owner.root),
            'proposal_current':value.get('program')==str(owner.root.resolve()) and value.get('from_version')==version(owner.root)}

def update_agent_confirm(owner,id,sourceMode=None):
    from .desktop_update_request import request
    return request(owner.current().tree,'confirm',root=owner.root,identity=id,source_mode=sourceMode,by='window')


def cancel_waiting(owner, identity=None):
    """Revoke only a pending review continuation, never interrupt a file switch."""
    target = os.path.normcase(str(owner.root.resolve()))
    with _update_guard:
        pending = _waiting_updates.get(target)
        if pending is None or (identity is not None and identity != pending[0]):
            return False
        pending[1].set()
        return True


def update_cancel(owner, id=None):
    from . import desktop_update_request as jobs
    tree = owner.current().tree
    job = jobs.status(tree)
    if id is not None:
        if id and job.get('state') not in jobs.ACTIVE and cancel_waiting(owner, id):
            return {'ok': True, 'id': id, 'cancel_requested': True}
        if not id or job.get('id') != id:
            raise ValueError('No matching active job')
        # The exact job's cancellation predicate observes the marker. Do not
        # signal the installation-wide legacy waiter for another profile.
        result = jobs.request(tree, 'cancel', root=owner.root, identity=id, by='observer')
        return {'ok': True, 'id': id, 'cancel_requested': True, 'job_state': result['state']}
    if job.get('state') in jobs.ACTIVE:
        jobs.request(tree, 'cancel', root=owner.root, identity=job['id'], by='window')
        cancel_waiting(owner)
        return {'ok': True, 'id': job['id'], 'cancel_requested': True}
    if not cancel_waiting(owner):
        raise RuntimeError('Ожидание ревью уже завершено; переключение версии не прерывается.')
    return {'ok': True}


def update_reset(owner, id):
    from .desktop_update_request import request
    result = request(owner.current().tree, 'reset', root=owner.root, identity=id, by='window')
    return {'ok': True, 'id': result['id']}


def _controls(job, stage):
    from . import desktop_update_request as jobs
    stopping = bool(job.get('cancel_requested') or jobs.cancelled(job['tree'], job['id']))
    cancellable = stage in ('attention', 'waiting_review', 'waiting_agent') or jobs.download_only(job)
    return {**jobs.download_actions(job), 'cancel_requested': stopping,
            'can_cancel': bool(job['state'] in jobs.ACTIVE and cancellable and not stopping)}


def _download_counters(root, job):
    from . import program_state, update_transfer
    from .update_progress import status
    # The final progress publication may be missing after a process exit.
    # Receipt and cache are optional evidence, never an admission condition.
    try:
        measured = status(root, operation_id=job['id']) or {}
    except (OSError, ValueError):
        measured = {}
    counters = {}
    if measured.get('stage') == 'downloading':
        counters = {k: measured[k] for k in ('asset', 'bytes', 'total_bytes') if k in measured}
    url = job.get('download_url')
    if not isinstance(url, str):
        return counters
    try:
        name = _archive_name(root, urllib.parse.urlsplit(url))
        if counters.get('asset', name) == name:
            target = program_state.directory(root, 'downloads', create=False) / name
            size = update_transfer.partial_size(target, job.get('download_sha256') or job.get('resolved_download_sha256'))
            if size is not None:
                counters.update(asset=name, bytes=size)
    except (OSError, ValueError):
        return counters  # Cannot establish a newer checkpoint. Keep the measured one.
    return counters


def update_progress(owner):
    from .update_progress import status
    from .desktop_update_request import download_only, status as job_status
    tree=owner.current().tree
    job=job_status(tree)
    incoming=False
    if job.get('id') and job.get('tree')==str(tree.resolve()):
        from .desktop_update_request import incoming_reference,path as job_path
        from .package_notice import read
        reference=read(incoming_reference(owner.root))
        incoming=(reference.get('id')==job['id'] and reference.get('path')==str(job_path(tree).resolve())
            and reference.get('program')==job.get('program') and reference.get('incoming')==str(owner.root.resolve()))
    current=(job.get('program')==str(owner.root.resolve()) and job.get('from_version')==version(owner.root))
    if job.get('id') and job.get('tree')==str(tree.resolve()) and (current or incoming):
        if job['state'] == 'cancelled' and job.get('dismissed_at'):
            return None
        # Admission owns the identity for downloads too. An old cancelled
        # overview must never hide a new failure or prevent closing that job.
        # A proposal is not work, even if its recorded phase is 'requested'.
        project_state = job['state'] in ('awaiting','declined','cancelled','attention','superseded','completed')
        value=(None if project_state else
            status(owner.root) if incoming else status(owner.root,operation_id=job['id']))
        if incoming and value and value.get('stage') in ('', 'downloading'):
            # A switched programme can report native installer progress, but
            # its latest download does not belong to the incoming handoff.
            value = None
        if value:
            if incoming:value={**value,'receipt_id':value['id'],'id':job['id']}
            if job.get('operation')!='restore_upstream':
                from .source_update_activity import activity
                try:
                    current=activity(tree)
                    if current is not None and current.get('parent_job_id')==job['id']:
                        value={**value,'source_update':current}
                except (OSError,ValueError,KeyError,TypeError):pass
            return {**value, 'job_state':job['state'], **_controls(job, value['stage'])}
        stage=job['state'] if project_state else job.get('phase',job['state'])
        restoring=job.get('operation')=='restore_upstream'
        noun='Восстановление' if restoring else 'Обновление'
        labels={'confirmed':'Задание принято','running':'Подготавливаю восстановление' if restoring else 'Подготавливаю обновление',
                'cancelled':noun+' отменено','attention':noun+' требует внимания',
                'superseded':'Прежнее задание заменено','completed':noun+' завершено'}
        controls = _controls(job, stage)
        details = {key: job[key] for key in ('error_code', 'http_status') if key in job}
        if controls['can_reset']:
            details.update(_download_counters(owner.root, job))
        return {**details, **controls, 'id':job['id'],'target':str(owner.root.resolve()),'stage':stage,
                'job_state':job['state'],'label':labels.get(job['state'],noun+' · '+job['state']),
                'error':job.get('error','')}
    value = status(owner.root)
    # An unbound pointer can outlive a legacy IPC download or belong to a
    # different profile. Only an admitted job above owns a download. Leave
    # the shared receipt untouched for its owner and any subsequent install.
    if value and value.get('stage') in ('', 'downloading'):
        value = None
    if download_only(job):
        # A carried profile may retain a request for another programme.
        if not value or value.get('id') == job.get('id'):
            return None
    if value:
        from .source_update_activity import activity
        try:
            current = activity(owner.current().tree)
            if current is not None:
                value = {**value, 'source_update': current}
        except (OSError,ValueError,KeyError,TypeError):pass
    if job.get('state') != 'none' and (not value or value.get('id') == job['id']):
        # A previous installation's last phase is historical, not a live
        # progress report. Its actions are not bound to this installation.
        return {'id':job['id'], 'stage':job['state'], 'job_state':job['state'],
                'can_cancel':False, 'can_resume':False, 'can_reset':False,
                'label':'Обновление · '+job['state'],'error':job.get('error','')}
    return value


def update_start(owner, url, sha256=None, sourceMode=None):
    from .desktop_update_request import admit_download
    return admit_download(owner, url, sha256, sourceMode)


def update_resume(owner,id):
    from . import desktop_update_request as jobs
    from . import owner_stop
    if getattr(owner, 'exiting', False) or owner.stop.is_set() or owner_stop.stopped():
        raise InterruptedError('Owner stopped update')
    return jobs.request(owner.current().tree,'resume',root=owner.root,identity=id,by='window')



EXTENSION_ASSETS = {'xtts':('Helene-components-xtts-model.zip','Helene-components-xtts-runtime.zip'),
                    'whisper':('Helene-components-whisper.zip',)}
COMPONENTS = tuple(name for names in EXTENSION_ASSETS.values() for name in names)


def installed_extensions(root):
    """Keep the owner's current choices on update; wizard defaults apply only once."""
    root=Path(root)
    from .component_store import path
    return [name for name,selected in (('xtts',path(root,'components/xtts')),('whisper',path(root,'voice')/'site-packages'))
            if selected.is_dir() or (name=='xtts' and path(root,'voice-xtts').is_dir()) or (name=='whisper' and any((root/'runtime'/site/'faster_whisper').is_dir() for site in ('','Lib/site-packages')))]


def asset_sha(url):
    secure_url(url)
    if not url.startswith('https://'):raise ValueError('Release hashes require HTTPS')
    parsed=urllib.parse.urlsplit(url)
    address=urllib.parse.urlunsplit(parsed._replace(path=parsed.path+'.sha256'))
    with download_http().open(address,timeout=30) as response:
        text=response.read(4096).decode('ascii').split()
    if not text or not re.fullmatch('[0-9a-fA-F]{64}',text[0]):raise ValueError('Invalid release SHA256')
    return text[0].lower()


def download_http():
    from .tls_context import default_context
    class SecureRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,req,fp,code,msg,headers,newurl):
            if urllib.parse.urlsplit(newurl).scheme!='https':raise ValueError('Update redirect must remain HTTPS')
            secure_url(newurl)
            return super().redirect_request(req,fp,code,msg,headers,newurl)
    return urllib.request.build_opener(SecureRedirect(),urllib.request.HTTPSHandler(context=default_context()))


def secure_url(value):
    parsed=urllib.parse.urlsplit(value.strip())
    if parsed.username or parsed.password or not parsed.hostname:raise ValueError('Invalid server URL')
    local=parsed.hostname in ('localhost','127.0.0.1','::1') or parsed.hostname.endswith('.local')
    try:local=local or ipaddress.ip_address(parsed.hostname).is_private
    except ValueError:pass
    if parsed.scheme!='https' and not (parsed.scheme=='http' and local):raise ValueError('Use HTTPS for public servers')
    return value.strip()


def request_json(url,headers=None):
    secure_url(url)
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*a,**kw):return None
    http=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    with http.open(urllib.request.Request(url,headers=headers or {}),timeout=15) as response:
        return json.load(response)


def version(root):
    path=root/'python-app.json'
    value=json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    return value.get('version','1.9.0')


def parts(value):
    text=value.strip().lstrip('vV')
    matched=re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:[-.]([A-Za-z0-9.]+))?',text)
    if not matched:raise ValueError('Unrecognized release version')
    numeric=tuple(int(v) for v in matched.groups()[:3])
    suffix=matched[4]
    prerelease=tuple((0,int(v)) if v.isdecimal() else (1,v.lower()) for v in suffix.split('.')) if suffix else ()
    return (*numeric, 0 if suffix else 1, prerelease)


def update_check(owner,url):
    value=request_json(url)
    latest=value.get('version') or value.get('tag_name','')
    current=version(owner.root)
    assets=value.get('assets',[])
    from .python_platform import asset_name, target, distribution
    name=asset_name(latest.lstrip('vV'),target(owner.root),distribution(owner.root))
    candidates=[a for a in assets if a.get('name')==name]
    asset=candidates[0] if len(candidates)==1 else {}
    address=value.get('url') if value.get('version') else asset.get('browser_download_url',value.get('html_url',''))
    notes=value.get('notes') or value.get('body','')
    sha=str(value.get('sha256') or asset.get('digest','')).removeprefix('sha256:')
    if sha and not re.fullmatch('[a-fA-F0-9]{64}',sha):raise ValueError('Invalid update feed SHA256')
    if not sha and asset:
        for line in notes.splitlines():
            if asset['name'] in line:
                found=re.search(r'\b[0-9a-fA-F]{64}\b',line)
                if found:sha=found[0].lower();break
    return {'current':current,'latest':latest.lstrip('vV'),'newer':parts(latest)>parts(current),
            'url':address,'notes':next((s.strip() for s in notes.splitlines() if s.strip() and not s.startswith('#')),'')[:200],'sha256':sha}


def release_endpoint(owner, selected_version='latest'):
    """Use the existing per-agent update.url; stable defaults stay unchanged."""
    from .essential_backup import load
    configured = str((load(owner.current().config).get('update') or {}).get('url') or '').strip()
    default = 'https://api.github.com/repos/josephsteuerjr/praxis/releases/latest'
    endpoint = secure_url(configured or default)
    if selected_version != 'latest':
        parts(selected_version)
        parsed = urllib.parse.urlsplit(endpoint)
        if parsed.hostname == 'api.github.com' and parsed.path.endswith('/releases/latest'):
            endpoint = urllib.parse.urlunsplit(parsed._replace(path=parsed.path.removesuffix('/latest')+'/tags/v'+selected_version.lstrip('vV')))
        else:
            raise ValueError('This configured feed exposes latest only; choose a version-specific feed explicitly')
    return endpoint


def _download(url, target, expected='', progress=None):
    secure_url(url)
    if not url.startswith('https://'):raise ValueError('Update archives require HTTPS')
    expected=expected.removeprefix('sha256:').lower()
    if expected and not re.fullmatch('[a-f0-9]{64}',expected):raise ValueError('Invalid SHA256')
    target=Path(target)
    from .update_transfer import download
    return download(download_http, url, target, expected, progress)


def _archive_name(root, parsed):
    name=Path(urllib.parse.unquote(parsed.path)).name
    from .python_platform import asset_name, target, distribution
    selected=target(root)
    flavor=distribution(root)
    ending=asset_name('',selected,flavor).removeprefix('Helene-')
    release=name[len('Helene-'):-len(ending)] if name.startswith('Helene-') and name.endswith(ending) else ''
    if not re.fullmatch(r'\d+\.\d+\.\d+(?:[-.][A-Za-z0-9.]+)?',release) or name != asset_name(release,selected,flavor):
        raise ValueError('Expected an update archive for this application target')
    return name


def update_download(owner,url,sha256=None,extensions=None):
    parsed=urllib.parse.urlsplit(url)
    name=_archive_name(owner.root, parsed)
    from . import program_state
    folder=program_state.directory(owner.root,'downloads')
    from .update_progress import Progress
    job = getattr(owner, 'update_job', None)
    operation=job['id'] if job else uuid.uuid4().hex
    report=None if getattr(owner,'prefetch_only',False) else Progress(program_state.progress(owner.root,operation),
        operation,owner.root,event=owner.event,cancelled=getattr(owner, 'update_cancelled', None) if job else None)
    if report:report.phase('downloading')
    selected=installed_extensions(owner.root) if extensions is None else extensions
    if not isinstance(selected,list) or any(s not in EXTENSION_ASSETS for s in selected):raise ValueError('Unknown extension selection')
    progress=report or getattr(owner,'prefetch_progress',None)
    if not sha256:
        sha256 = asset_sha(url)
        if job and job.get('download_url') == url:
            from .desktop_update_request import checkpoint
            checkpoint(owner, job, resolved_download_sha256=sha256)
    result=_download(url,folder/name,sha256,progress)
    components=[]
    cache=folder/'components'/name.removesuffix('.zip');cache.mkdir(parents=True,exist_ok=True)
    from . import component_downloads
    manifest=component_downloads.incoming(result['path'])
    if manifest is not None:
        changed=component_downloads.changed_extensions(owner.root,manifest,selected) if extensions is None else selected
        components=component_downloads.fetch(owner.root,manifest,changed,progress)
    else:
        # Old packages have no map. Only that legacy format uses same-tag URLs.
        for component in dict.fromkeys(n for s in selected for n in EXTENSION_ASSETS[s]):
            component_url=urllib.parse.urlunsplit(parsed._replace(path=parsed.path.rsplit('/',1)[0]+'/'+component))
            components.append(_download(component_url,cache/component,asset_sha(component_url),progress))
    receipt=folder/(name+'.download.json')
    from .package_notice import write
    write(receipt,{'archive':result,'components':components,'extensions':selected,
                   'progress':str(report.path) if report else ''})
    if report:report.save()
    result['components']=components
    return result


def _extract(archive, destination, progress=None, prefix='Helene/', *, verify=True):
    from .parallel_files import extract
    return extract(archive,destination,progress,prefix,verify=verify)


def update_install(owner,path,forceExtensions=False,sourceMode=None):
    if forceExtensions:
        raise ValueError('Incompatible-extension override is obsolete; resolve compatibility before ordinary Update')
    target=os.path.normcase(str(owner.root.resolve()))
    with _update_guard:
        if target in _update_targets:
            raise RuntimeError('Python update is already preparing or handed off for this installation')
        _update_targets.add(target)
    try:
        result = _update_install(owner,path,forceExtensions,sourceMode)
        if isinstance(result, dict) and result.get('state') in {'needs_resolution', 'cancelled'}:
            with _update_guard:_update_targets.discard(target)
        return result
    except BaseException:
        with _update_guard:_update_targets.discard(target)
        raise


def await_admission(child, staging, target, timeout=15, *, receipt_name=None):
    """A created process is not admitted. Keep the old owner until its helper
    proves the target lease, before waiting for that owner's exit.
    """
    name = receipt_name or 'updater-admitted.json'
    if Path(name).name != name:raise ValueError('Updater admission name leaves staging')
    receipt=Path(staging)/name;deadline=time.monotonic()+timeout
    try:
        while True:
            if receipt.is_file():
                value=json.loads(receipt.read_text(encoding='utf-8'))
                if value.get('pid')!=child.pid or Path(value.get('target','')).resolve()!=Path(target).resolve():
                    raise ValueError('Updater admission identity differs')
                if value.get('birth') is not None:
                    from .session_host import process_state
                    if process_state(value) != 'alive':
                        raise ValueError('Updater admission process birth is not current')
                if value.get('process_exit_allowed'):
                    from .session_host import process_state
                    job=json.loads(Path(value['job_path']).read_text(encoding='utf-8'))
                    if (process_state(value.get('durable_owner') or {})!='alive' or job.get('id')!=value.get('job_id')
                            or job.get('admission')!=value.get('durable_owner')):
                        raise ValueError('Legacy handoff has no current durable process owner')
                return value
            if child.poll() is not None:raise RuntimeError('Updater refused admission; previous application remains open')
            if time.monotonic()>=deadline:raise TimeoutError('Updater admission was not confirmed; previous application remains open')
            time.sleep(.05)
    except BaseException:
        if child.poll() is None:
            child.terminate();child.wait(timeout=5)
        raise


def _update_install(owner,path,forceExtensions=False,sourceMode=None):
    archive=Path(path).resolve(strict=True)
    from . import program_state
    from .desktop_layout import portable
    desktop=portable(owner.root)
    if desktop:
        from .authored_baseline import mode
        sourceMode=mode(owner.root,sourceMode)
    folder_switch=sourceMode=='clean' or desktop
    folder=program_state.directory(owner.root,'downloads')
    if archive.suffix.lower()!='.zip' or not archive.is_file():
        raise ValueError('Choose a Hélène update ZIP')
    job = getattr(owner, 'update_job', None)
    operation=job['id'] if job else uuid.uuid4().hex
    if job and job.get('staging'):
        destination=Path(job['staging'])
    else:
        destination=(program_state.staging(owner.root,operation,folder_switch=True)
                     if folder_switch else program_state.staging(owner.root,operation))
    if job and job.get('release_move') is not None:
        if not folder_switch or not job.get('staging'):
            raise ValueError('Durable update staging identity differs')
        destination=program_state.resume_release(owner.root,destination,operation,job['release_move'])
    if program_state.temporary_stage(owner.root,destination):
        if destination.name not in ('.helene-update-'+operation,'Helene-update-'+operation):
            raise ValueError('Durable update staging identity differs')
    elif not folder_switch or program_state.release_operation(owner.root,destination)!=operation:
        raise ValueError('Durable update staging identity differs')
    if folder_switch:
        from .clean_update import roots
        roots(owner.root,destination/'Helene')
    receipt_path=program_state.helper_directory(destination/'Helene')/'extraction.json'
    resumed = bool(job and job.get('staging') and receipt_path.is_file())
    if job and not resumed and job.get('release_move') is not None:
        raise ValueError('Retained extraction does not match the admitted package')
    if not resumed:destination.mkdir()
    if job:
        from .desktop_update_request import checkpoint
        checkpoint(owner, job, staging=str(destination), phase='preparing' if resumed else 'unpacking',release_move=None)
    from .update_progress import Progress
    progress=Progress(program_state.progress(owner.root,operation),operation,owner.root,event=owner.event)
    if resumed:
        from .package_notice import read
        state = read(receipt_path)
        if state.get('archive_sha256') != job['archive_sha256']:
            raise ValueError('Retained extraction does not match the admitted package')
        return _prepare_handoff(owner, destination, state['verified'], progress, forceExtensions, sourceMode)
    archives=[archive]
    receipt=archive.with_name(archive.name+'.download.json')
    if receipt.is_file():
        value=json.loads(receipt.read_text(encoding='utf-8'))
        # An admitted job already has its own receipt. The cache may have been
        # written by another profile; do not attach to it or unlink our own.
        if value.get('progress') and not job:
            previous=Path(value['progress']).resolve()
            if not program_state.progress_belongs(owner.root,previous):
                raise ValueError('Download progress receipt differs')
            downloaded=Progress(previous,target=owner.root)
            if downloaded.value['stage'] not in ('completed','failed','needs_resolution'):
                progress.path.unlink()
                progress=downloaded
                progress.event=owner.event
                progress.pin()
        rows=[value['archive'],*value['components']]
        cache=folder/'components'/archive.name.removesuffix('.zip')
        from . import component_downloads
        manifest=component_downloads.incoming(archive)
        pinned={component_downloads.cache_name(a):a for a in component_downloads.select(manifest,value['extensions'])} if manifest else {}
        def valid_component(row):
            candidate=Path(row['path']).resolve()
            if manifest:
                record=pinned.get(candidate.name)
                return candidate.parent in (component_downloads.cache_dir(owner.root).resolve(),owner.root.resolve()/'downloads') and record is not None and row.get('sha256')==record['sha256'] and row.get('bytes')==record['size']
            legacy=owner.root.resolve().parent/'.helene-downloads'/archive.name.removesuffix('.zip')
            return candidate.parent in (cache,legacy) and candidate.name in COMPONENTS
        if Path(rows[0]['path']).resolve()!=archive or any(not valid_component(r) for r in rows[1:]):
            raise ValueError('Download receipt paths differ')
        for row in rows if sourceMode!='clean' else ():
            candidate=Path(row['path'])
            with candidate.open('rb') as source:actual=hashlib.file_digest(source,'sha256').hexdigest()
            if actual!=row['sha256']:raise ValueError('Downloaded archive changed: '+candidate.name)
        archives=[Path(r['path']) for r in rows]
    else:
        # A manually downloaded base ZIP is a complete application. Optional
        # components already installed in the working root remain there.
        pass
    verified={}
    try:
        progress.phase('unpacking',staging=str(destination))
        from . import prepared_update
        if not job or not prepared_update.take(owner.root,destination,archives,job['archive_sha256']):
            for item in archives:
                verified.update(_extract(item,destination,progress,verify=sourceMode!='clean'))
        extraction={'archive_sha256':job['archive_sha256'],'verified':verified} if job else None
        scratch=destination
        if folder_switch:
            from .python_platform import require_runtime
            require_runtime(destination/'Helene',owner.root)
            if desktop != portable(destination/'Helene'):
                from .portable_update import MANUAL
                raise ValueError(MANUAL)
            destination=program_state.release_stage(owner.root,destination,operation,owner=owner,extraction=extraction)
        if job:
            if destination==scratch:
                from .package_notice import write
                write(destination/'extraction.json',extraction)
            checkpoint(owner, job, staging=str(destination), phase='staged',release_move=None)
        return _prepare_handoff(owner,destination,verified,progress,forceExtensions,sourceMode)
    except BaseException as exc:
        progress.phase('failed',error=str(exc),previous_application_open=True)
        raise


def _prepare_handoff(owner,destination,verified,progress,forceExtensions,sourceMode=None):
    new_root=destination/'Helene'
    from . import portable_update
    desktop=portable_update.selected(owner.root,new_root)
    _wait_pause(owner,progress,source_mode=sourceMode)
    if sourceMode=='clean':
        if forceExtensions:raise ValueError('Incompatible-extension override is obsolete')
        from . import clean_update
        from .python_source_updater import prepare_install
        from .python_platform import require_runtime
        from .update_process import interpreter_for
        from python_migrate import installation_lock
        require_runtime(new_root,owner.root)
        job=getattr(owner,'update_job',None)
        if job:
            from .desktop_update_request import checkpoint,bind_incoming
            bind_incoming(job,new_root);checkpoint(owner,job,phase='preparing',staging=str(destination))
        with installation_lock(owner.root):
            clean_update.choose(owner.root,new_root)
            if desktop:portable_update.prepare(owner.root,new_root,progress,mode='clean')
            else:prepare_install(owner.root,new_root,progress=progress,
                attached_data=getattr(owner,'migration_data',None),folder_switch=True)
        _wait_pause(owner,progress,source_mode='clean')
        return _launch_handoff(owner,destination,new_root,interpreter_for(new_root),progress)
    from .portable_app_publication import recover
    recover(new_root)
    from . import source_admission
    if source_admission.activate(new_root):
        verified = source_admission.current_proofs(verified, new_root)
    # Ordinary Update belongs to the selected agent/session host. The migration
    # wizard is never a parallel owner of this work.
    job = getattr(owner, 'update_job', None)
    if job:
        from .desktop_update_request import checkpoint,bind_incoming
        bind_incoming(job,new_root)
        checkpoint(owner, job, phase='preparing', staging=str(destination))
    predicate = getattr(owner, 'update_cancelled', None)
    cancellation = _Cancellation(predicate) if predicate else None
    review_binding,interpreter=prepare_code(owner.root,new_root,progress,sourceMode,forceExtensions,cancelled=cancellation,
        require_review=sourceMode=='preserve')
    _wait_pause(owner,progress,source_mode=sourceMode)
    # No old window closes on preparation failure. The helper independently
    # reacquires the lease and binds the snapshot identity before admission.
    # Full mutable-byte validation follows old-owner exit, before any replacement.
    from python_migrate import installation_lock
    from .python_source_updater import prepare_install
    with installation_lock(owner.root):
        if desktop:portable_update.prepare(owner.root,new_root,progress,mode='preserve')
        else:prepare_install(owner.root,new_root,verified=verified,progress=progress,
                        attached_data=getattr(owner,'migration_data',None))
        if review_binding is not None:
            from .package_notice import read
            from .program_state import operation_root
            final = read(operation_root(new_root) / 'code-transition-plan.json')
            if [(row['source'], row['directory']) for row in final['plans']] != review_binding:
                raise ValueError('Состав обновления изменился после ревью. Старая версия остаётся открытой.')
    return _launch_handoff(owner, destination, new_root, interpreter, progress)


def _wait_pause(owner,progress=None,*,source_mode=None):
    from . import owner_stop
    from .desktop_update_request import status as job_status
    if source_mode=='clean':
        from . import session_exit
        cancelled=getattr(owner,'update_cancelled',None)
        stop=getattr(owner,'stop',None)
        if (getattr(owner,'exiting',False) or (stop is not None and stop.is_set())
                or owner_stop.stopped() or session_exit.requested(owner.root)
                or (cancelled and cancelled())):raise InterruptedError('Owner stopped clean update preparation')
        return
    job=getattr(owner,'update_job',None)
    if not job:return
    marker=Path(job['tree'])/'memory/.control/autonomy-paused.json'
    announced=False
    while (marker.exists() and job.get('source_mode')!='clean') or job_status(job['tree']).get('state')=='paused':
        cancelled=getattr(owner,'update_cancelled',None)
        if owner_stop.stopped() or (cancelled and cancelled()):raise InterruptedError('Owner stopped paused update')
        if progress and not announced:
            progress.phase('paused',message='Задание сохранено до явного продолжения владельцем');announced=True
        time.sleep(.1)


class _Cancellation:
    """Event-shaped adapter over the durable owner intent and local Stop."""
    def __init__(self, predicate):
        self.event = threading.Event()
        self.predicate = predicate
    def is_set(self):
        return self.event.is_set() or self.predicate()
    def set(self):
        self.event.set()
    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.is_set() and time.monotonic() < deadline:
            self.event.wait(min(.1, max(0, deadline-time.monotonic())))
        return self.is_set()


def prepare_code(old,new_root,progress,sourceMode=None,forceExtensions=False,cancelled=None,require_review=False,resolution_owner='agent'):
    """The incoming hand is temporarily attached to the existing agent."""
    if sourceMode=='clean':
        if forceExtensions:raise ValueError('Incompatible-extension override is obsolete')
        if cancelled is not None and cancelled.is_set():raise InterruptedError('Owner stopped clean update')
        from .clean_update import choose
        from .python_platform import require_runtime
        from .update_process import interpreter_for
        choose(old,new_root);require_runtime(new_root,old)
        return None,interpreter_for(new_root)
    from .legacy_update_tool import provide
    from .agent_source_update import AgentResolutionUnavailable
    from . import update_source
    from .package_notice import write
    from .authored_baseline import mode as eligible
    sourceMode=eligible(old,sourceMode)
    require_review = require_review or sourceMode == 'preserve'
    try:
        try:
            return _prepare_code(old,new_root,progress,sourceMode,forceExtensions,cancelled,require_review,resolution_owner)
        except AgentResolutionUnavailable:
            if sourceMode=='clean':raise
            progress.phase('agent_tools')
            with provide(old,new_root):
                return _prepare_code(old,new_root,progress,sourceMode,forceExtensions,cancelled,require_review,resolution_owner)
    except AgentResolutionUnavailable:
        write(update_source.unavailable(new_root),update_source.identity(old,new_root))
        raise


def _prepare_code(old,new_root,progress,sourceMode=None,forceExtensions=False,cancelled=None,require_review=False,resolution_owner='agent'):
    """Shared native-migration/update merge and incoming-panel preparation."""
    old,new_root=Path(old).resolve(),Path(new_root).resolve()
    from .authored_baseline import mode as eligible
    sourceMode=eligible(old,sourceMode)
    if forceExtensions:
        raise ValueError('Incompatible-extension override is obsolete')
    from . import update_source
    resolution_runtime=os.environ.get('HELENE_SOURCE_UPDATE_RUNTIME')
    if resolution_runtime:
        from .source_update_host import verified_runtime
        verified_runtime(Path(resolution_runtime))
    update_source.select(old,new_root,sourceMode,by='window',require_review=require_review,
        resolution_owner=resolution_owner,resolution_runtime=resolution_runtime)
    if not (new_root/'python-app.json').is_file() or not (new_root/'app/python_app.py').is_file():
        raise ValueError('Update ZIP must contain Helene Python application')
    from .python_platform import require_runtime
    require_runtime(new_root,old if (old/'python-app.json').is_file() else None)
    from .update_process import interpreter_for
    interpreter=interpreter_for(new_root)
    if not interpreter.is_file():raise ValueError('Python application runtime is missing')
    from .update_extensions import check
    progress.phase('extensions')
    check(old, new_root, force=forceExtensions)
    from .code_transition import preflight
    progress.phase('code')
    from .agent_source_update import AgentResolutionUnavailable
    try:
        source_plan = ({'state':'ready','plans':[]} if sourceMode=='clean'
                       else preflight(old, new_root, notify=False))
    except AgentResolutionUnavailable:
        from .package_notice import write
        write(update_source.unavailable(new_root),update_source.identity(old,new_root))
        raise
    review_binding = None
    if source_plan['state'] != 'ready':
        from .source_update_host import review
        from . import update_profile, code_transition
        def selected():
            value = update_profile.selection(old)
            value['settings'].pop('window-preferences.json', None)
            return value
        before_review = selected()
        cancelled = cancelled or threading.Event()
        target = os.path.normcase(str(old.resolve()))
        receipt = getattr(progress, 'value', None)
        waiter = (receipt.get('id') if isinstance(receipt, dict) else None, cancelled)
        with _update_guard:
            _waiting_updates[target] = waiter
        try:
            from .agent_source_update import AgentResolutionPending
            from .package_notice import read
            while True:
                progress.phase('waiting_agent',message='Агент совмещает правки в отдельной копии. После проверки обновление продолжится.')
                try:
                    review(old, new_root, source_plan['plans'], progress, cancelled)
                    break
                except AgentResolutionPending:
                    if cancelled.is_set():raise RuntimeError('Owner cancelled update review')
                    while any(read(Path(row['directory'])/'pipeline.json').get('state')=='waiting_agent'
                              for row in source_plan['plans']):
                        if cancelled.wait(.5):raise RuntimeError('Owner cancelled the update before agent resolution')
        except BaseException:
            from . import source_update
            from .package_notice import read,write
            for row in source_plan['plans']:
                directory=Path(row['directory']);operation=read(directory/'pipeline.json')
                if operation.get('resolution_owner')!='agent':continue
                if not cancelled.is_set():
                    continue  # a blocked executor/failed check retains this exact job
                source_update._cancel_marker(directory,'Owner cancelled selected-agent update preparation')
                operation.update(state='cancelled',cancel_requested=True)
                source_update._persist(directory,operation)
                request=read(source_update.path(operation['tree']))
                if request.get('id')==directory.name:
                    request['state']='cancelled';write(source_update.path(operation['tree']),request)
            raise
        finally:
            with _update_guard:
                if _waiting_updates.get(target) is waiter:
                    _waiting_updates.pop(target, None)
        if cancelled.is_set():
            raise RuntimeError('Update review was cancelled; previous application remains open')
        code_transition.validate(new_root)
        if selected() != before_review:
            raise ValueError('Settings or selected source changed during update review; retry Update')
        source_plan = preflight(old, new_root, notify=False)
        if source_plan['state'] != 'ready':
            raise RuntimeError(source_plan['message'])
        review_binding = [(row['source'], row['directory']) for row in source_plan['plans']]
        # The isolated material is still pinned to the original click. No
        # download, extraction, or new merge request is needed after approval.
        check(old, new_root, force=forceExtensions)
    return review_binding,interpreter




def _discard_extraction(owner, destination):
    """Retire only this invocation's unused extraction; merge evidence stays."""
    import shutil
    from .update_io import remove_created_file
    destination = Path(destination)
    from .program_state import temporary_stage
    if not temporary_stage(owner.root,destination):
        raise ValueError('Unexpected update extraction directory')
    def readonly(function, path, failure):
        if function is not os.unlink or not isinstance(failure[1], PermissionError):
            raise failure[1]
        remove_created_file(path)
    shutil.rmtree(wide(destination), onerror=readonly)


def _launch_handoff(owner, destination, new_root, interpreter, progress):
    import shutil
    from .update_process import background_flags
    from . import session_exit
    if getattr(owner,'exiting',False) or session_exit.requested(owner.root):
        raise InterruptedError('Owner exited before update handoff')
    from .program_state import helper_directory
    # The clean switch keeps the new programme, unlike the disposable overlay.
    scratch = helper_directory(new_root)
    from .desktop_layout import portable
    helper = new_root/'app/localharness/python_source_updater.py'
    if not portable(new_root):
        helper = Path(shutil.copy2(helper,scratch/'python_source_updater.py'))
    admission_name='updater-admitted-'+uuid.uuid4().hex+'.json'
    argv=[str(interpreter),*(['-B'] if portable(new_root) else []),str(helper),'--old',str(owner.root),'--new',str(new_root),
          '--pid',str(os.getpid()),'--staging',str(destination),
          '--admission-name',admission_name]
    job = getattr(owner, 'update_job', None)
    if job:
        from .desktop_update_request import path as job_path, checkpoint
        write_path = job_path(job['tree'])
        argv.extend(['--job',str(write_path),'--job-id',job['id']])
    browser_mode=job.get('browser_mode',False) if job else getattr(owner,'browser_mode',False)
    if browser_mode:argv.append('--browser')
    # Verified input ZIPs remain a reusable cache, not disposable updater output.
    log=scratch/'update.log'
    with log.open('ab') as output:
        from .update_process import python_launch
        argv,cwd=python_launch(argv,destination)
        child=subprocess.Popen(argv,executable=argv[0],cwd=cwd,stdin=subprocess.DEVNULL,
            stdout=output,stderr=subprocess.STDOUT,
            creationflags=background_flags(),
            start_new_session=os.name!='nt')
    admitted = await_admission(child,scratch,owner.root,receipt_name=admission_name)
    if job:
        checkpoint(owner, job, phase='handoff', helper=admitted)
    predicate = getattr(owner, 'update_cancelled', None)
    def exit_old():
        if getattr(owner,'exiting',False) or session_exit.requested(owner.root):return
        if predicate and predicate():
            return
        if getattr(owner, 'session_host', False):
            from .session_host import retire_observers
            retire_observers(owner.root)
        # The calling Controller owns the supervisor's data leases. Release
        # them through its normal checked teardown before an external migration
        # census (which excludes this PID) can require those leases to be free.
        owner.close()
        if getattr(owner,'bootstrap',False):
            from . import migration_lifecycle
            migration_lifecycle.stop(owner.root)
            migration_lifecycle.quiescent(owner.root)
        os._exit(0)
    timer=threading.Timer(2,exit_old);timer.daemon=True;timer.start()
    return {'dir':str(owner.root),'updater_pid':child.pid,'log':str(log),
            'old_install_retained':True,'staging':str(destination),'progress':str(progress.path),
            'operation_id':progress.value['id']}


def update_background(owner):
    from .prepared_update import status
    return status(owner)
