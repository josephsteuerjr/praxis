"""One durable owner-consented update job, shared by agent and disposable UI.

The session Controller's existing watcher executes it. No UI thread owns the job,
no age timer revokes admitted semantic work, and crash recovery rejoins its exact
staging/worker identities rather than issuing another model or download request.
"""
from .windows_paths import Path
import hashlib
import os
import re
import time
import urllib.error
import uuid
from .package_notice import read, write
from .config_transaction import transaction

ACTIVE = {'confirmed', 'running', 'handed_off', 'attention', 'paused'}


def path(tree):
    return Path(tree) / 'memory/.control/desktop-update-request.json'


def program():
    from .desktop_layout import program_for
    config = Path(os.environ.get('HELENE_CONFIG') or '').resolve()
    base = config.parent.parent.parent if config.parent.parent.name == 'agents' else config.parent
    base = program_for(base)
    if not (base / 'python-app.json').is_file():
        raise ValueError('Desktop installation is unavailable in this runner')
    return base


def status(tree):
    value=read(path(tree)) or {'state':'none'}
    from .update_supersession import blocked
    return {**value,'state':'superseded'} if blocked(value,protocol='desktop',current_tree=tree) else value


def incoming_reference(new,*,create=False):
    from .program_state import operation_private
    new=Path(new).resolve();canonical=operation_private(new,create=create)/'incoming-job.json'
    legacy=new.parent/('update-job-ref-'+hashlib.sha256(str(new).encode()).hexdigest()[:16]+'.json')
    return legacy if not create and not canonical.exists() and legacy.is_file() else canonical


def bind_incoming(value,new):
    write(incoming_reference(new,create=True),{'id':value['id'],'path':str(path(value['tree']).resolve()),
        'program':value['program'],'incoming':str(Path(new).resolve())})


def _incoming_stage_owned(value,staging):
    """A retired old root cannot classify its now-running incoming folder.

    This only admits inspection of that exact stage. It never settles a live
    helper, coordinator, merger or reviewer and never authorizes deletion.
    """
    from .program_state import _plain
    from .session_host import FORMAT,process_state
    try:
        identity=value.get('id');tree=value.get('tree');program=value.get('program')
        if not all(isinstance(item,str) and item for item in (identity,tree,program)):return False
        suffix=('recovery-' if value.get('operation')=='restore_upstream' else '')+identity
        if staging.name not in ('Helene-update-'+suffix,'.helene-update-'+suffix):
            from .program_state import release_operation
            if release_operation(program,staging)!=suffix:return False
        incoming=_plain(staging/'Helene');profile=_plain(tree)
        reference=read(incoming_reference(incoming))
        if not isinstance(reference,dict) or reference!={'id':identity,'path':str(path(profile).resolve()),
                'program':program,'incoming':str(incoming)}:return False
        owner=read(profile/'memory/.control/desktop-session.json')
        return (isinstance(owner,dict) and owner.get('format')==FORMAT and owner.get('state')=='running'
            and isinstance(owner.get('generation'),str) and bool(owner['generation']) and owner.get('program')==str(incoming)
            and owner.get('tree')==str(profile) and process_state(owner)=='alive')
    except (OSError,ValueError,TypeError):return False


def download_only(value):
    """The job has not crossed into installation, even on a legacy receipt."""
    return (value.get('phase') in ('requested', 'downloading')
            and (value.get('kind') == 'download' or (not value.get('kind') and value.get('version')))
            and not any(value.get(k) for k in ('operation', 'archive', 'staging', 'helper', 'result')))


def _foreign_downloader(value):
    # The local watcher serializes all generations of this Controller. A
    # separate process must be observed gone before we settle or resume it.
    from .session_host import process_state
    previous = value.get('execution_owner')
    # A control RPC runs concurrently with the watcher's own transfer. Even
    # our PID is not evidence that a paused writer has stopped. Old paused
    # records did not store their origin; don't guess about an ongoing write.
    if value.get('state') == 'paused' and value.get('paused_from') not in ('confirmed', 'attention'):
        if not previous:
            return 'unknown' if value.get('phase') == 'downloading' or value.get('paused_from') == 'running' else None
        observed = process_state(previous)
        return None if observed in ('absent', 'changed') else observed
    if not previous:
        return 'unknown' if value.get('state') == 'running' else None
    if previous == {'pid': os.getpid(), 'birth': __import__('psutil').Process().create_time()}:
        return None
    observed = process_state(previous)
    return None if observed in ('absent', 'changed') else observed


def download_actions(value):
    if (not download_only(value) or value.get('state') not in ('attention', 'cancelled')
            or value.get('dismissed_at') or _foreign_downloader(value)):
        return {'can_reset': False, 'can_resume': False}
    resume = (value['state'] == 'attention' and not value.get('cancel_requested')
              and not cancelled(value['tree'], value['id']))
    return {'can_reset': True, 'can_resume': resume}


def _legacy_plan(value, program, staging, operation):
    """After 3.10 retirement only inspect the archived plan, never run it."""
    from . import desktop_layout, legacy_desktop, program_state
    from .first_start import plain
    if value.get('from_version')!='3.10.0' or '.praxis-desktop' not in program.parts:return None
    home=desktop_layout.home()
    base=home.parent/'.praxis-desktop'
    if not program.is_relative_to(base):return None
    new=staging/'Helene'
    if base.exists():
        # A preserve sender creates its binding only on helper entry.
        proof=read(plain(new/'.helene/portable-stage/binding.json'))
        if (staging==program_state.staging(program,operation) and new.is_dir()
                and proof==program_state._binding(program,staging,operation)):
            return read(plain(new/'code-transition-plan.json'))
        return None
    desktop=home/'desktop'
    receipt=read(plain(desktop/legacy_desktop.RECORD/'receipt.json'))
    if receipt.get('format')!=legacy_desktop.FORMAT:return None
    slot=base/receipt['slot']
    if (slot.parent!=base or program!=slot/receipt['program'] or not new.is_relative_to(slot)
            or value.get('legacy_tree',value.get('tree')) not in receipt['trees']):return None
    def archived(name):
        rel=legacy_desktop.RECORD+'/other/'+(new/legacy_desktop._relative(name)).relative_to(slot).as_posix()
        if rel not in receipt['saved']:return None
        path=plain(desktop/rel)
        legacy_desktop._require(path, receipt['saved'][rel])
        return read(path)
    proof=archived('.helene/portable-stage/binding.json')
    if not proof or proof.get('old')!=str(program) or proof.get('stage')!=str(staging) or proof.get('operation')!=operation:
        return None
    return {} if value.get('source_mode')=='clean' else archived('code-transition-plan.json')


def _ordinary_plan(value, program, staging, operation):
    """3.x wrote bindings and plans inside the extraction, not the 4.x profile."""
    from . import program_state
    from .first_start import plain
    new = plain(staging/'Helene')
    if value.get('source_mode') == 'clean':
        # No source workers in this mode. A published wrapper is not a
        # temporary stage; its name alone cannot identify the old operation.
        proof = read(plain(new/'.helene/portable-stage/binding.json'))
        if (not new.exists() and _pre_helper(value) and value.get('phase') == 'preparing'
                and staging.parent == program_state._release_parent(program)
                and program_state._WRAPPER.fullmatch(staging.name)):
            # The user discarded a refused clean extraction. No source worker
            # can exist here; neither recreate the wrapper nor touch a sibling.
            return {}
        if (staging.parent == program_state._release_parent(program)
                and program_state._WRAPPER.fullmatch(staging.name) and new.is_dir()
                and proof == program_state._binding(program, staging, operation)):
            return {}
        if value.get('release_move'):
            from .legacy_desktop import _unbound_move
            if _unbound_move(program, staging, value):return {}
        return None
    if (value.get('source_mode') != 'preserve'
            or staging.name not in ('Helene-update-'+operation, '.helene-update-'+operation)
            or not program_state.temporary_stage(program, staging)):
        return None
    if value.get('phase') == 'staged' and not value.get('helper'):return {}
    reference = read(plain(new/'.helene/incoming-job.json'))
    record = read(plain(new/'code-transition-plan.json'))
    if (reference != {'id':value['id'], 'path':str(path(value['tree']).resolve()),
                      'program':str(program), 'incoming':str(new)}
            or record.get('format') != 'helene-code-plan.v1' or record.get('old') != str(program)
            or not record.get('plans')):return None
    from . import direct_update
    from .app_migration import discover
    roots = {Path(row['tree'])/'memory/.source-updates' for row in discover(program)['agents']}
    directories = [plain(row['directory']) for row in record['plans']]
    if any(d.parent not in roots or not re.fullmatch('[a-f0-9]{64}', d.name) for d in directories):return None
    if record.get('direct_update') == direct_update.FORMAT and len(directories) > 1:
        # A direct composition admits just the leader's pipeline.
        group = direct_update.group(directories[0])
        if (not group or group.get('program') != str(new)
                or [row['directory'] for row in group['members']] != list(map(str, directories))):return None
        return dict(record, plans=record['plans'][:1])
    return record


def producers_pending(value, *, previous_tree=None, current_tree=None, ordinary=False):
    """Current-job custody only; a failed observation is never terminal."""
    from .session_host import process_state
    def moved(raw):
        path=Path(raw)
        if previous_tree and path.is_relative_to(previous_tree):
            return current_tree/path.relative_to(previous_tree)
        return path
    observations={}
    if download_only(value):
        prior = _foreign_downloader(value)
        if prior:
            return True, {'downloader': prior}
    if value.get('helper'):
        observations['helper']=process_state(value['helper'])
        if observations['helper'] not in ('absent','changed'):return True,observations
    if value.get('staging'):
        staging=Path(value['staging']);program=Path(value['program'])
        from .program_state import staging_belongs,operation_root
        incoming_owned=not ordinary and _incoming_stage_owned(value,staging)
        operation=('recovery-' if value.get('operation')=='restore_upstream' else '')+str(value.get('id') or '')
        retired=(value.get('from_version')=='3.10.0' and '.praxis-desktop' in program.parts and not program.exists())
        if ordinary:
            record=_ordinary_plan(value,program,staging,operation)
            if record is None:return True,{**observations,'staging':'identity-unknown'}
        elif retired or (not incoming_owned and not staging_belongs(program,staging,operation=operation)):
            record=_legacy_plan(value,program,staging,operation)
            if record is None:return True,{**observations,'staging':'identity-unknown'}
        else:
            record=read(operation_root(staging/'Helene')/'code-transition-plan.json')
        if incoming_owned:observations['staging']='admitted-incoming-owner'
        for row in record.get('plans',[]):
            directory=moved(row['directory'])
            operation=read(directory/'pipeline.json')
            producer=read(directory/'coordinator-process.json')
            if ordinary and (operation.get('id')!=directory.name or operation.get('program')!=str(program)
                    or operation.get('tree')!=str(directory.parents[2])
                    or (not producer and ((directory/'coordinator-process.json').exists()
                            or (operation.get('coordinator') or {}).get('kind')=='incoming-update-runtime.v1'))):
                return True,{**observations,'pipeline':'identity-unknown'}
            if producer:
                observed=process_state(producer);observations[directory.name]=observed
                if observed not in ('absent','changed'):return True,observations
            from .source_update_launcher import reference,_observe
            try:launcher=reference(operation,directory)
            except (OSError,ValueError,KeyError,RuntimeError):return True,{**observations,'test-launcher':'linkage-unknown'}
            if launcher:
                try:terminal=_observe(moved(launcher['root']))[1]
                except (OSError,ValueError,RuntimeError):terminal=None
                observations['test-launcher']='settled' if terminal is not None else 'live-or-unknown'
                if terminal is None:return True,observations
            if operation.get('stop_confirmed'):continue
            if operation.get('task_id'):return True,{**observations,'merger':'settlement-unknown'}
            if operation.get('review_id'):
                store='.source-update-reviews' if (operation.get('coordinator') or {}).get('review_store')=='isolated-v1' else '.self-review'
                review=read(moved(operation['tree'])/'memory'/store/operation['review_id']/'request.json')
                terminal={'done','error','cancelled'}
                if review.get('execution') not in terminal or any(c.get('execution') not in terminal for c in review.get('critics',[])):
                    return True,{**observations,'review':'settlement-unknown'}
    return False,observations


def _legacy_observation(value, tree, previous_tree=None, *, sender=None, ordinary=False, primary=None):
    from . import session_host
    observed={key:session_host.process_state(value[key]) for key in ('admission','execution_owner','helper')
              if value.get(key)}
    if not observed:
        if not (ordinary and value.get('phase') == 'requested' and _pre_helper(value)):
            return None
        # An agent's confirmed request can precede the watcher's first tick.
        # No worker was admitted. Recheck the selected owner under launch lock.
        if primary is None or not _dead_session(Path(value['program']), primary):return None
        return {'session': 'retired'}  # no staging, helper or admitted transfer
    for key,state in observed.items():
        if state in ('absent','changed'):continue
        if (state!='alive' or not sender or key=='helper'
                or any(sender.get(k)!=value[key].get(k) for k in ('pid','birth'))):return None
    if value.get('superseded_phase',value.get('phase'))=='unpacking' and not value.get('helper'):
        return observed  # no incoming process or coordinator yet; ZIP can be partial
    pending,others=producers_pending(value,previous_tree=previous_tree,current_tree=tree,ordinary=ordinary)
    return None if pending else {**observed,**others}


def _dead_session(program, tree):
    # Under desktop-session-launch, recheck the selected dead owner, not a
    # path from update history. No missing preserve plan is evidence of exit.
    from . import session_host
    from .first_start import plain
    from .update_supersession import _producer
    session = read(plain(tree/'memory/.control/desktop-session.json'))
    return (session.get('format') == session_host.FORMAT and session.get('program') == str(program)
            and session.get('tree') == str(tree) and _producer(session)
            and session_host.process_state(session) in ('absent','changed'))


def _pre_helper(job):
    if any(job.get(k) for k in ('helper','result','operation','release_move')):return False
    if job.get('phase') in ('requested','downloading','downloaded'):
        return not job.get('staging')
    return (job.get('source_mode') == 'clean' and
            (job.get('phase') == 'unpacking' or
             (job.get('phase') == 'preparing' and job.get('state') == 'attention')))


def _ordinary_origin(program, tree, prior):
    if program.exists():return read(program/'python-app.json').get('version') == prior['from_version']
    return _pre_helper(prior) and _dead_session(program, tree)


def supersede_inactive_legacy(tree, *, previous_tree=None, ordinary_program=None, primary=None):
    """Close abandoned legacy admissions, not the bridge currently importing.

    A manual 4.0 launch can follow a crashed handoff. A stale active pointer
    would block a peer relocation and all later updates of this profile.
    The caller supplies previous_tree only for a verified peer rename.
    """
    from . import desktop_layout, profile_move
    tree=Path(tree).resolve()
    prior=status(tree)
    if prior.get('state') not in ACTIVE or prior.get('from_version') not in ('3.9.0','3.10.0'):return
    program=Path(prior.get('program') or '.')
    base=desktop_layout.home().parent/'.praxis-desktop'
    ordinary=ordinary_program is not None
    if ordinary:
        # Only desktop_prior's locked, selected installation, never a path
        # inferred from a carried job or a launch from a different folder.
        from .update_supersession import _producer
        from .python_source_updater import active_update
        if (prior.get('program')!=str(ordinary_program) or prior.get('legacy_tree')
                or not _ordinary_origin(program,tree,prior)
                or prior.get('kind') not in (None,'install','download') or active_update(program).exists()
                or (prior.get('phase') not in ('requested','downloaded') and not prior.get('execution_owner'))
                or (prior.get('phase') not in ('requested','downloading','downloaded') and not prior.get('staging'))
                or any(k in prior and not _producer(prior[k]) for k in ('admission','execution_owner','helper'))):return
    elif prior.get('from_version')!='3.10.0' or not program.is_relative_to(base):return
    if prior.get('legacy_tree'):
        source=Path(prior['legacy_tree'])
        folder=desktop_layout.home()/'desktop'
        returned=profile_move.return_destination(folder,source)
        if (previous_tree and previous_tree!=source) or prior.get('tree')!=str(tree):return
        peer=profile_move.peer_destination(folder,source)
        if (not peer or tree!=peer/'data') and (not returned or tree!=returned/'roots/data'):return
        previous_tree=source
    elif prior.get('tree')!=str(previous_tree or tree):return
    if (prior.get('format')!='helene-desktop-update-request.v2'
            or not re.fullmatch('[0-9a-f]{32}',prior.get('id',''))):return
    with transaction(path(tree)):
        if status(tree)!=prior:return
        observed=_legacy_observation(prior,tree,previous_tree,ordinary=ordinary,primary=primary)
        if not observed or status(tree)!=prior:return
        _save(tree,dict(prior,state='superseded',phase='superseded',superseded_phase=prior.get('phase'),
              superseded_reason='Previous desktop replaced; no result or review accepted',
              producer_states=observed))


def _settling(tree, value):
    return ((value.get('state') == 'attention' or (value.get('state') == 'paused' and download_only(value)))
            and (value.get('cancel_requested') or cancelled(tree, value.get('id', ''))))


def settle_cancel(tree,value):
    if _settling(tree, value):
        pending,observations=producers_pending(value)
        value['cancel_observation']=observations
        if not pending:
            value.update(state='cancelled',cancel_requested=True,
                cancel_settlement={'at':time.time(),'producer_states':observations})
    return value


def _admission_recovery(program):
    from .python_source_updater import active_update
    if active_update(Path(program).resolve()).is_file():
        raise RuntimeError('An interrupted update requires startup recovery before new work')


def _save(tree, value):
    from .update_supersession import blocked
    if value.get('state')!='superseded' and blocked(value,protocol='desktop',current_tree=tree):
        raise RuntimeError('Programme replaced; superseded work cannot write progress')
    target = path(tree)
    value['updated'] = time.time()
    write(target, value)
    # Retain prior requests by identity; the current pointer is not a history DB.
    write(target.parent / 'desktop-update-jobs' / (value['id'] + '.json'), value)
    return value


def new_source_mode(mode=None,*,root=None):
    if mode not in (None,'preserve','clean'):
        raise ValueError('Choose preserve or clean source mode')
    if root is not None:
        from .authored_baseline import mode as eligible
        return eligible(root,mode)
    if mode=='preserve':raise ValueError('Preserve mode requires an identified programme and verified source baseline')
    return 'clean'


def session_pause(tree, root, identity, pause, *, detached=False):
    """Suspend an admitted job, never grant admission or restart a producer."""
    from . import owner_stop
    from .python_updates import version
    from .session_host import process_state
    with transaction(path(tree)):
        job = status(tree)
        if (not identity or job.get('id') != identity or job.get('tree') != str(Path(tree).resolve())
                or job.get('program') != str(Path(root).resolve())
                or ('from_version' in job and job['from_version'] != version(root))
                or job.get('cancel_requested') or cancelled(tree, identity)):
            raise ValueError('No matching active job')
        state = job.get('state')
        prior = state if pause else job.get('paused_from')
        if (prior not in ACTIVE - {'paused'} or (not pause and state != 'paused')
                or (download_only(job) and not job.get('confirmed_by'))):
            raise ValueError('No matching active job')
        if not pause and prior == 'confirmed' and download_only(job):
            if _foreign_downloader(job):
                raise ValueError('No matching interrupted download')
            _admission_recovery(root)
        if not pause and detached and process_state(job.get('helper') or {}) != 'alive':
            raise RuntimeError('No live mechanical producer; reopen migration/session to resume saved work')
        owner_stop.change_pause(tree, pause, reason='owner interrupt' if pause else 'explicit owner resume',
                                via='durable-session-control' if detached else 'session-control')
        if pause:
            job.update(state='paused', paused_from=prior)
        else:
            job['state'] = job.pop('paused_from')
        return _save(tree, job)


def request(tree, action, *, source_mode=None, version='latest', reason='', owner_words='',
            owner_spoke=False, root=None, by='agent', identity=''):
    from .python_updates import version as installed_version, parts
    if action == 'status':
        return status(tree)
    target = Path(root).resolve() if root is not None else program()
    if source_mode is not None and source_mode not in ('preserve', 'clean'):
        raise ValueError('Expected preserve or clean source mode')
    if action=='plan':supersede_inactive_legacy(tree)
    with transaction(path(tree)):
        previous = status(tree)
        if action in ('cancel', 'resume', 'reset') and (not identity or previous.get('id') != identity):
            raise ValueError('No matching active job' if action == 'cancel' else 'No matching resumable job')
        previous = settle_cancel(tree, previous)
        if previous.get('state')=='cancelled':_save(tree,previous)
        if action=='cancel' and previous.get('state')=='cancelled' and previous.get('id')==identity:
            return previous
        if action == 'plan':
            _admission_recovery(target)
            if previous.get('state') in ACTIVE:
                raise ValueError('An update is already admitted; inspect or stop that exact job')
            if version != 'latest':
                parts(version)
            if owner_words and not owner_spoke:
                raise ValueError('Only a direct owner turn can consent to an update')
            mode = new_source_mode(source_mode,root=target)
            words = ' '.join(str(owner_words).split())
            # The mind interprets the direct owner's words. Code records exact
            # provenance and an explicitly selected mode, never a keyword vote.
            admitted = bool(words)
            value = {'format': 'helene-desktop-update-request.v2', 'id': uuid.uuid4().hex,
                'created': time.time(), 'program': str(target), 'tree': str(Path(tree).resolve()),
                'from_version': installed_version(target), 'version': version, 'source_mode': mode,
                'reason': str(reason), 'owner_words': words, 'phase': 'requested',
                'confirmed_by': 'owner-words' if admitted else '', 'state': 'confirmed' if admitted else 'awaiting'}
        elif action in ('confirm', 'decline'):
            if previous.get('state') != 'awaiting' or (identity and previous.get('id') != identity):
                raise ValueError('No matching pending update proposal')
            if previous.get('program') != str(target) or previous.get('from_version') != installed_version(target):
                raise ValueError('Installation changed; request a new update')
            if by != 'window' and (not owner_spoke or len(str(owner_words).strip()) < 2):
                raise ValueError('Direct owner confirmation is required')
            value = {**previous, 'state': 'confirmed' if action == 'confirm' else 'declined',
                     'confirmed_by': by, 'owner_words': str(owner_words), 'confirmed_at': time.time()}
            if action == 'confirm':
                mode=new_source_mode(previous.get('source_mode'),root=target)
                if source_mode is not None and new_source_mode(source_mode,root=target)!=mode:
                    raise ValueError('Source policy changed; request a new update')
                value['source_mode'] = mode
        elif action == 'reset' and by == 'window':
            # Dismiss the UI attempt, not the digest-bound cache or history.
            if (previous.get('id') != identity or previous.get('tree') != str(Path(tree).resolve())
                    or previous.get('program') != str(target) or previous.get('from_version') != installed_version(target)
                    or not download_actions(previous)['can_reset']):
                raise ValueError('No matching stopped download')
            if previous['state'] != 'cancelled':
                write(path(tree).parent / 'desktop-update-jobs' / (identity + '.cancel.json'),
                      {'id': identity, 'reason': 'Owner dismissed stopped download', 'at': time.time()})
                settle_cancel(tree, previous)
                if previous['state'] != 'cancelled':
                    raise ValueError('Download cancellation unconfirmed')
            value = {**previous, 'dismissed_at': time.time()}
        elif action == 'cancel':
            if previous.get('id') != identity or previous.get('state') not in ACTIVE:
                raise ValueError('No matching active job')
            if by == 'observer' and previous['state'] != 'attention' and (
                    previous['state'] == 'handed_off' or previous.get('helper') or previous.get('phase') == 'handoff'):
                raise ValueError('Update already handed off')
            write(path(tree).parent / 'desktop-update-jobs' / (identity + '.cancel.json'),
                  {'id': identity, 'reason': reason or 'Owner stopped update', 'at': time.time()})
            value = {**previous, 'cancel_requested': True}
            settle_cancel(tree,value)
        elif action == 'resume':
            if previous.get('cancel_requested') or cancelled(tree,previous.get('id','')):
                raise ValueError('Cancelled jobs cannot be revived; preserve their result and request new work')
            # Only session_pause may release an owner's pause. In particular
            # old paused records cannot prove they were ever confirmed.
            if previous.get('id') != identity or previous.get('state') != 'attention':
                raise ValueError('No matching resumable job')
            if by == 'window' or download_only(previous):
                if (previous.get('tree') != str(Path(tree).resolve()) or previous.get('program') != str(target)
                        or previous.get('from_version') != installed_version(target)
                        or not download_actions(previous)['can_resume']):
                    raise ValueError('No matching interrupted download')
                _admission_recovery(target)
            if previous.get('helper'):
                from .session_host import process_state
                if process_state(previous['helper']) not in ('absent','changed'):
                    raise ValueError('The admitted mechanical producer is live or unknown; inspect it instead of replaying')
            value = {**previous, 'state': 'confirmed', 'resume_requested': time.time()}
            if download_only(previous):
                for field in ('error', 'error_code', 'http_status'):
                    value.pop(field, None)
        else:
            raise ValueError('Expected status, plan, confirm, decline, cancel or resume')
        return _save(tree, value)


def cancelled(tree, identity):
    return (path(tree).parent / 'desktop-update-jobs' / (identity + '.cancel.json')).exists()


def checkpoint(owner, value, **changes):
    tree = Path(value['tree'])
    with transaction(path(tree)):
        current = status(tree)
        if current.get('id') != value['id']:
            raise RuntimeError('Update job identity changed; no effects admitted')
        from .update_supersession import blocked
        if blocked(value,protocol='desktop',current_tree=tree):raise RuntimeError('Programme replaced; this update is superseded')
        # A watcher may have selected this job just before a pause or cancel.
        # Claim the current generation under the same lock as session_pause.
        if 'execution_owner' in changes and current.get('state') != value.get('state'):
            return None
        value.update(changes)
        if cancelled(tree, value['id']):
            value['cancel_requested'] = True
        if current.get('state') == 'paused' and value.get('state') == 'running':
            # Keep the in-flight producer's local state separate. Progress is
            # not an implicit resume; final/error checkpoints still settle it.
            _save(tree, {**value, 'state': 'paused', 'paused_from': current.get('paused_from')})
        else:
            _save(tree, value)
    return value


def admit_install(owner, path, forceExtensions=False, sourceMode=None, browser_mode=None):
    """UI returns only after durable admission bound to this process generation."""
    from .python_updates import version
    from .session_host import control_path, process_state
    from . import owner_stop
    if owner_stop.stopped():
        raise RuntimeError('Owner Stop forbids update admission')
    if forceExtensions:
        raise ValueError('Incompatible-extension override is obsolete; use ordinary Update after resolving compatibility')
    archive = Path(path).resolve(strict=True)
    _admission_recovery(owner.root)
    if archive.suffix.lower() != '.zip' or not archive.is_file():
        raise ValueError('Choose a verified Hélène update ZIP')
    mode = new_source_mode(sourceMode,root=owner.root)
    if mode not in ('preserve', 'clean'):
        raise ValueError('Choose preserve or clean source mode')
    descriptor = read(control_path(owner.root))
    if not getattr(owner, 'session_host', False) or descriptor.get('pid') != os.getpid() or process_state(descriptor) != 'alive':
        raise RuntimeError('Update requires a confirmed persistent session owner')
    tree = owner.current().tree
    with archive.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    supersede_inactive_legacy(tree)
    with transaction(globals()['path'](tree)):
        previous = settle_cancel(tree,status(tree))
        if previous.get('state')=='cancelled':_save(tree,previous)
        if previous.get('state') in ACTIVE:
            if (previous.get('archive') == str(archive) and previous.get('archive_sha256') == digest
                    and previous.get('source_mode') == mode):
                return {'state': 'admitted', 'job': previous, 'reused': True}
            raise ValueError('This agent already owns an update job; inspect or stop it first')
        value = {'format': 'helene-desktop-update-request.v2', 'id': uuid.uuid4().hex,
            'kind': 'install', 'created': time.time(), 'program': str(owner.root.resolve()),
            'tree': str(tree.resolve()), 'agent_id': owner.current().id, 'from_version': version(owner.root),
            'archive': str(archive), 'archive_sha256': digest, 'source_mode': mode,
            'force_extensions': bool(forceExtensions), 'state': 'confirmed', 'phase': 'downloaded',
            'browser_mode': bool(getattr(owner,'browser_mode',False) if browser_mode is None else browser_mode),
            'confirmed_by': 'window', 'admission': {k: descriptor[k] for k in ('pid', 'birth', 'generation')}}
        _save(tree, value)
    return {'state': 'admitted', 'job': value, 'observer_may_close': True}


def admit_download(owner, url, sha256=None, sourceMode=None, browser_mode=None):
    """The ordinary Update click admits BEFORE network/extraction/model work."""
    from .python_updates import version, secure_url
    from .session_host import control_path, process_state
    from . import owner_stop
    if owner_stop.stopped():
        raise RuntimeError('Owner Stop forbids update admission')
    secure_url(url)
    if not str(url).startswith('https://'):
        raise ValueError('Update archives require HTTPS')
    if sha256 and not re.fullmatch('[a-fA-F0-9]{64}', sha256):
        raise ValueError('Invalid update SHA256')
    mode = new_source_mode(sourceMode,root=owner.root)
    if mode not in ('preserve','clean'):
        raise ValueError('Choose preserve or clean source mode')
    descriptor=read(control_path(owner.root))
    _admission_recovery(owner.root)
    if not getattr(owner,'session_host',False) or descriptor.get('pid')!=os.getpid() or process_state(descriptor)!='alive':
        raise RuntimeError('Update requires a confirmed persistent session owner')
    tree=owner.current().tree
    supersede_inactive_legacy(tree)
    with transaction(path(tree)):
        previous=settle_cancel(tree,status(tree))
        if previous.get('state')=='cancelled':_save(tree,previous)
        if previous.get('state') in ACTIVE:
            if previous.get('download_url')==url and previous.get('source_mode')==mode and previous.get('download_sha256')==(sha256 or ''):
                return {'state':'admitted','job':previous,'reused':True,'observer_may_close':True}
            raise ValueError('This agent already owns an update job')
        value={'format':'helene-desktop-update-request.v2','id':uuid.uuid4().hex,'kind':'download',
            'created':time.time(),'program':str(owner.root.resolve()),'tree':str(tree.resolve()),
            'agent_id':owner.current().id,'from_version':version(owner.root),'source_mode':mode,
            'browser_mode':bool(getattr(owner,'browser_mode',False) if browser_mode is None else browser_mode),
            'download_url':url,'download_sha256':sha256 or '', 'state':'confirmed','phase':'requested',
            'confirmed_by':'window','admission':{key:descriptor[key] for key in ('pid','birth','generation')}}
        _save(tree,value)
    return {'state':'admitted','job':value,'observer_may_close':True}


def admit_restore(owner, confirmed=False, browser_mode=None):
    """Admit the same clean installation work before any slow local staging."""
    from . import upstream_recovery
    from .python_updates import version
    from .session_host import control_path, process_state
    if confirmed is not True:
        raise ValueError('Подтверди возврат к upstream-коду')
    upstream_recovery._require_owner(owner)
    if not upstream_recovery.modern(owner.root):
        raise ValueError('This restore admission requires the current portable session')
    descriptor=read(control_path(owner.root))
    if (not getattr(owner,'session_host',False) or descriptor.get('pid')!=os.getpid()
            or process_state(descriptor)!='alive'):
        raise RuntimeError('Restore requires a confirmed persistent session owner')
    _admission_recovery(owner.root)
    agent=owner.current();tree=Path(agent.tree).resolve()
    if not getattr(agent,'enabled',True) or getattr(agent,'conflict',None):
        raise ValueError('Selected agent is not available for update work')
    root=str(Path(owner.root).resolve());installed=version(owner.root)
    supersede_inactive_legacy(tree)
    with transaction(path(tree)):
        previous=settle_cancel(tree,status(tree))
        if previous.get('state')=='cancelled':_save(tree,previous)
        if previous.get('state') in ACTIVE:
            if (previous.get('program')==root and previous.get('tree')==str(tree)
                    and previous.get('kind')=='install' and previous.get('operation')=='restore_upstream'
                    and previous.get('source_mode')=='clean' and previous.get('from_version')==installed):
                value=previous;reused=True
            else:
                raise ValueError('This agent already owns an update job; inspect or stop it first')
        else:
            value={'format':'helene-desktop-update-request.v2','id':uuid.uuid4().hex,
                'kind':'install','operation':'restore_upstream','created':time.time(),
                'program':root,'tree':str(tree),'agent_id':agent.id,'from_version':installed,
                'source_mode':'clean','state':'confirmed','phase':'requested','confirmed_by':'window',
                'browser_mode':bool(getattr(owner,'browser_mode',False) if browser_mode is None else browser_mode),
                'admission':{key:descriptor[key] for key in ('pid','birth','generation')}}
            _save(tree,value);reused=False
    return {'state':'admitted','job':value,'reused':reused,'operation_id':value['id'],
        'status':str(path(tree)),'observer_may_close':True}


def _run(owner, value):
    from . import owner_stop, python_updates as updater
    from .session_host import process_state
    tree = Path(value['tree'])
    stop = owner.stop  # engine restart replaces the Controller's Event
    def stopped():
        return (getattr(owner,'exiting',False) or stop.is_set()
                or owner_stop.stopped() or cancelled(tree, value['id']))
    if value.get('state') == 'running' and download_only(value):
        if _foreign_downloader(value):
            return  # do not seize the old writer or report its cancellation
        if not stopped():
            checkpoint(owner, value, state='attention', error_code='download_interrupted')
            return  # explicit resume, never a second install on startup
    if stopped():
        checkpoint(owner, value, state='cancelled', cancel_requested=True)
        return
    prior = value.get('execution_owner')
    current_owner = {'pid': os.getpid(), 'birth': __import__('psutil').Process().create_time()}
    if value.get('state') == 'running' and prior != current_owner:
        observed = process_state(prior or {})
        if observed not in ('absent', 'changed'):
            raise RuntimeError('Earlier update producer is live or unknown; rejoin it before another execution')
        if value.get('phase') not in ('downloaded', 'staged', 'preparing'):
            raise RuntimeError('Interrupted effect outcome requires observation; it is not replayed automatically')
    if checkpoint(owner, value, state='running', execution_owner=current_owner) is None:
        return
    owner.update_job = value
    owner.update_cancelled = stopped
    if value.get('operation')=='restore_upstream':
        try:
            if value.get('kind')!='install' or value.get('source_mode')!='clean':
                raise ValueError('Restore job is not an admitted clean installation')
            from .upstream_recovery import restore_owned
            result=restore_owned(owner,operation=value['id'])
            checkpoint(owner,value,state='handed_off',result=result,phase='handoff')
        finally:
            owner.update_job=None
            owner.update_cancelled=None
        return
    if not value.get('archive'):
        checkpoint(owner, value, phase='downloading')
        if value.get('download_url'):
            download_url = value['download_url']
            download_sha = value.get('download_sha256') or value.get('resolved_download_sha256')
        else:
            tag = value['version']
            url = updater.release_endpoint(owner, tag)
            release = updater.update_check(owner, url)
            if not release['newer']:
                raise ValueError('Requested release is not newer than the installed version')
            download_url, download_sha = release['url'], release['sha256']
            checkpoint(owner, value, download_url=download_url, download_sha256=download_sha)
        if stopped():
            raise InterruptedError('Owner stopped update before download')
        downloaded = updater.update_download(owner, download_url, download_sha)
        updater._wait_pause(owner)  # a transfer can finish while the job is paused
        checkpoint(owner, value, phase='downloaded', archive=downloaded['path'], archive_sha256=downloaded['sha256'])
    with Path(value['archive']).open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != value['archive_sha256']:
            raise ValueError('Admitted archive changed')
    if stopped():
        raise InterruptedError('Owner stopped update before preparation')
    owner.update_job = value
    owner.update_cancelled = stopped
    try:
        result = updater.update_install(owner, value['archive'], forceExtensions=value.get('force_extensions', False),
                                        sourceMode=value['source_mode'])
        checkpoint(owner, value, state='handed_off', result=result, phase='handoff')
    finally:
        owner.update_job = None
        owner.update_cancelled = None


def _settle_windows_handoff(tree, new, job):
    """The incoming host can close its committed job, never replay shell cleanup."""
    from . import desktop_layout, portable_update, program_state, session_host, update_progress
    from .update_supersession import _producer
    identity = job.get('id')
    helper = job.get('helper')
    try:
        if (job.get('format') != 'helene-desktop-update-request.v2' or job.get('phase') != 'handed_off'
                or not re.fullmatch('[a-f0-9]{32}', identity) or not job.get('confirmed_by')
                or job.get('kind') not in (None, 'download', 'install') or job.get('operation')
                or job.get('source_mode') not in ('clean', 'preserve')
                or not re.fullmatch(r'4\.\d+\.\d+', job['from_version'])
                or job.get('tree') != str(tree.resolve()) or job.get('staging') != str(new.parent)
                or not _producer(helper) or helper.get('job_id') != identity
                or helper.get('target') != job['program']):return
        observed = session_host.process_state(helper)
        if observed not in ('absent', 'changed'):return
        old = Path(job['program'])  # Already removed is possible. Never require old package bytes.
        metadata = read(new/'python-app.json')
        if (new.name != 'Helene' or not desktop_layout.portable(new) or metadata.get('target') != 'windows-x86_64'
                or not re.fullmatch(r'4\.\d+\.\d+', metadata['version'])
                or program_state.release_operation(old, new.parent) != identity):return
        folder = program_state.operation_root(new)
        if read(program_state._plain(folder/'incoming-job.json')) != {
                'id':identity, 'path':str(path(tree).resolve()), 'program':str(old), 'incoming':str(new)}:return
        receipt = program_state._plain(folder/'python-migration.json')
        note = read(receipt)
        proof = note.get('startup_proof')
        progress = program_state._plain(program_state.progress(new, note['id'], create=False))
        if (note.get('format') != 'helene-python-migration.v1' or note.get('state') != 'completed'
                or note.get('installation_flow') != portable_update.FORMAT or note.get('remove_old') is not False
                or note.get('windows_update_job') != identity or note.get('old_root') != str(old)
                or note.get('new_root') != str(new) or note.get('source_policy') != job['source_mode']
                or not isinstance(note.get('data_paths'), list) or job['tree'] not in note['data_paths']
                or not isinstance(note.get('retirement'), dict) or not isinstance(note.get('cleanup_errors'), list)
                or not isinstance(proof, dict) or proof.get('control_only') or job.get('progress') != str(progress)):return
        if proof.get('stopped'):
            if proof.get('root') != str(new):return
        elif proof.get('remote'):
            if not proof.get('connected'):return
        elif not proof.get('channel_pid') or proof.get('tree') not in note['data_paths']:return
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return  # An unreadable identity or receipt is not a terminal observation.
    with transaction(path(tree)):
        if status(tree) != job or read(receipt) != note:return
        stopped = job.get('cancel_requested') or cancelled(tree, identity) or proof.get('stopped')
        # Startup writes a provisional False. Only the helper's final outcome
        # has a reason (including the empty string on successful removal).
        retirement = note['retirement']
        errors = list(note['cleanup_errors'])
        if 'reason' not in retirement and retirement.get('old_folder_removed') is not True:
            retirement = {'old_folder_removed':None, 'reason':'cleanup_unconfirmed'}
            errors.append('Windows update interrupted after startup. Check shortcuts and previous folder: '+str(old))
            try:write(receipt, dict(note, retirement=retirement, cleanup_errors=errors))
            except OSError as exc:errors.append(str(exc))
        result = {'installed_root':str(new), 'effect':'committed', 'startup_receipt':note['id'],
                  'retirement':retirement, 'old_folder_removed':retirement.get('old_folder_removed'),
                  'cleanup_unconfirmed':retirement.get('reason') == 'cleanup_unconfirmed', 'cleanup_errors':errors}
        state = 'cancelled' if stopped else 'completed'
        now = time.time()
        # Other roster entries see the extraction's progress, not this job.
        # Close only its own receipt, without repinning a newer operation.
        row = read(progress)
        if (row.get('id') == note['id'] and row.get('target') == str(new)
                and row.get('stage') in ('starting', 'removing_old')):
            try:write(progress, dict(row, **result, stage=state, label=update_progress.LABELS[state],
                                    finished_at=now, updated_at=now))
            except OSError as exc:errors.append(str(exc))
        if stopped:job['cancel_requested'] = True
        _save(tree, dict(job, state=state, phase='completed', terminal_at=now,
                         producer_states={'helper':observed}, result=result))


def consume(owner):
    """Reconcile existing work under the session host; never revive cancellation."""
    from . import agents, owner_stop, python_updates as updater
    if (getattr(owner,'exiting',False) or owner.stop.is_set()
            or owner_stop.stopped() or getattr(owner,'bootstrap',False)):
        return
    for agent in agents.roster(owner.root):
        if not agent.enabled or agent.conflict:
            continue
        value = status(agent.tree)
        if value.get('from_version')=='3.10.0' and value.get('state') in ACTIVE:
            supersede_inactive_legacy(agent.tree)
            value=status(agent.tree)
        if os.name == 'nt' and value.get('state') == 'handed_off':
            _settle_windows_handoff(agent.tree, owner.root.resolve(), value)
            continue
        if _settling(agent.tree, value):
            with transaction(path(agent.tree)):
                value = status(agent.tree)
                prior=dict(value);settle_cancel(agent.tree,value)
                if value!=prior:_save(agent.tree,value)
            continue
        if value.get('kind')=='migration' or value.get('state') not in ('confirmed', 'running'):
            continue
        if value.get('program') != str(owner.root.resolve()) or value.get('tree') != str(agent.tree.resolve()):
            continue
        if value.get('from_version') != updater.version(owner.root):
            checkpoint(owner, value, state='superseded', error='Installation changed; prior work retained')
            continue
        try:
            with owner.selection(agent.id):
                _run(owner, value)
        except Exception as exc:
            pending,observation=producers_pending(value)
            state = 'cancelled' if cancelled(agent.tree,value['id']) and not pending else 'attention'
            details = {'http_status': exc.code} if isinstance(exc, urllib.error.HTTPError) else {}
            checkpoint(owner, value, state=state, error=f'{type(exc).__name__}: {exc}', **details)
        finally:
            owner.update_job = None
            owner.update_cancelled = None
        owner.event('desktop-update-request', {'id': value['id'], 'state': value['state'], 'source_mode': value['source_mode']})


def watch(owner, stop):
    while not stop.wait(.5):
        try:
            with owner.update_watch_lock:
                if not stop.is_set():
                    consume(owner)
        except Exception as exc:
            owner.event('desktop-update-request-error', {'error': str(exc)})
