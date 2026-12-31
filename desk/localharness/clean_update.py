"""Owner-selected clean folder switch: extraction is the programme admission.

There is deliberately no old/new source, runtime or file inventory and no trial.
Only selected data pointers and process/startup custody constrain retirement.
"""
from __future__ import annotations
import copy
import datetime as dt
import os
from .windows_paths import wide, Path
import shutil
import subprocess
import threading
import time
import uuid
from .package_notice import read, write

FORMAT='helene-clean-switch.v1'
_RETIREMENTS={}
_RETIREMENT_LOCK=threading.Lock()


def plain(path):
    path=Path(os.path.abspath(path))
    for item in (path,*path.parents):
        if item.is_symlink() or getattr(item,'is_junction',lambda:False)():
            raise ValueError('Clean update cannot own a linked programme path')
    return path


def roots(old,new):
    old,new=plain(old),plain(new)
    if old==new or old.is_relative_to(new) or new.is_relative_to(old):
        raise ValueError('Clean update requires independent programme folders')
    if old==Path(old.anchor) or old==Path.home().resolve():
        raise ValueError('A drive or owner home cannot be retired as a programme')
    return old,new


def directory_identity(path):
    value=plain(path).stat()
    return [value.st_dev,value.st_ino]


def ready(program):
    """A completed extraction with connected data needs no first-start sweep."""
    program=plain(program);note=read(program/'python-migration.json')
    if (note.get('clean_switch')!=FORMAT or note.get('new_root')!=str(program)
            or note.get('state') not in ('prepared','new_app_started','retiring_old','completed','retirement_incomplete')):return False
    old=plain(note.get('old_root') or program)
    try:return bool(note.get('data_paths')) and all(_outside(p,old,program).is_dir() for p in note['data_paths'])
    except (OSError,ValueError):return False


def selected(old,new):
    from .update_source import choice_path
    choice=read(choice_path(new))
    return (choice.get('mode')=='clean' and choice.get('old')==str(Path(old).resolve())
            and choice.get('new')==str(Path(new).resolve()))


def choose(old,new,*,by='window'):
    old,new=roots(old,new)
    from .update_source import choice_path
    previous=read(choice_path(new))
    if previous and (previous.get('mode')!='clean' or previous.get('old')!=str(old) or previous.get('new')!=str(new)):
        raise ValueError('Another source policy is already selected for this update')
    if not previous:
        write(choice_path(new),{'format':'helene-source-choice.v1','old':str(old),'new':str(new),
            'mode':'clean','by':by,'at':time.time(),'clean_switch':FORMAT})
    return previous


def adopt_legacy(old,new):
    """A 2.4 host may have prepared an in-place clean overlay before handoff.

    Its incoming 2.5 helper switches folders directly. Previous preparation
    metadata stays available; no old/new programme is revalidated here.
    """
    from .python_source_updater import prepared_install_path
    old,new=Path(old).resolve(),Path(new).resolve()
    path=prepared_install_path(new);previous=read(path)
    if previous.get('folder_switch') is False:
        return previous  # Deliberate mechanical-overlay API preparation.
    if (not previous or previous.get('format')==FORMAT or not selected(old,new)):
        return previous
    from .legacy_clean_bridge import required
    if required(old,new,previous):
        return previous  # Admit the original sender before copying externally.
    old,new=roots(old,new)
    if (previous.get('old')!=str(old) or previous.get('new')!=str(new)
            or previous.get('note',{}).get('source_policy')!='clean'):
        raise ValueError('Legacy preparation is not the selected clean update')
    write(path.with_name('legacy-'+path.name),previous)
    path.unlink()
    return prepare(old,new)


def _outside(path,old,new):
    path=plain(path)
    if path==old or path.is_relative_to(old) or path==new or path.is_relative_to(new):
        raise ValueError('Selected data must remain independent of both programme folders')
    if old.is_relative_to(path) or new.is_relative_to(path):
        raise ValueError('A programme parent cannot be selected as agent data')
    return path


def _previous_preparation(new,*,refresh=False):
    """A parent sidecar alone cannot bind a newly extracted directory."""
    from .python_source_updater import prepared_install_path
    from .essential_backup import configs
    path=plain(prepared_install_path(new));previous=read(path)
    if refresh or previous.get('format')!=FORMAT:return previous
    markers=[*configs(new),new/'python-migration.json',new/'portable-program.json',
             new/'data-relocation.json',new/'code-transition.json',new/'.helene/first-start.json']
    if any(plain(marker).exists() for marker in markers):return previous
    # Successful and interrupted preparation both leave selected settings in
    # this directory before publishing its sidecar. With none present, retain
    # the orphan bytes and prepare from the explicitly selected current owner.
    import hashlib,json
    from .program_state import directory
    from .private_files import write_private
    raw=path.read_bytes()
    if json.loads(raw.decode('utf-8-sig'))!=previous:
        raise ValueError('Previous preparation changed while selecting the fresh archive')
    retained=plain(directory(new,'recovery')/('orphan-preparation-'+hashlib.sha256(raw).hexdigest()+'.json'))
    if retained.exists():
        if retained.read_bytes()!=raw:raise ValueError('Retained preparation differs')
    else:write_private(retained,raw)
    return {}


def prepare(old,new,progress=None,*,attached_data=None,data_destination=None,refresh=False,seed_adoption=False):
    """Bind configurations and permanent dependencies without reading programme bytes."""
    from .desktop_layout import portable
    if portable(old) or portable(new):
        raise ValueError('A shared desktop profile cannot use legacy settings relocation')
    from .app_migration import discover
    from .essential_backup import configs
    from .portable_profile import default_data
    from .component_store import PINS, export_references
    from .private_files import write_private
    from .program_state import hidden
    from .python_source_updater import prepared_install_path
    old,new=roots(old,new);choose(old,new,by='seed' if seed_adoption else 'window')
    previous=_previous_preparation(new,refresh=refresh)
    prepared=identity(old,new,previous) if previous.get('format')==FORMAT else None
    if prepared and refresh:seed_adoption=bool(prepared['note'].get('seed_adoption'))
    if seed_adoption and previous and not (prepared and prepared['note'].get('seed_adoption')):
        raise ValueError('Another update already owns this installation')
    if prepared and not refresh:return prepared
    if refresh and not prepared:raise ValueError('Settings refresh requires an existing clean preparation')
    if prepared:previous={}
    if previous:
        if previous.get('folder_switch') is False:
            raise ValueError('Prepared in-place update already owns the candidate')
        if previous.get('note',{}).get('source_policy')=='clean':return adopt_legacy(old,new)
        raise ValueError('Another prepared update already owns the candidate')
    found=discover(old);operation=prepared['note']['id'] if prepared else uuid.uuid4().hex
    home=plain(Path(data_destination) if data_destination else default_data().parent/('retained-'+operation))
    _outside(home,old,new)
    moves={}
    def retain(path,relative=None):
        path=plain(path)
        if path==old:raise ValueError('Separate the agent data from the programme root before updating')
        if not path.is_relative_to(old):return _outside(path,old,new)
        if path.is_relative_to(new):raise ValueError('Incoming programme cannot be old agent data')
        if prepared:
            admitted=next((row for row in prepared['moves'] if path.is_relative_to(plain(row['source']))),None)
            if admitted is None:raise ValueError('Changed settings require another retained-data destination')
            target=plain(Path(admitted['target'])/path.relative_to(admitted['source']))
        else:target=plain(home/(relative or path.relative_to(old)))
        _outside(target,old,new)
        moves[str(path)]=str(target)
        return target
    rows=[];data_paths=[];source_paths=[];data_owners=[];empty_data=[]
    # Read only the selected settings. Code is selected directly from the
    # completed extraction; authored source is never scanned or compared.
    for row in found['agents']:
        value=copy.deepcopy(row['value']);remote=value.get('mode')=='remote'
        tree=Path(attached_data).resolve() if attached_data and row['relative']=='helene.json' else Path(row['tree']).resolve()
        if not tree.exists() and not remote and row['relative'].startswith('agents/'):
            # 3.9 could publish an unstarted agent with just a birth ticket.
            # Reserve the empty home exactly as bind_program does; never seed it.
            config=plain(row['config'])
            birth=read(plain(config.with_name('kit-birth.json')))
            prior=read(old/'portable-program.json').get('profiles',{})
            if (tree==config.parent/'data' and row['relative'] not in prior
                    and birth.get('schema')==1 and birth.get('state')=='prepared'
                    and birth.get('source')=='agents.create' and birth.get('tree')==str(tree)
                    and not config.with_name('kit-birth.json.claim').exists()):
                tree.mkdir(mode=0o700)
        if tree.is_dir():
            previous_tree=tree;tree=retain(tree);data_paths.append(str(tree));data_owners.append((previous_tree,tree))
            value['tree']=str(tree)
        elif not remote:raise ValueError('Selected agent data is unavailable')
        else:
            if prepared:
                tree=plain(read(new/row['relative'])['tree'])
                if str(tree) not in prepared.get('empty_data',[]):
                    raise ValueError('Remote cache differs from the prepared empty-data selection')
            else:tree=_outside(home/'remote-cache'/str(len(rows)),old,new)
            data_paths.append(str(tree));empty_data.append(str(tree));value['tree']=str(tree)
        if not remote:
            from .life_storage import check_transition
            check_transition(previous_tree, tree, new, new / 'tree')
            source_paths.append({'old':str(row['code']),'selected':str(new/'tree')})
        value['code']=str(new/'tree')
        value.update(python=str(new/('runtime/python.exe' if os.name=='nt' else 'runtime/bin/python3')),
            app=str(new/'app/deskapp.py'),runner=str(new/'app/localharness/runner.py'),read_dotenv=False)
        value['installed']=dict(value.get('installed') or {},service=False)
        # Known data dependencies may have programme-relative paths in legacy
        # profiles. Move them only after the old owner exits, never copy models.
        if row['relative']=='helene.json' and not (value.get('backup') or {}).get('dir') and (old/'backups').is_dir():
            value['backup']=dict(value.get('backup') or {},dir=str(old/'backups'))
        for block,key in ((value.get('backup'),'dir'),(value.get('voice'),'tts_reference')):
            if isinstance(block,dict) and block.get(key):
                path=Path(block[key]).expanduser()
                path=path if path.is_absolute() else Path(row['config']).parent/path
                if path.exists():block[key]=str(retain(path))
                elif key=='dir':
                    # Do not recreate the retired programme on the first backup.
                    path=plain(path)
                    if path.is_relative_to(old):block.pop(key)
                    else:block[key]=str(path)
        relay=value.get('relay')
        if isinstance(relay,dict) and relay.get('executable'):
            path=Path(relay['executable']).expanduser()
            path=(path if path.is_absolute() else old/path).resolve()
            if path.is_relative_to(old):
                from .standalone_relay import executable
                bundled = executable(new)
                if bundled.is_file() and bundled.parent == new/'relay-product':
                    # Internal legacy paths follow the new bundled transport.
                    # Independently selected external relays keep their address.
                    relay['executable'] = str(bundled)
                elif path.exists():
                    incoming=new/path.relative_to(old)
                    relay['executable']=str(incoming if incoming.is_file() else retain(path))
            else:
                relay['executable'] = str(path)
        def dependencies(item):
            if isinstance(item,dict):return {k:dependencies(v) for k,v in item.items()}
            if isinstance(item,list):return [dependencies(v) for v in item]
            if isinstance(item,str):
                path=Path(item)
                if path.is_absolute() and path.is_relative_to(old) and path.exists():return str(retain(path))
            return item
        value=dependencies(value)
        rows.append((new/row['relative'],value))
    if not data_paths:raise ValueError('Clean update requires an existing selected data folder')
    # Validate small pins/receipts only. Pinned payloads stay in their permanent
    # store: no hashing, import or copy of their many gigabytes.
    old_pins=export_references(old)
    if prepared:
        from .component_store import _pins
        incoming_pins=copy.deepcopy(_pins(new))
        # A staged pin may already name its admitted future store. Validate
        # its still-present source receipt, then reuse the same remapping.
        for ref in incoming_pins['pins'].values():
            store=plain(ref['store'])
            moved=next((row for row in prepared['moves'] if store.is_relative_to(row['target'])),None)
            if moved and not store.exists():
                ref['store']=str(Path(moved['source'])/store.relative_to(moved['target']))
    else:incoming_pins=export_references(new)
    def independent_pins(value):
        value=copy.deepcopy(value)
        from .component_store import _reference
        for ref in value['pins'].values():
            payload=_reference(ref);store=plain(ref['store'])
            if payload.is_relative_to(old):
                if not store.is_relative_to(old):
                    raise ValueError('A selected component store cannot be separated from the former programme')
                ref['store']=str(retain(store))
            elif payload.is_relative_to(new):
                raise ValueError('Move selected model dependencies outside the incoming programme before updating')
        return value
    old_pins=independent_pins(old_pins);incoming_pins=independent_pins(incoming_pins)
    data_pin_updates=[]
    for source,target in data_owners:
        previous=export_references(source);revised=independent_pins(previous)
        if revised!=previous:
            data_pin_updates.append({'path':str(target/PINS),'source_path':str(source/PINS),'before':previous,'after':revised})
    pins={'format':old_pins['format'],'pins':{name:ref for name,ref in old_pins['pins'].items() if not (new/name).exists()}}
    pins['pins'].update(incoming_pins['pins'])
    from .component_store import ROOTS
    legacy_components=[]
    for name in ROOTS:
        if name not in pins['pins'] and (old/name).is_dir() and not (new/name).exists():
            legacy_components.append({'source':str(plain(old/name)),'target':str(plain(new/name))})
    for name in ('.helene/webview','.webview','.helene/settings-backups','backups'):
        if (old/name).is_dir():retain(old/name)
    # Reduce overlapping data moves to their outermost selected root.
    reduced=[]
    for source,target in sorted(moves.items(),key=lambda pair:len(Path(pair[0]).parts)):
        parent=next((r for r in reduced if Path(source).is_relative_to(Path(r['source']))),None)
        if parent:
            expected=Path(parent['target'])/Path(source).relative_to(parent['source'])
            if expected!=Path(target):raise ValueError('Overlapping retained data has conflicting destinations')
        else:reduced.append({'source':source,'target':target})
    note={'format':'helene-python-migration.v1','id':operation,'state':'prepared','old_root':str(old),
        'new_root':str(new),'data_home':data_paths[0],'data_paths':data_paths,
        'old_data_paths':list(dict.fromkeys([*[r['tree'] for r in found['agents']],*[str(source) for source,_ in data_owners]])),
        'source_paths':source_paths,'copied_data':[],'preserved_roots':{},'backup':'',
        'normal_python_update':True,'source_policy':'clean','source_layout':'shipped-tree',
        'installation_flow':'clean-folder-switch','clean_switch':FORMAT,'remove_old':True,
        'old_directory_identity':directory_identity(old)}
    if seed_adoption:
        note.update(seed_adoption=True,remove_old=False)
    value={'format':FORMAT,'old':str(old),'new':str(new),'note':note,'moves':reduced,
        'legacy_components':legacy_components,'data_pin_updates':data_pin_updates,'empty_data':empty_data,
        'progress':prepared.get('progress','') if prepared else str(getattr(progress,'path','')) if progress else ''}
    if prepared:
        for key in ('data_home','data_paths','old_data_paths','old_directory_identity'):
            if note[key]!=prepared['note'][key]:raise ValueError('Selected profile binding changed since clean preparation')
        # 3.9 discovered implicit backups after voice/webview. Require the
        # same pairs and multiplicities, retaining the original receipt order.
        def move_key(row):return row['source'],row['target']
        if sorted(reduced,key=move_key)!=sorted(prepared['moves'],key=move_key):
            raise ValueError('Retained data binding changed since clean preparation')
        value['moves']=prepared['moves']
        for key in ('legacy_components','empty_data'):
            if value[key]!=prepared.get(key,[]):raise ValueError('Retained data binding changed since clean preparation')
    # Only small selected settings are refreshed after the old owner is quiet.
    # The startup caller retains the incoming preimages before requesting it.
    if pins['pins']:write(new/PINS,pins)
    if not prepared:
        for path in configs(new):
            if path.is_file():path.unlink()
    for path,item in rows:write(path,item)
    for name in ('agent-default.json','window-preferences.json','owner-stop.json'):
        if (old/name).is_file():
            write_private(new/name,(old/name).read_bytes())
            hidden(new/name)
    write(prepared_install_path(new),value)
    write(new/'python-migration.json',note)
    if progress:progress.phase('prepared',preparation_completed=True,clean_switch=True)
    return value


def identity(old,new,value):
    old,new=roots(old,new)
    from .desktop_layout import portable
    if portable(old) or portable(new):raise ValueError('Legacy relocation cannot own a desktop profile')
    if value.get('format')!=FORMAT or value.get('old')!=str(old) or value.get('new')!=str(new):
        raise ValueError('Prepared clean update belongs to another programme')
    note=value['note']
    if note.get('clean_switch')!=FORMAT or note.get('source_policy')!='clean':raise ValueError('Clean source consent is missing')
    if note.get('old_root')!=str(old) or note.get('new_root')!=str(new):raise ValueError('Clean update data binding differs')
    if old.exists() and directory_identity(old)!=note.get('old_directory_identity'):
        raise ValueError('The selected former programme directory was replaced')
    for path in note['data_paths']:_outside(path,old,new)
    for row in value.get('moves',[]):
        source,target=plain(row['source']),plain(row['target'])
        if source==old or not source.is_relative_to(old):raise ValueError('Retained data source escaped former programme')
        _outside(target,old,new)
    for row in value.get('legacy_components',[]):
        from .component_store import ROOTS
        if not any(plain(old/name)==plain(row['source']) and plain(new/name)==plain(row['target']) for name in ROOTS):
            raise ValueError('Legacy component move escaped the selected programme')
    from .component_store import PINS
    for row in value.get('data_pin_updates',[]):
        if plain(row['path']) not in [plain(data)/PINS for data in note['data_paths']]:
            raise ValueError('Data pin update escaped the selected profiles')
        if plain(row['source_path']) not in [plain(data)/PINS for data in note['old_data_paths']]:
            raise ValueError('Previous data pin update escaped the selected profiles')
    if any(str(path) not in note['data_paths'] for path in value.get('empty_data',[])):
        raise ValueError('Remote cache creation escaped the selected profiles')
    return value


def relocation_binding(value):
    """Only immutable operation/data metadata, independent of UI acknowledgements."""
    return {'format':FORMAT,**{key:copy.deepcopy(value.get(key,[])) for key in
            ('old','new','moves','legacy_components','empty_data','data_pin_updates')},
            **{key:copy.deepcopy(value['note'][key]) for key in
            ('id','data_paths','old_data_paths','old_directory_identity')}}


def data_source(value,path):
    path=plain(path)
    moved=next((row for row in value['moves'] if path.is_relative_to(row['target'])),None)
    return plain(Path(moved['source'])/path.relative_to(moved['target'])) if moved else path


def _peer_births(value, *, restore=False):
    """An unstarted peer has one birth permission, not a copy per programme.

    A failed trial can already have consumed it. Move the current receipt
    back then; never replay a pre-start snapshot of its state.
    """
    from .essential_backup import configs, load, tree_path
    from .private_files import write_private
    old,new=Path(value['old']),Path(value['new'])
    for config in configs(new):
        if config.parent==new:continue
        before=plain(old/config.relative_to(new))
        source=before.with_name('kit-birth.json');target=config.with_name('kit-birth.json')
        if restore:source,target=target,source
        if not plain(source).is_file() and not plain(target).is_file():continue
        selected=tree_path(config,load(plain(config)))
        prior=tree_path(before,load(before))
        if str(selected) not in value['note']['data_paths'] or data_source(value,selected)!=prior:
            raise ValueError('Peer birth belongs to a different profile')
        if restore:prior,selected=selected,prior
        if source.is_file():
            ticket=load(source)
            if not restore and ticket.get('state') in ('complete','partial'):continue
            if (ticket.get('schema')!=1 or ticket.get('source')!='agents.create'
                    or ticket.get('tree') not in (str(prior),str(selected)) or plain(target).exists()):
                raise ValueError('Peer birth receipt differs from the selected profile')
            if not restore:
                if ticket.get('state')!='prepared' or source.with_name('kit-birth.json.claim').exists():
                    raise ValueError('Finish interrupted peer creation before the update')
                seeds=plain(source.parent/'skills-seed')
                for seed in [source.parent/'soul-seed.md',*seeds.glob('*.md')]:
                    if plain(seed).is_file():
                        write_private(plain(target.parent/seed.relative_to(source.parent)),seed.read_bytes())
            claim=plain(source.with_name('kit-birth.json.claim'))
            if claim.is_file():
                destination=plain(target.with_name('kit-birth.json.claim'))
                if destination.exists():raise ValueError('Peer birth already claimed')
                shutil.move(wide(claim),wide(destination))
            shutil.move(wide(source),wide(target))
        # A retry may find the receipt renamed but its old tree still recorded.
        ticket=load(plain(target))
        if ticket.get('tree')==str(prior) and prior!=selected:
            write(target,dict(ticket,tree=str(selected)))


def attic_paths(root,programs=()):
    """Archives below a deletion root, including a portable outer wrapper."""
    root=Path(root)
    paths={root/'agents-attic',root/'_state/attic'}
    for raw in programs:
        member=Path(raw)
        if not member.is_relative_to(root):raise ValueError('Receipt leaves retirement container')
        paths.add(member/'agents-attic')
        if member!=root:paths.add(member.parent/'_state/attic')
    return sorted(paths)


def preserve_attics(sources,new,retiring,*,data=None):
    """3.9 archived whole agents inside OLD, outside its prepared moves.

    Publish a complete verified directory beside removed peers. Never change
    the handoff binding or consume the source: both rollback and a retry after
    interrupted cleanup must still work, even with an older helper's sidecar.
    """
    import hashlib,json,tempfile
    from .first_start import plain as checked
    from .first_start_assets import snapshot,copy_asset
    from .portable_profile import peer_root
    saved={}
    for source in sources:
        try:source.lstat()
        except FileNotFoundError:continue
        source=checked(source)
        expected=snapshot(source)
        if expected['kind']!='directory':raise NotADirectoryError(str(source))
        key=hashlib.sha256(json.dumps([str(source),expected],sort_keys=True).encode()).hexdigest()
        dest=checked(peer_root(data)/'removed'/('legacy-'+key))
        for root in retiring:_outside(dest,checked(root),checked(new))
        if not dest.exists():
            dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dest.parent,prefix='.attic-') as work:
                staged=Path(work)/'agents-attic'
                copy_asset(source,staged,expected)
                staged.rename(dest)
        if snapshot(dest)!=expected or snapshot(source)!=expected:
            raise ValueError('Retained agent archive differs: '+str(source))
        saved[str(source)]=str(dest)
    return saved


def _move_retained(value,source,target,*,restore=False):
    # Private adoption revalidates the primary directory's original inode.
    # shutil.move may silently copy/delete after *any* failed rename.
    note=value['note']
    move=(os.rename if note.get('seed_adoption') and Path(note['old_data_paths'][0]).is_relative_to(source)
          else shutil.move)
    if restore:source,target=target,source
    move(wide(source),wide(target))


def relocate(old,new,value):
    """The old process has exited; rename internal state into permanent storage."""
    identity(old,new,value)
    from . import migration_lifecycle
    migration_lifecycle.quiescent(old)
    for data in dict.fromkeys([*value['note']['old_data_paths'],*value['note']['data_paths']]):
        service='forks.service.lock' if os.name=='nt' else 'forks.service'
        for relative in ('.desktop-owner.lock','memory/.control/desktop-session.lock','memory/.state/'+service):
            if not migration_lifecycle.owner_lease_available(Path(data)/relative):
                raise RuntimeError('Selected data still has a writer; previous programme retained')
    from .first_start import FORMAT as FIRST_FORMAT,receipt
    from .component_store import _pins,PINS
    pins={str(new):_pins(new)}
    for data in value['note']['data_paths']:
        path=plain(data)
        update=next((row for row in value.get('data_pin_updates',[]) if plain(row['path'])==path/PINS),None)
        source=path if path.exists() else data_source(value,path)
        from .life_storage import check_transition
        check_transition(source, path, new, Path(new) / 'tree')
        pins[str(path)]=copy.deepcopy(update['after']) if update else _pins(source)
    intent={'format':FIRST_FORMAT,'state':'handoff','data':value['note']['data_paths'][0],
            'clean_version':read(new/'python-app.json').get('version'),
            'clean_directory_identity':directory_identity(new),
            'clean_handoff':relocation_binding(value),'clean_pins':pins}
    # Fail before any move if the archive cannot be retained. Seed adoption
    # also needs this: even though it never deletes OLD, its ZIP is disposable.
    preserve_attics(attic_paths(old),new,[old])
    write(receipt(new),intent)
    value['_relocation_started']=True
    for path in value.get('empty_data',[]):plain(path).mkdir(parents=True,exist_ok=True)
    for row in [*value.get('moves',[]),*value.get('legacy_components',[])]:
        source,target=plain(row['source']),plain(row['target'])
        if source.exists() and target.exists():raise ValueError('Retained data destination already exists')
        if source.exists():
            target.parent.mkdir(parents=True,exist_ok=True)
            _move_retained(value,source,target)
        elif not target.exists():raise ValueError('Retained data is missing from both locations')
    for row in value.get('data_pin_updates',[]):write(row['path'],row['after'])
    _peer_births(value)
    write(new/'python-migration.json',value['note'])
    write(receipt(new),dict(intent,state='completed',completed_at=dt.datetime.now(dt.timezone.utc).isoformat()))


def restore(value):
    """Before retirement, a failed launch returns renamed legacy state intact."""
    identity(value['old'],value['new'],value)
    from .program_state import directory
    journal=plain(directory(value['new'],'clean-settings',create=False)/value['note']['id']/'refresh.json')
    if journal.exists():
        snapshot=read(journal)
        if any(snapshot.get(key)!=expected for key,expected in
               (('id',value['note']['id']),('old',value['old']),('new',value['new']))):
            raise ValueError('Settings restoration journal belongs to another operation')
        write(journal,dict(snapshot,state='restored'))
    from .first_start import FORMAT as FIRST_FORMAT,receipt
    write(receipt(value['new']),{'format':FIRST_FORMAT,'state':'handoff_restored',
          'data':value['note']['data_paths'][0],'clean_handoff':relocation_binding(value)})
    for row in reversed([*value.get('moves',[]),*value.get('legacy_components',[])]):
        source,target=plain(row['source']),plain(row['target'])
        if target.exists() and not source.exists():
            source.parent.mkdir(parents=True,exist_ok=True);_move_retained(value,source,target,restore=True)
    for row in value.get('data_pin_updates',[]):write(row['source_path'],row['before'])
    _peer_births(value,restore=True)


def startup_helper(old,new,operation):
    """Publish this helper's exact live entry before its child waits on UI."""
    import sys,psutil
    return {'pid':os.getpid(),'birth':psutil.Process().create_time(),
        'runtime':str(Path(sys.executable).resolve()),'entry':str(Path(sys.argv[0]).resolve()),
        'old':str(Path(old).resolve()),'new':str(Path(new).resolve()),'operation':operation}


def rebind_job(args,value,*,reverse=False):
    """An embedded profile's one durable job follows its renamed data root."""
    job=getattr(args,'job',None)
    if not job:return
    def remap(path):
        path=Path(path)
        for row in value.get('moves',[]):
            source=Path(row['target'] if reverse else row['source'])
            target=Path(row['source'] if reverse else row['target'])
            if path.is_relative_to(source):return target/path.relative_to(source)
        return path
    target=remap(job)
    if target==Path(job):return
    current=read(target)
    if current.get('id')!=args.job_id:raise ValueError('Relocated update job identity differs')
    current['tree']=str(remap(current['tree']));write(target,current);args.job=target
    from .desktop_update_request import incoming_reference
    reference=incoming_reference(Path(value['new']));bound=read(reference)
    if bound and bound.get('id')==args.job_id:
        bound['path']=str(target);write(reference,bound)


def finish_adoption(new,note):
    """The new private generation owns the UI, not the former ZIP's files.

    This is not an updater trial. Confirm the working copy directly, even
    for a stopped control window, without scheduling a retirement worker.
    """
    from . import portable_seed, migration_lifecycle, login_migration
    from .package_notice import clean_handoff
    old,new=roots(note['old_root'],new)
    if (note.get('remove_old') is not False or portable_seed.previous(new)!=old
            or not clean_handoff(new,note,read(new/'python-app.json').get('version'))):
        raise ValueError('Private startup does not match the selected handoff')
    note.update(state='completed',retirement={'old_folder_removed':False,'clean_switch':True},cleanup_errors=[])
    write(new/'python-migration.json',note)
    try:
        if old.exists():
            if directory_identity(old)!=note.get('old_directory_identity'):
                raise ValueError('Former programme was replaced; shortcuts not changed')
            note['integrations']=migration_lifecycle.cleanup_installation(old,new)
            note['cleanup_errors'].extend(note['integrations'].get('retained') or [])
        note['login_migration']=login_migration.commit(new)
        note['shortcuts']=migration_lifecycle.install_shortcuts(new,desktop_only=True)
    except (OSError,ValueError,RuntimeError) as exc:
        note['cleanup_errors'].append(str(exc))
    if note['cleanup_errors']:note['state']='retirement_incomplete'
    write(new/'python-migration.json',note)
    return note


def finish(old,new,note,*,stopped=lambda:False):
    """Retire exactly the explicitly replaced programme after one startup ack."""
    old,new=roots(old,new)
    from .desktop_layout import portable
    if portable(old) or portable(new):raise ValueError('Legacy retirement cannot own a desktop profile')
    if (note.get('clean_switch')!=FORMAT or note.get('source_policy')!='clean' or not note.get('startup_proof')
            or note.get('seed_adoption') or note.get('remove_old') is False
            or note.get('id')!=read(new/'python-migration.json').get('id')
            or note.get('old_root')!=str(old) or note.get('new_root')!=str(new)):
        raise ValueError('Clean retirement lacks its selected new application startup')
    for data in note['data_paths']:
        if not _outside(data,old,new).is_dir():raise ValueError('Selected data is unavailable')
    for data in note.get('old_data_paths',[]):
        data=plain(data)
        if data.is_relative_to(old) and data.exists():
            raise ValueError('Previous agent data still exists inside the former programme; retirement retained it')
    from .component_store import export_references,_reference
    for owner in [new,*map(Path,note['data_paths'])]:
        for ref in export_references(owner)['pins'].values():
            if _reference(ref).is_relative_to(old):
                raise ValueError('Selected model dependency still belongs to the former programme')
    if stopped():raise InterruptedError('Owner stopped before old programme retirement')
    if old.exists() and directory_identity(old)!=note.get('old_directory_identity'):
        raise ValueError('The selected former programme directory was replaced')
    from . import migration_lifecycle
    if os.name=='nt':migration_lifecycle.quiescent(old)
    else:migration_lifecycle.quiescent(old,successor=(new,note))
    from .clean_startup import require_current_settings,retain_legacy_settings,_settings_snapshot
    partial=note.get('state') in ('retiring_old','retirement_incomplete','completed')
    settings=require_current_settings(old,new,note,partial=partial) if old.exists() else None
    # Startup alone is revocable. Only the cutover owner can now publish
    # the successor, before any removal or irreversible OS integration.
    from . import portable_seed
    if stopped():raise InterruptedError('Owner stopped before clean update commit')
    if not portable_seed.activate(new,previous=old) and portable_seed.managed(old):
        raise ValueError('Private update would retire the active working copy')
    note['state']='retiring_old';write(new/'python-migration.json',note)
    note['integrations']=migration_lifecycle.cleanup_installation(old,new)
    from .login_migration import commit
    note['login_migration']=commit(new)
    # rmtree never follows directory symlinks/junctions. Only the resolved,
    # independent programme chosen in the update request can be removed.
    # 11.11 (the owner): what the user's own rights cannot remove stays and is named;
    # no administrator prompt, and the rest of the old folder is still removed.
    protected=[]
    def readonly(function,path,error):
        if function is os.unlink and isinstance(error[1],PermissionError):
            from .update_io import remove_created_file
            try:remove_created_file(path);return
            except PermissionError:protected.append(path);return
        if function in (os.rmdir,os.scandir,os.open) and any(Path(p)==Path(path) or Path(p).is_relative_to(path) for p in protected):return
        if isinstance(error[1],PermissionError):protected.append(path);return
        raise error[1]
    if old.exists():
        from .program_state import release_wrapper_id
        wrapper=release_wrapper_id(old)
        saved=preserve_attics(attic_paths(old),new,[old])
        if saved:
            note.setdefault('retained_attics',{}).update(saved)
        if settings is None:
            settings=retain_legacy_settings(old,new,note)
        if saved or note.get('retained_settings'):
            write(new/'python-migration.json',note)
        # A late observer saves through this same fence. Its kernel lock
        # lives outside OLD and therefore does not block Windows removal.
        from .config_transaction import transaction
        with transaction(old/'window-preferences.json'):
            if stopped():raise InterruptedError('Owner stopped before old programme retirement')
            if directory_identity(old)!=note.get('old_directory_identity'):
                raise ValueError('The selected former programme directory was replaced')
            if _settings_snapshot(old)!=settings:
                raise ValueError('Previous settings changed during retirement; both installations retained')
            shutil.rmtree(wide(old),onerror=readonly)
        if wrapper and not old.exists() and old.parent.exists() and directory_identity(old.parent)==wrapper:
            try:old.parent.rmdir()
            except OSError:pass  # A nonempty or locked wrapper stays, never recursively delete it.
    leftovers=list(note['integrations'].get('retained') or []) if isinstance(note['integrations'],dict) else []
    if protected:
        leftovers.append(f'Не удалось без прав администратора удалить {len(protected)} элемент(ов) прежней программы в {old}. '
                         'Новая Hélène работает с твоими данными; эти файлы можно удалить вручную. '
                         'Прежнюю программу оттуда не запускай: данные теперь у новой.')
    note.update(state='retirement_incomplete' if leftovers else 'completed',
                retirement={'ok':not protected,'old_folder_removed':not old.exists(),'clean_switch':True,
                            **({'retained_files':[str(p) for p in protected[:200]]} if protected else {})},
                cleanup_errors=leftovers)
    try:note['shortcuts']=migration_lifecycle.install_shortcuts(new,desktop_only=True)
    except (OSError,RuntimeError) as exc:note['cleanup_errors'].append(str(exc))
    if note['cleanup_errors']:note['state']='retirement_incomplete'
    write(new/'python-migration.json',note)
    return note


def run(args,value,report,stopped):
    """Already-admitted helper: old owner exit -> data move -> launch -> retire."""
    old,new=args.old.resolve(),args.new.resolve();identity(old,new,value)
    from . import migration_lifecycle
    from .python_platform import desktop_argv
    from .update_process import permanent_environment,background_flags
    from .python_source_updater import _job_report
    from .update_progress import Progress
    from .program_state import progress as progress_path
    from .python_source_updater import prepared_install_path
    value.pop('_relocation_started',None)
    progress=Progress(progress_path(new,value['note']['id']),value['note']['id'],new)
    value['progress']=str(progress.path);write(prepared_install_path(new),value)
    report=progress.phase
    current=read(new/'python-migration.json')
    if current.get('id')!=value['note']['id']:raise ValueError('Clean candidate startup identity changed')
    def completed(note):
        value['note']=note;value.pop('_relocation_started',None);write(prepared_install_path(new),value)
        result=outcome(note)
        report('completed',new_ready_observed_at=time.time(),**result)
        _job_report(args,'completed',result=result)
        return 0
    def outcome(note):
        return {'installed_root':str(new),'effect':'committed','clean_switch':True,
                'startup_receipt':note['id'],'cleanup_state':note['state'],
                'cleanup_errors':list(note.get('cleanup_errors') or []),
                'old_folder_removed':(note.get('retirement') or {}).get('old_folder_removed')}
    def retire(note):
        try:
            return finish(old,new,note,stopped=stopped)
        except (OSError,ValueError,RuntimeError) as exc:
            # The committed app owns the data. Preserve the retry cursor (the
            # old programme may be only half removed), not a rollback promise.
            current=read(new/'python-migration.json')
            if current.get('id')==note['id'] and current.get('startup_proof'):
                current['cleanup_errors']=[type(exc).__name__+': '+str(exc)]
                if current.get('state')=='new_app_started':
                    # The private pointer may not have been published. Retry
                    # from NEW's acknowledgement, never claim a cutover here.
                    write(new/'python-migration.json',current)
                    report('failed',error=str(exc),effect='unconfirmed')
                    _job_report(args,'attention',error=str(exc),result={'effect':'unconfirmed'})
                    raise
                # Keep the cleanup retry cursor. Acknowledging startup alone
                # cannot publish an update: the launch loop can still roll back.
                current['cleanup_committed']=note['id']
                write(new/'python-migration.json',current)
                result=outcome(current)
                report('failed',error=str(exc),**result)
                _job_report(args,'attention',error=str(exc),result=result)
            raise
    # A retried helper must never stop a committed NEW owner or move its data
    # back into a partially/already retired OLD folder. Resume cleanup only.
    if current.get('startup_proof') and current.get('state') in ('new_app_started','retiring_old','retirement_incomplete','completed'):
        if current['state']!='completed':current=retire(current)
        return completed(current)
    if current.get('state') in ('retiring_old','completed'):
        raise ValueError('Committed clean update is missing its startup acknowledgement')
    if not old.is_dir():raise ValueError('Former programme disappeared before clean handoff')
    _job_report(args,'handed_off',progress=str(progress.path))
    if stopped():raise InterruptedError('Owner stopped before clean switch')
    migration_lifecycle.stop(old);migration_lifecycle.quiescent(old)
    launched=False
    try:
        from .clean_startup import _refresh_settings, _relocation_snapshot
        if not _relocation_snapshot(old,new,value):
            # The observer can still have saved a draft while OLD was closing.
            value=_refresh_settings(old,new,value)
        if stopped():raise InterruptedError('Owner stopped before clean application startup')
        relocate(old,new,value)
        rebind_job(args,value)
        if stopped():raise InterruptedError('Owner stopped before clean application startup')
        report('starting',label='Открываем новую версию')
        value['note']['startup_helper']=startup_helper(old,new,value['note']['id'])
        write(prepared_install_path(new),value)
        write(new/'python-migration.json',value['note'])
        argv=desktop_argv(new,['--root',str(new),'--migration',value['note']['id'],*(['--browser'] if args.browser else [])])
        from .update_process import python_launch
        argv,cwd=python_launch(argv,new)
        process=subprocess.Popen(argv,executable=argv[0],cwd=cwd,env=permanent_environment(),stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=background_flags(),start_new_session=os.name!='nt')
        launched=True
        deadline=time.monotonic()+120
        while True:
            if stopped():raise InterruptedError('Owner stopped clean application startup; previous programme retained')
            note=read(new/'python-migration.json')
            if note.get('id')==value['note']['id'] and note.get('state')=='new_app_started':break
            if process.poll() not in (None,0):raise RuntimeError('New application failed; previous programme retained')
            if time.monotonic()>deadline:raise TimeoutError('New application did not open; previous programme retained')
            time.sleep(.1)
    except BaseException:
        if launched:migration_lifecycle.stop(new);migration_lifecycle.quiescent(new)
        if value.pop('_relocation_started',False):
            restore(value)
            rebind_job(args,value,reverse=True)
            failed=dict(value['note'],state='failed_before_retirement');write(new/'python-migration.json',failed)
        raise
    report('retiring_old',label='Удаляем прежнюю программу')
    return completed(retire(note))


def start_retirement(program,*,owner=None):
    """A manually opened clean archive retires its known old owner after UI ack."""
    program=plain(program);note=read(program/'python-migration.json')
    if note.get('clean_switch')!=FORMAT or not note.get('app_retirement') or note.get('seed_adoption'):return None
    if note.get('state')=='completed':return {'started':False,'completed':True,'clean_switch':True}
    with _RETIREMENT_LOCK:
        existing=_RETIREMENTS.get(str(program))
        if existing is not None and existing.is_alive():return {'started':False,'running':True,'clean_switch':True}
        def work():
            from . import owner_stop,session_exit
            from python_migrate import installation_lock
            def stopped():
                return (owner_stop.stopped() or session_exit.requested(program)
                    or (owner is not None and (getattr(owner,'exiting',False) or owner.stop.is_set())))
            try:
                # Keep the lease in NEW: holding a file handle beneath OLD
                # would itself prevent whole-folder retirement on Windows.
                with installation_lock(program):
                    deadline=time.monotonic()+120
                    while True:
                        if stopped():return
                        current=read(program/'python-migration.json')
                        if current.get('id')!=note['id']:raise ValueError('Clean startup identity changed')
                        if current.get('state')=='completed':return
                        if current.get('startup_proof') and current.get('state') in ('new_app_started','retiring_old','retirement_incomplete'):break
                        if time.monotonic()>deadline:raise TimeoutError('Clean archive did not acknowledge startup')
                        time.sleep(.1)
                    finish(note['old_root'],program,current,stopped=stopped)
            except Exception as exc:
                current=read(program/'python-migration.json')
                if current.get('id')==note['id']:
                    if current.get('state')=='retiring_old':current['state']='retirement_incomplete'
                    current['cleanup_errors']=[type(exc).__name__+': '+str(exc)]
                    write(program/'python-migration.json',current)
        thread=threading.Thread(target=work,name='clean-update-retirement',daemon=True)
        _RETIREMENTS[str(program)]=thread;thread.start()
        return {'started':True,'clean_switch':True}
