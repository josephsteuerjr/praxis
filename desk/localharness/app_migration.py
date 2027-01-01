"""Data-preserving handoff from an existing installation to the Python app.

The update asset can call this after unpacking its embedded runtime. Discovery
uses each old config's directory, never the new program's relative-path base.
Preparation never deletes the old installation. Retirement is a separate action
following successful startup, and never removes configured data directories.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import uuid
from .windows_paths import Path, wide

from .essential_backup import configs, load, tree_path, snapshot


def preserve_source(source: Path, destination: Path, progress=None, *, source_only=False):
    """Copy executable self-authored bytes and make Git history independent.

    A linked worktree's .git file points outside its directory. Materialize the
    common repository first, then overlay every working byte (including dirty
    and untracked files); never reset or checkout over the agent's changes.
    """
    source,destination=Path(source),Path(destination)
    if not source.is_dir():
        raise FileNotFoundError(source)
    from .component_store import preserve_models
    # Pin the source first; its tiny marker is copied with the agent. Do not
    # precreate destination: git clone/copytree require an absent directory.
    pinned_models = {row['root'] for row in preserve_models(source, source)} if not source_only else set()
    # An OS lease describes a running generation, not the agent's durable
    # state. A copy of `active` would falsely claim ownership in the new tree.
    # Old records remain in the old installation for diagnosis; no source,
    # memory, Git index or owner Stop/pause record is removed.
    ephemeral = {'.desktop-owner.lock', '.python-desktop-status'}
    def ignore(directory, names):
        relative_dir = Path(directory).relative_to(source)
        model_names = [n for n in names if (relative_dir/n).as_posix() in pinned_models]
        if relative_dir.as_posix() == 'memory/.secrets' and not source_only:
            model_names.append('helene-codex-voice-ipc')  # host-only Relay IPC, not an account
        if not source_only and Path(directory).name == 'models':
            from .component_store import export_references
            refs = export_references(Path(directory).parent)['pins']
            model_names += [n for n in names if 'models/'+n in refs]
        if source_only:
            from .source_merge import allowed
            relative = Path(directory).relative_to(source)
            if '.git' in relative.parts:
                return []
            return [n for n in names if n != '.git' and not allowed((relative / n).as_posix())]
        return model_names + [n for n in names if n in ephemeral or n.startswith(('.python-desktop-status.', '.python-window-'))]
    from .parallel_files import copytree
    copied = 0
    progress_lock=threading.Lock()
    def copy_file(src, dst):
        nonlocal copied
        path=Path(src)
        relative=path.relative_to(source)
        if path.parts[-4:] == ('memory','.secrets','fish','api-key'):
            from .fish_speech import _private
            _private(Path(dst),path.read_bytes())
            return str(dst)
        # Model checkpoints are immutable inputs, not authored memory/code.
        # Same-volume links keep both names valid after legacy retirement and
        # avoid another multi-gigabyte copy. Replacement downloads use rename.
        addressed=('blobs' in relative.parts and len(path.name) in (40,64) and
                   all(c in '0123456789abcdef' for c in path.name))
        model=(relative.parts[0]=='models' and (addressed or path.suffix in ('.bin','.pth','.safetensors','.onnx')))
        if model and path.stat().st_dev==Path(dst).parent.stat().st_dev:
            os.link(src,dst);result=str(dst)
        else:
            result = shutil.copy2(src, dst)
        with progress_lock:
            copied += Path(src).stat().st_size
            if progress: progress({'stage':'preserving', 'bytes':copied, 'source':str(source)})
        return result
    if (source / '.git').is_file():
        from .update_process import background_flags
        def git(*args):
            return subprocess.check_output(['git', '-C', str(source), *args],
                                           creationflags=background_flags()).decode('utf-8').strip()
        head = git('rev-parse', 'HEAD')
        subprocess.run(['git', 'clone', '--no-hardlinks', '--no-checkout', str(source), str(destination)],
                       check=True, capture_output=True, creationflags=background_flags())
        subprocess.run(['git', '-C', str(destination), 'update-ref', 'HEAD', head],
                       check=True, capture_output=True, creationflags=background_flags())
        gitdir = Path(git('rev-parse', '--absolute-git-dir'))
        if (gitdir / 'index').is_file():
            shutil.copy2(gitdir / 'index', destination / '.git/index')
            # A split index names an immutable sharedindex.<hash> beside it.
            # The linked-worktree clone does not carry that per-worktree file.
            shared=git('rev-parse','--shared-index-path')
            if shared:
                path=Path(shared)
                if not path.is_absolute():path=source/path
                shutil.copy2(path,destination/'.git'/path.name)
        for path in source.iterdir():
            if path.name == '.git' or path.name in ignore(source, [path.name]):
                continue
            target = destination / path.name
            if path.is_dir() and not path.is_symlink():
                copytree(path, target, symlinks=True, ignore=ignore, copy_function=copy_file)
            elif path.is_symlink():
                target.symlink_to(os.readlink(path), target_is_directory=path.is_dir())
            else:
                copy_file(path, target)
    else:
        copytree(source, destination, symlinks=True, ignore=ignore, copy_function=copy_file)
    return destination


def code_path(config, value):
    code=Path(str(value.get('code') or '../../live'))
    return (code if code.is_absolute() else Path(config).parent/code).resolve()


def retain_attempt_configs(new, note):
    directory=new/'.migration-attempts'/(str(note['id'])+'-'+uuid.uuid4().hex)
    existing=[p for p in configs(new) if p.is_file()]
    if not existing:return
    directory.mkdir(parents=True);write_note(directory,note)
    for config in existing:
        target=directory/config.relative_to(new);target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(config,target)
    for config in existing:config.unlink()


def discover(root: Path, *, path_aliases=None):
    from .desktop_layout import state
    root = root.resolve()
    settings = state(root)
    agents = []
    for config in configs(root):
        if config.is_file():
            value = load(config)
            if path_aliases is not None:
                from .profile_paths import relocate_config
                value = relocate_config(value, path_aliases)
            tree = tree_path(config, value)
            agents.append({"config": str(config), "relative": config.relative_to(settings).as_posix(),
                           "tree": str(tree), "inside_old_install": tree.is_relative_to(root),
                           "value": value, 'code':code_path(config,value)})
    if not agents:
        raise ValueError("No readable Hélène configuration in old installation")
    return {"old_root": str(root), "agents": agents}


def write_note(root, note):
    from .program_state import operation_root
    path=operation_root(root,create=True)/'python-migration.json'
    temporary=path.with_suffix('.tmp')
    with temporary.open('w',encoding='utf-8') as stream:
        stream.write(json.dumps(note,indent=2));stream.flush();os.fsync(stream.fileno())
    from .package_notice import replace_with_retry
    replace_with_retry(temporary,path)
    if os.name != 'nt':
        directory=os.open(path.parent,os.O_RDONLY | os.O_DIRECTORY)
        try:os.fsync(directory)
        finally:os.close(directory)


def refresh_preserved(source:Path,destination:Path,delta:Path,progress=None):
    """Resume a recorded failed copy after both owners stopped, not another clone.

    Equal bytes are reused. Every replaced byte is retained in delta first;
    extra files from the unsuccessful generation are retained there, not merged
    into the selected old owner's message queues or executable source.
    """
    source,destination,delta=map(Path,(source,destination,delta))
    from .app_components import digest
    from .component_store import preserve_models
    pinned = {row['root'] for row in preserve_models(source, destination)}
    def model_item(item):
        relative = item.relative_to(source).as_posix()
        return any(relative == root or relative.startswith(root + '/') for root in pinned)
    ephemeral={'.desktop-owner.lock','.python-desktop-status'}
    def linked(path):return path.is_symlink() or (hasattr(path,'is_junction') and path.is_junction())
    def safe_parent(path,base):
        for relative in path.relative_to(base).parents:
            if linked(base/relative):raise ValueError('Retained copy contains a directory link; inspect it before resuming')
    def ignored(directory,names):
        if Path(directory).relative_to(source).as_posix() == 'memory/.secrets':
            return ['helene-codex-voice-ipc']
        return [n for n in names if model_item(Path(directory)/n) or (Path(directory)==source and (n in ephemeral or n.startswith('.python-desktop-status.')))]
    wanted={p.relative_to(source) for p in source.rglob('*')}
    for item in source.rglob('*'):
        if model_item(item):continue
        if item.is_dir() and not linked(item) and linked(destination/item.relative_to(source)):
            raise ValueError('Retained copy contains a directory link; inspect it before resuming')
    for item in sorted(destination.rglob('*'),key=lambda p:len(p.parts),reverse=True):
        relative=item.relative_to(destination)
        operational=len(relative.parts)==1 and (item.name in ephemeral or item.name.startswith('.python-desktop-status.'))
        original=source/relative
        type_changed=relative in wanted and ((item.is_dir() and not linked(item)) != (original.is_dir() and not linked(original)))
        if relative not in wanted or operational or type_changed:
            saved=delta/relative;safe_parent(saved,delta);saved.parent.mkdir(parents=True,exist_ok=True)
            if item.is_dir() and not linked(item):
                if not any(item.iterdir()):
                    saved.mkdir(parents=True,exist_ok=True)
                    item.rmdir()
            else:item.replace(saved)
    reused=0;copied=0
    def copy_file(src,dst):
        nonlocal reused,copied
        src,dst=Path(src),Path(dst)
        safe_parent(dst,destination)
        expected=digest(src)
        if src.parts[-4:] == ('memory','.secrets','fish','api-key'):
            from .fish_speech import _private
            _private(dst,src.read_bytes());copied+=1
            return str(dst)
        if dst.is_file() and not dst.is_symlink() and src.stat().st_size==dst.stat().st_size and digest(dst)==expected:
            reused+=1
        else:
            if dst.exists() or dst.is_symlink():
                saved=delta/dst.relative_to(destination);safe_parent(saved,delta);saved.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(dst,saved,follow_symlinks=False)
            temporary=dst.with_name('.migration-'+uuid.uuid4().hex+'.part');shutil.copy2(src,temporary)
            if digest(temporary)!=expected:raise IOError('Preserved data copy changed')
            temporary.replace(dst);copied+=1
        if progress:progress({'stage':'preserving','source':str(source),'files':reused+copied,'reused_files':reused,'copied_files':copied})
        return str(dst)
    # copytree recreates symlinks itself; retain the existing link first.
    for item in source.rglob('*'):
        if model_item(item):continue
        if item.is_symlink():
            target=destination/item.relative_to(source)
            if target.is_symlink():
                saved=delta/item.relative_to(source);safe_parent(saved,delta);saved.parent.mkdir(parents=True,exist_ok=True)
                target.replace(saved)
    shutil.copytree(wide(source),wide(destination),dirs_exist_ok=True,symlinks=True,ignore=ignored,copy_function=copy_file)
    return {'reused_files':reused,'copied_files':copied,'prior_delta':str(delta)}


def preservation_roots(found, old_root, *, copy_external=False, include_code=True):
    """One inventory for preservation and platform migration admission."""
    roots=set()
    for row in found['agents']:
        paths=(Path(row['tree']),row['code']) if include_code else (Path(row['tree']),)
        roots.update(p for p in paths if copy_external or p.is_relative_to(old_root))
        if not include_code:continue
        for key in ('app','runner'):
            if not row['value'].get(key):continue
            script=Path(str(row['value'][key]))
            script=(script if script.is_absolute() else Path(row['config']).parent/script).resolve()
            stock={'app':('deskapp.py','app/deskapp.py'),
                   'runner':('localharness/runner.py','app/localharness/runner.py')}[key]
            if ((copy_external or script.is_relative_to(old_root)) and script.is_file()
                    and not any(script==(old_root/p).resolve() for p in stock)):
                roots.add(script.parent)
    if not include_code:return roots
    for source in list(roots):
        for parent in (source,*source.parents):
            if not copy_external and not parent.is_relative_to(old_root):break
            if (parent/'.git').exists():
                roots.add(parent);break
    return roots


def prepare(old_root: Path, new_root: Path, data_home: Path, *, old_service_stopped=False, progress=None,reuse=None,preserve_voice=True,path_aliases=None,fresh_template=None,independent=False,copy_external=False,preserve_downloads=True,source_policy='preserve'):
    old_root, new_root, data_home = (p.resolve() for p in (old_root, new_root, data_home))
    if new_root == old_root or new_root.is_relative_to(old_root) or old_root.is_relative_to(new_root):
        raise ValueError("New and old program directories must be separate")
    if data_home.is_relative_to(old_root) or (data_home.is_relative_to(new_root) and not independent):
        raise ValueError("Migrated data must live outside both program directories")
    if independent and data_home != new_root/'profile':
        raise ValueError('Portable profile must be inside the new application profile directory')
    found = discover(old_root, path_aliases=path_aliases)
    had_service = any((r["value"].get("installed") or {}).get("service") is True for r in found["agents"])
    if had_service and not old_service_stopped:
        raise ValueError("Stop the old installed service before preparing the desktop-owner migration")
    template = new_root / 'helene.json'
    # Offline callers hold the destination installation lock and pass the exact
    # validated template. Keep it through backup: an uncatchable exit before the
    # journal must still enter the fresh-install wizard on ordinary startup.
    if fresh_template is not None:
        if (reuse or json.loads(fresh_template).get('setup_complete') is not False
                or not template.is_file() or template.read_bytes() != fresh_template):
            raise ValueError('Fresh destination template changed before migration')
    elif template.exists():
        raise FileExistsError("New owner directory already contains configuration")
    operation = uuid.uuid4().hex
    data_home.mkdir(parents=True, exist_ok=True)
    staged = new_root.parent / (".helene-migrate-" + operation)
    staged.mkdir()
    copied = []
    relocated = {}
    source_paths = []
    previous={}
    if reuse:
        if Path(reuse.get('old_root','')).resolve()!=old_root or reuse.get('state') not in ('failed_before_retirement','prepared','preserving') or reuse.get('startup_proof'):
            raise ValueError('Only an unstarted failed copy of this old installation can be resumed')
        previous.update((Path(a).resolve(),Path(b).resolve()) for a,b in zip(reuse['old_data_paths'],reuse['data_paths']))
        previous.update((Path(row['old']).resolve(),Path(row['selected']).resolve()) for row in reuse['source_paths'])
        previous.update((Path(a).resolve(),Path(b).resolve()) for a,b in reuse.get('preserved_roots',{}).items())
    try:
        # Copy enclosing roots first so shared/nested data and code stay shared.
        roots=preservation_roots(found,old_root,copy_external=copy_external or independent,include_code=source_policy!='clean')
        if independent:
            for source in roots:
                if not source.is_dir() or source == Path(source.anchor) or new_root.is_relative_to(source):
                    raise ValueError('Configured profile/code is missing or contains the new program: '+str(source))
        for source in sorted(roots,key=lambda p:len(p.parts)):
            if source==new_root or new_root.is_relative_to(source) or data_home==source or data_home.is_relative_to(source):
                raise ValueError('Preserved source overlaps the new program or data destination')
            if any(source.is_relative_to(parent) for parent in relocated):continue
            destination=previous.get(source)
            if destination is not None and not (source/'.git').is_file():
                if not destination.is_relative_to(data_home) or (destination.exists() and not destination.is_dir()):raise ValueError('Recorded preserved copy is outside the selected data home')
            else:
                destination=data_home/operation/('preserved-'+str(len(relocated)))
            relocated[source]=destination
            copied.append(str(destination))
        def selected(source):
            for parent,destination in relocated.items():
                if source.is_relative_to(parent):return destination/source.relative_to(parent)
            return source
        # Admission precedes even the backup copy. Validate each configured
        # tree, not only the outer roots carrying nested agents. A preserved
        # core is checked at its source until its independent copy exists.
        from .life_storage import check_transition, require_unenrolled
        for row in found['agents']:
            tree=Path(row['tree']);destination=selected(tree)
            code=new_root/'tree' if source_policy=='clean' else row['code']
            check_transition(tree,destination,new_root,code)
            if destination!=tree and destination.exists():
                require_unenrolled(destination)  # Never refresh over a live enrollment.
        backup = snapshot(old_root, data_home / "migration-backups", "before-python-migration",
                          resolved_trees={r['relative']:Path(r['tree']) for r in found['agents']})
        # Name every in-progress copy BEFORE its first data byte, so a killed
        # process can resume the same partial directories rather than orphan GBs.
        pending={'format':'helene-python-migration.v1','id':operation,'state':'preserving','source_policy':source_policy,
                 'old_root':str(old_root),'new_root':str(new_root),'backup':backup['path'],
                 'old_data_paths':[row['tree'] for row in found['agents']],
                 'data_paths':[str(selected(Path(row['tree']))) for row in found['agents']],
                 'source_paths':[{'old':str(row['code']),'selected':str(selected(row['code']))} for row in found['agents']],
                 'copied_data':copied,'preserved_roots':{str(a):str(b) for a,b in relocated.items()},
                 'data_home':str(data_home),'path_aliases':path_aliases}
        new_root.mkdir(parents=True,exist_ok=True);write_note(new_root,pending)
        if fresh_template is not None:
            if template.read_bytes() != fresh_template:
                raise ValueError('Fresh destination template changed during backup')
            template.unlink()  # the existing preserving journal now owns recovery
        from .component_store import preserve_models
        for row in found['agents']:
            agent_tree = Path(row['tree'])
            if selected(agent_tree) != agent_tree:
                preserve_models(agent_tree, agent_tree)
        for index,(source,destination) in enumerate(relocated.items()):
            if destination.exists():
                refresh_preserved(source,destination,data_home/operation/('previous-delta-'+str(index)),progress)
            else:preserve_source(source,destination,progress)
            if independent:
                from .portable_profile import detach_links, verify_copy
                detach_links(source,destination,relocated)
        if independent:
            for source,destination in relocated.items():
                verify_copy(source,destination,progress)
        for row in found["agents"]:
            source = Path(row["tree"])
            destination = selected(source)
            code=new_root/'tree' if source_policy=='clean' else selected(row['code'])
            check_transition(destination,destination,new_root,code)
            value = dict(row["value"])
            value["tree"] = str(destination)
            voice=value.get('voice')
            if isinstance(voice,dict) and voice.get('tts_reference'):
                from .component_store import reference_path
                reference=reference_path(source,voice['tts_reference'],program=Path(row['config']).parent)
                revised=reference_path(destination,selected(reference))
                if revised.is_relative_to(old_root) and reference.is_file():
                    from .carry_voice import retain_sample
                    revised=retain_sample(destination,reference)
                value['voice']=dict(voice,tts_reference=str(revised))
            if had_service:
                value["installed"] = dict(value.get("installed") or {}, service=False)
            # Match the runner's actual default, not a guessed stock tree.
            old_code = row['code']
            value['code']=str(selected(old_code))
            if path_aliases is not None or independent:
                value['backup']=dict(value.get('backup') or {},dir=str(data_home/'backups'/Path(row['relative']).parent))
            source_paths.append({"old": str(old_code), "selected": value["code"]})
            value['python']=str(new_root/('runtime/python.exe' if os.name=='nt' else 'runtime/bin/python3'))
            # Preserve explicitly selected custom entry scripts. Stock paths are
            # replaced by the new shell/runner; self-edited code remains selected.
            for key,default,stock in (("app","app/deskapp.py",('deskapp.py','app/deskapp.py')),
                                      ("runner","app/localharness/runner.py",('localharness/runner.py','app/localharness/runner.py'))):
                prior=value.get(key)
                if not prior:
                    if key=='app':value[key]=str(new_root/default)
                    continue
                prior_path=Path(str(prior))
                resolved=(prior_path if prior_path.is_absolute() else Path(row['config']).parent/prior_path).resolve()
                standard=any(resolved==(old_root/p).resolve() for p in stock)
                value[key]=str(new_root/default) if standard else str(selected(resolved))
            target = staged / row["relative"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        note = {"format": "helene-python-migration.v1", "id": operation,
                "old_root": str(old_root), "new_root": str(new_root), "state": "prepared",
                "data_paths": [str(tree_path(staged / r["relative"], load(staged / r["relative"]))) for r in found["agents"]],
                "old_data_paths": [r["tree"] for r in found["agents"]],
                "copied_data": copied, "backup": backup["path"]}
        note['source_paths'] = source_paths
        note['source_policy'] = source_policy
        if source_policy == 'clean': note['state'] = 'preserving'
        note['preserved_roots']=pending['preserved_roots']
        note['data_home']=str(data_home);note['path_aliases']=path_aliases
        if independent:
            note['portable']=True
            from .portable_profile import relative_config
            for config in configs(staged):
                if config.is_file():
                    value=relative_config(load(config),new_root/config.relative_to(staged),new_root)
                    config.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
        if reuse:note['resumed_copy']=reuse['id']
        (staged / "python-migration.json").write_text(json.dumps(note, indent=2), encoding="utf-8")
        new_root.mkdir(parents=True, exist_ok=True)
        # Program files may already be unpacked; only absent config paths land.
        for config in configs(staged):
            if config.is_file():
                target = new_root / config.relative_to(staged)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    raise FileExistsError(target)
                shutil.copyfile(config, target)
        for name in ('window-preferences.json','agent-default.json'):
            preferences=old_root/name
            if preferences.is_file():shutil.copy2(preferences,new_root/name)
        from .component_downloads import preserve_cache,preserve_installed
        if preserve_downloads:preserve_cache(old_root,new_root)
        if preserve_voice:preserve_installed(old_root,new_root)
        write_note(new_root,note)
        return note
    finally:
        shutil.rmtree(wide(staged))


def held_adoption(root, note, selected, held):
    """Window-only evidence, never authority to retire or start an agent.

    Callers obtain held from update_roster, which verifies the local return
    marker against the stopped server's receipt. Bind that receipt and the
    profile identity from attach to the renderer acknowledgement.
    """
    from . import agents, clean_update
    from .portable_profile import digest
    if (note.get('seed_adoption') is not True or note.get('remove_old') is not False
            or note.get('app_retirement') is not False or note.get('state') != 'prepared'
            or note.get('clean_switch') != clean_update.FORMAT or selected not in held):
        raise ValueError('Only a private adoption can acknowledge a held control window')
    rows = agents.roster(root)
    if ([str(a.tree.resolve()) for a in rows] != note['data_paths'] or not (root/'tree').is_dir()
            or not note['source_paths'] or any(Path(p['selected']) != root/'tree' for p in note['source_paths'])):
        raise ValueError('Held profile data or executable source changed')
    profiles = load(root/'portable-program.json')['profiles']
    receipts = {}
    for agent in rows:
        if agent.id not in held:
            continue
        config = load(agent.config)
        tree = agent.tree.resolve(strict=True)
        binding = profiles.get(agent.config.relative_to(root).as_posix(), {})
        if (config.get('mode') != 'local' or config.get('return_pending') != held[agent.id]['id']
                or code_path(agent.config, config) != root/'tree' or binding.get('path') != str(tree)
                or not binding.get('id') or binding['id'] != load(tree/'memory/.control/profile-identity.json').get('id')):
            raise ValueError('Held profile configuration changed')
        receipts[agent.id] = {'profile':binding['id'], 'config':digest(agent.config),
                              'receipt':digest(tree/'memory/.state/server-transfer.json')}
    return {'control_only':True, 'id':selected, 'root':str(root), 'pending_returns':held, 'bindings':receipts}


def confirm_started(new_root: Path, operation: str, *, proof):
    """Confirm a startup or a non-retiring private control window, never both."""
    from .desktop_layout import state
    from .program_state import operation_root
    path = operation_root(new_root) / "python-migration.json"
    note = load(path)
    if note["id"] != operation or Path(note["new_root"]).resolve() != new_root.resolve():
        raise ValueError("migration startup identity differs")
    if note['state'] in ('completed','retirement_incomplete','failed_before_retirement'):
        return note
    for data in note["data_paths"]:
        if not Path(data).is_dir():
            raise FileNotFoundError(data)
    config=load(state(new_root)/'helene.json')
    if not isinstance(proof,dict):raise ValueError('Channel identity proof is absent')
    if proof.get('control_only') is True:
        from . import agents, clean_startup, clean_update
        active, held = agents.update_roster(new_root)
        if active or proof != held_adoption(new_root, note, proof.get('id'), held):
            raise ValueError('Held profiles changed during private startup')
        if clean_startup.pending(new_root, operation) is None:
            raise ValueError('Private startup is no longer prepared')
        return clean_update.finish_adoption(new_root, dict(note, startup_proof=proof))
    if not proof.get('stopped'):
        from . import agents
        active, held = agents.update_roster(new_root)
        if held != proof.get('pending_returns', {}):
            raise ValueError('Returned profile changed during migration')
        if held:
            if (not active or [p.get('id') for p in proof.get('agents', [])] != [a.id for a in active]
                    or any(r['tree'] not in note['data_paths'] for r in held.values())
                    or not all(Path(p['selected']).is_dir() for p in note['source_paths'])):
                raise ValueError('Returned profile data or active roster is unconfirmed')
            primary = active[0]
            config = load(primary.config)
            if (proof.get('id') != primary.id or (config.get('mode') != 'remote'
                    and proof.get('tree') != str(primary.tree.resolve()))):
                raise ValueError('Migration profile identity differs')
    remote=config.get('mode')=='remote'
    if proof.get('stopped') is True:
        from . import owner_stop
        if not owner_stop.stopped() or proof.get('root')!=str(new_root.resolve()):
            raise ValueError('Paused startup must retain the actual owner Stop')
        if not all(Path(p['selected']).is_dir() for p in note['source_paths']):
            raise ValueError('Preserved executable source is unavailable')
    elif remote:
        if not proof.get('remote') or proof.get('base')!=config.get('base') or not proof.get('connected'):
            raise ValueError('Remote channel connection is unconfirmed')
    elif proof.get('tree') not in note['data_paths'] or not proof.get('channel_pid'):
        raise ValueError('Channel identity proof is absent')
    from .desktop_supervisor import runner_required, BASE_ID
    if not remote and not proof.get('stopped') and runner_required(config, proof.get('id', BASE_ID)) and (not proof.get('runner_pid') or proof.get('code') not in [p['selected'] for p in note['source_paths']]):
        raise ValueError('Preserved runner source execution is unconfirmed')
    note['startup_proof']=proof
    if note.get('seed_adoption'):
        from .clean_update import finish_adoption
        return finish_adoption(new_root,note)
    note["state"] = "new_app_started"
    from . import portable_update
    if note.get('installation_flow') == portable_update.FORMAT:
        from . import login_migration, source_materials
        if state(new_root) == new_root or note.get('remove_old') is not False:
            raise ValueError('Desktop update cannot retire another extraction')
        note.update(state='completed', retirement={'old_folder_removed':bool(note.get('legacy_desktop_retired'))}, cleanup_errors=[])
        try:
            if note['source_policy']=='preserve':source_materials.commit(new_root,note)
            if not proof.get('stopped'):
                if note.get('windows_update_job'):portable_update.check_launcher(new_root)
                note['login_migration']=login_migration.commit(new_root)
        except (OSError,ValueError,RuntimeError,KeyError) as error:
            note['cleanup_errors'].append(str(error))
    # The updater and each runner may be reading this on Windows.
    write_note(new_root, note)
    return note


def retire_program(new_root: Path, operation: str, old_program_files: list[str] | dict[str, str]):
    """Remove only the old package's explicit file inventory, never a directory tree.

    Service/uninstaller coordination belongs to the updater before this call.
    A name match or arbitrary directory list is not an installed package inventory.
    """
    note = load(new_root / "python-migration.json")
    if note["id"] != operation or note["state"] != "new_app_started":
        raise ValueError("New Python application startup is not confirmed")
    old = Path(note["old_root"])
    data = [Path(p).resolve() for p in note["data_paths"] + note.get("old_data_paths", [])]
    data += [Path(p[k]).resolve() for p in note.get('source_paths',[]) for k in ('old','selected')]
    removed, kept = [], []
    for relative in old_program_files:
        path = (old / relative).resolve()
        if not path.is_relative_to(old) or path == old or any(path == p or path.is_relative_to(p) for p in data):
            raise ValueError("Package retirement overlaps data or leaves old root")
        if path.name in {"helene.json", "helene.json.bak"}:
            continue
        if path.is_file():
            if isinstance(old_program_files, dict):
                from .app_components import digest
                if digest(path) != old_program_files[relative]:
                    kept.append(relative)
                    continue
            path.unlink()
            removed.append(relative)
    return {"ok": True, "removed": removed, "modified_retained": kept, "old_config_retained": True}
