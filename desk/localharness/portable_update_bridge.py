"""One 3.10 handoff, two runtimes, no activation of a private successor.

The 3.10 controller owns the job until its admission receipt, then exits. Its
incoming helper publishes only package bytes (+ explicitly reviewed changes).
A second helper from Downloads acknowledges custody, waits out the first PID
and its locked DLLs and only then imports the old profile. The usual desktop
startup proof, not either helper's exit, completes the update job.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from contextvars import ContextVar
from types import SimpleNamespace

if __name__ == '__main__':
    # The second interpreter is the packaged runtime in Downloads, not a
    # system interpreter or the old helper's already-loaded localharness.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from localharness.portable_update_bridge import _resume
    raise SystemExit(_resume(json.loads(sys.argv[1])))

from . import desktop_layout, desktop_update_request as jobs, owner_stop, session_exit
from . import legacy_desktop, portable_update, program_state, python_source_updater as updater
from .config_transaction import transaction
from .first_start import plain
from .package_notice import read, write
from .windows_paths import Path

# Only this thread between the verified Downloads handoff and completion of
# profile binding may carry its own live job through a legacy directory move.
_importing = ContextVar('desktop_legacy_import', default=None)


def moving_job(tree, value):
    current = _importing.get()
    if current is None:return False
    args, helper, _ = current
    return bool(args.job and jobs.path(tree) == args.job and value.get('tree') == str(tree)
                and value.get('id') == args.job_id and value.get('program') == str(args.old)
                and value.get('helper') == helper and value.get('state') == 'handed_off')


def moved_profile(old, new):
    """Called after a verified move and before the durable move marker clears."""
    current = _importing.get()
    if current is None:return
    args, _, aliases = current
    aliases[str(old)] = str(new)
    if args.job != jobs.path(old):return
    target = plain(jobs.path(new))
    with transaction(target):
        value = read(target)
        if not moving_job(old, value):raise ValueError('Update job changed during profile move')
        jobs._save(new, dict(value, tree=str(new), legacy_tree=str(old)))
        args.job = target


def _scratch(program):
    # 3.10 stores a clean preparation *inside* its named release. Its preserve
    # overlay instead keeps the helper and receipt in the temporary wrapper.
    return (program / '.helene/portable-stage' if program_state._WRAPPER.fullmatch(program.parent.name)
            else program.parent)


def _prepared(program):
    key = hashlib.sha256(str(program).encode()).hexdigest()[:16]
    return plain(_scratch(program) / ('prepared-install-' + key + '.json'))


def _check_job(args, mode, operation, trees):
    if not args.job:
        if args.job_id or (args.new / '.helene/incoming-job.json').exists():
            raise ValueError('Missing desktop update job')
        return
    job = read(plain(args.job))
    tree = job.get('tree')
    reference = read(plain(args.new / '.helene/incoming-job.json'))
    suffix = ('recovery-' if job.get('operation') == 'restore_upstream' else '') + args.job_id
    if (tree not in trees or plain(jobs.path(tree)) != args.job or not args.job_id
            or job.get('format') != 'helene-desktop-update-request.v2' or job.get('id') != args.job_id
            or job.get('program') != str(args.old) or job.get('staging') != str(args.staging)
            or job.get('source_mode') != mode or job.get('from_version') != '3.10.0'
            or operation != suffix or job.get('state') not in ('running', 'handed_off', 'paused')
            or reference != {'id':args.job_id, 'path':str(args.job), 'program':str(args.old), 'incoming':str(args.new)}):
        raise ValueError('Desktop update job differs from the prepared handoff')


def _validate(args):
    """Check the old protocol before writing admission, and again at cutover."""
    from .app_migration import discover
    from .python_platform import require_runtime
    old, new, stage = map(plain, (args.old, args.new, args.staging))
    if (old != args.old or new != args.new or stage != args.staging or new != stage / 'Helene'
            or not re.fullmatch(r'updater-admitted(?:-[0-9a-f]{32})?\.json', args.admission_name)
            or args.cleanup or args.archive or args.pid <= 0 or not desktop_layout.portable(new)):
        raise ValueError('Unexpected desktop updater invocation')
    require_runtime(new, old)
    slot = legacy_desktop._slot(new, plain(desktop_layout.home().parent / '.praxis-desktop'))
    active, stock = legacy_desktop._identify(slot, sender=args)
    if (old != active or old == new or new not in stock or not (slot / 'active.json').is_file()
            or read(old / 'python-app.json').get('version') != '3.10.0'
            or updater.active_update(old).exists() or (desktop_layout.home() / 'desktop').exists()):
        raise ValueError('Previous desktop generation changed or is not ready to import')
    proof = read(plain(new / '.helene/portable-stage/binding.json'))
    operation = program_state._identity(proof['operation'])
    if proof != program_state._binding(old, stage, operation):
        raise ValueError('Desktop update staging identity differs')
    choice = read(plain(new / '.helene/source-choice.json'))
    mode = choice.get('mode')
    prepared = read(_prepared(new))
    note = prepared['note']
    if (choice.get('format') != 'helene-source-choice.v1' or mode not in ('clean', 'preserve')
            or args.source_mode not in (None, mode) or note.get('source_policy') != mode
            or any(row.get('old') != str(old) or row.get('new') != str(new) for row in (choice, prepared))
            or note.get('state') != 'prepared' or note.get('old_root') != str(old)
            or read(plain(new / 'python-migration.json')) != note):
        raise ValueError('Legacy source choice or prepared operation changed')
    program_state._identity(note['id'])
    if mode == 'clean':
        from . import clean_update
        if (prepared.get('format') != clean_update.FORMAT or note.get('clean_switch') != clean_update.FORMAT
                or note.get('new_root') != str(new) or note.get('old_directory_identity') != program_state._file_id(old)
                or program_state.release_operation(old, stage) != operation):
            raise ValueError('Legacy clean release binding changed')
    else:
        if (prepared.get('format') != 'helene-prepared-install.v1' or prepared.get('folder_switch') is not False
                or note.get('new_root') != str(old) or note.get('update_source') != str(new)
                or not choice.get('require_review') or note.get('source_choice') != choice
                or stage != program_state.staging(old, operation)):
            raise ValueError('Legacy preserve preparation differs')
    from .agents import update_roster
    active_agents, _ = update_roster(old)
    if not active_agents:
        raise RuntimeError('No active profile can confirm migration; resume a returned profile before updating')
    rows = discover(old)['agents']
    # 3.10 POSIX Connect allowed a home elsewhere. Refuse an unsupported
    # layout while the old UI is still there to report it, not after shutdown.
    from .portable_profile import desktop_tree
    for row in rows:
        desktop_tree(desktop_layout.home()/'desktop', row['tree'],
                     peer=row['relative'] != 'helene.json', legacy=True)
    trees = list(dict.fromkeys(row['tree'] for row in rows))
    if trees != list(dict.fromkeys(note['old_data_paths'])):
        raise ValueError('Desktop profile selection changed during update')
    _check_job(args, mode, operation, trees)
    return {'mode':mode, 'trees':trees, 'old_id':program_state._file_id(old), 'binding':proof,
            'prepared':hashlib.sha256(_prepared(new).read_bytes()).hexdigest(), 'id':note['id']}


def overlay(program):
    """Map the *reviewed* 3.10 result to the single working app and tree.

    Never copy prepared settings, the in-place overlay's scratch code/ tree,
    or the old root. Validate the original review against its original paths.
    """
    from . import code_transition, source_merge, update_composition, update_profile, update_source
    program = plain(program)
    choice = read(plain(program / '.helene/source-choice.json'))
    if choice.get('mode') == 'clean':return None
    old = plain(choice['old'])
    record = read(plain(program / 'code-transition-plan.json'))
    prepared = read(_prepared(program))
    if (choice.get('mode') != 'preserve' or not choice.get('require_review')
            or choice != update_source.selected(old, program) or choice != prepared['note'].get('source_choice')
            or record.get('format') != 'helene-code-plan.v1' or record.get('old') != str(old)
            or record.get('choice') != choice or not record.get('require_review') or not record.get('plans')
            or [row['source'] for row in record['plans']] != record.get('sources')
            or update_profile.selection(old) != prepared.get('selection')):
        raise ValueError('Preserve requires the original reviewed desktop source selection')
    code_transition.validate(program)
    output = {}
    accepted = None
    for row in record['plans']:
        directory = plain(row['directory'])
        plan = read(plain(directory / 'plan.json'))
        if (not plan.get('require_review') or plan.get('state') != 'ready'
                or plan.get('local_path') != row['source'] or plan['files']['incoming'] != record['incoming']
                or (accepted is not None and accepted != plan['result'])):
            raise ValueError('The desktop needs one independently reviewed source tree')
        accepted = plan['result']
        for name in set(record['incoming']) | set(accepted):
            source_merge.relative(name)
            if record['incoming'].get(name) != accepted.get(name):
                output['tree/' + name] = ((plain(directory / 'result' / name), accepted[name]['sha256'])
                                          if name in accepted else None)
    if not plain(update_composition.overlay_path(program)).is_file():
        raise ValueError('Reviewed desktop application selection is missing')
    for name, row in update_composition.selected_files(program).items():
        output[name] = None if row.get('delete') else (plain(row['source']), row['sha256'])
    return output


def _stopped(args, binding, visible=None):
    home = desktop_layout.home()
    if (owner_stop.stopped() or owner_stop.present(home/'data/owner-stop.json')
            or owner_stop.present(home/'desktop/owner-stop.json')):return True
    trees = [*binding['trees'], *binding.get('aliases', {}).values()]
    for program in (args.old, args.new, visible):
        if program is None:continue
        if (owner_stop.present(program / 'owner-stop.json') or owner_stop.present(program / '.helene/exit-request.json')
                or any(owner_stop.present(session_exit.profile_path(program, tree)) for tree in trees)):
            return True
    if visible and owner_stop.present(session_exit.path(visible)):return True
    if args.job:
        job = read(args.job)
        if job.get('id') != args.job_id or jobs.path(job['tree']) != args.job:
            raise ValueError('Desktop update job changed during cutover')
        if (job.get('state') not in ('running', 'handed_off') or job.get('cancel_requested')
                or jobs.cancelled(job['tree'], args.job_id)):
            return True
    if binding['mode'] == 'preserve':
        for tree in trees:
            if owner_stop.present(Path(tree) / 'memory/.control/autonomy-paused.json'):return True
            if (owner_stop.pause_generation(tree) or {}).get('paused'):return True
    return False


def _admit(args, name):
    import psutil
    target = plain(_scratch(args.new) / name)
    if target.exists():raise ValueError('Desktop updater admission already exists')
    write(target, {'pid':os.getpid(), 'birth':psutil.Process().create_time(), 'target':str(args.old),
                   'runtime':str(Path(sys.executable).resolve()), 'job_id':args.job_id, 'preparation_completed':True})


def _environment(args, visible):
    from .update_process import permanent_environment
    env = permanent_environment()
    home = desktop_layout.home()
    env['HELENE_USER_DATA'] = str(home / 'data' if os.name == 'nt' else home)
    env['HELENE_RECOVERY_AUTOMATIC'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    # Linux's launcher exported the private Qt/runtime closure. Do not retain
    # a search path under the directory which is about to disappear.
    if env.get('LD_LIBRARY_PATH'):
        paths = []
        for item in env['LD_LIBRARY_PATH'].split(':'):
            path = Path(item)
            for previous in (args.new, args.old):
                if path.is_relative_to(previous):
                    path = visible / path.relative_to(previous)
                    break
            if not path.is_relative_to(desktop_layout.home().parent / '.praxis-desktop'):
                paths.append(str(path) if item else '')
        if paths:env['LD_LIBRARY_PATH'] = ':'.join(paths)
        else:env.pop('LD_LIBRARY_PATH')
    return env


def _handoff(args, binding, visible):
    from .python_updates import await_admission
    from .update_process import background_flags, interpreter_for, python_launch
    name = 'updater-admitted-' + uuid.uuid4().hex + '.json'
    packet = {'old':str(args.old), 'new':str(args.new), 'pid':os.getpid(), 'binding':binding,
              'browser':args.browser, 'job':str(args.job) if args.job else '', 'job_id':args.job_id,
              'admission_name':name}
    helper = plain(visible / 'app/localharness/portable_update_bridge.py')
    if not helper.is_file():raise ValueError('Published update helper is missing')
    command, cwd = python_launch([str(interpreter_for(visible)), os.fspath(helper), json.dumps(packet)], visible)
    command.insert(1, '-B')  # embedded Windows Python can ignore environment flags
    process = subprocess.Popen(command, executable=command[0], cwd=cwd, env=_environment(args, visible),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=background_flags(), start_new_session=os.name != 'nt')
    admitted = await_admission(process, _scratch(args.new), args.old, receipt_name=name)
    updater._job_report(args, 'handed_off', helper=admitted, installed_candidate=str(visible))
    return 0


def enter(args):
    """Called by the 4.0 helper copied and started by an unmodified 3.10."""
    from . import desktop_downloads, desktop_status
    with transaction(_prepared(args.new), timeout_sec=0):
        binding = _validate(args)
        stopped = lambda: _stopped(args, binding)
        if stopped():raise InterruptedError('Owner stopped before desktop update admission')
        _admit(args, args.admission_name)
        try:
            updater.wait_owner(args.pid, stopped=stopped)
            if stopped():raise InterruptedError('Owner stopped before desktop publication')
            with desktop_status.show('downloads'):
                if _validate(args) != binding:raise ValueError('Desktop update changed after admission')
                visible = desktop_downloads.publish(args.new, overlay=overlay(args.new), stopped=stopped)
            if _stopped(args, binding, visible):raise InterruptedError('Owner stopped before desktop handoff')
            return _handoff(args, binding, visible)
        except BaseException as exc:
            updater._job_report(args, 'attention', error=f'{type(exc).__name__}: {exc}')
            raise


def _resume(packet):
    """Downloads process. Never import or execute the hidden helper again."""
    from . import desktop_downloads, desktop_status, migration_lifecycle
    from python_migrate import installation_lock
    visible = plain(Path(__file__).parents[2])
    source = plain(packet['new'])
    args = SimpleNamespace(old=plain(packet['old']), new=source, staging=source.parent,
        pid=packet['pid'], browser=packet['browser'], job=plain(packet['job']) if packet['job'] else None,
        job_id=packet['job_id'], admission_name=packet['admission_name'], cleanup=False, archive=[], source_mode=None)
    binding = _validate(args)
    if binding != packet['binding'] or visible.is_relative_to(desktop_layout.home().parent / '.praxis-desktop'):
        raise ValueError('Desktop handoff identity changed')
    stopped = lambda: _stopped(args, binding, visible)
    if stopped():raise InterruptedError('Owner stopped before accepting desktop handoff')
    _admit(args, args.admission_name)
    try:
        updater.wait_owner(args.pid, stopped=stopped)
        if stopped():raise InterruptedError('Owner stopped before profile import')
        helper = read(_scratch(source) / args.admission_name)
        if args.job and read(args.job).get('helper') != helper:
            raise ValueError('Desktop update helper handoff was not confirmed')
        with desktop_status.show('profile', startup=not args.browser):
            migration_lifecycle.quiescent(args.old)
            desktop_downloads.verify(source, visible, overlay=overlay(source))
            if _validate(args) != binding:raise ValueError('Previous desktop changed during handoff')
            materials = read(plain(source / 'source-materials.json')) if binding['mode'] == 'preserve' else None
            if materials is not None and (materials.get('id') != binding['id'] or materials.get('target') != str(args.old)):
                raise ValueError('Reviewed source job receipt changed')
            if stopped():raise InterruptedError('Owner stopped before profile import')
            binding['aliases'] = {}
            token = _importing.set((args, helper, binding['aliases']))
            try:desktop_layout.prepare(visible, stopped=stopped)
            finally:_importing.reset(token)
        with installation_lock(visible):
            return _start(args, visible, binding, materials, stopped)
    except BaseException as exc:
        # A failed move can leave the journal at the new location but not
        # yet rebound. Never recreate the old peer tree to report a failure.
        if args.job and args.job.exists():
            updater._job_report(args, 'attention', error=f'{type(exc).__name__}: {exc}')
        raise


def _start(args, visible, binding, materials, stopped):
    from .app_migration import discover
    rows = discover(visible)['agents']
    paths = [row['tree'] for row in rows]
    aliases = binding['aliases']
    if [aliases.get(path, path) for path in binding['trees']] != paths:
        raise ValueError('Desktop profiles changed during import')
    note = {'format':'helene-python-migration.v1', 'id':binding['id'], 'state':'prepared',
            'old_root':str(args.old), 'new_root':str(visible), 'data_paths':paths, 'old_data_paths':binding['trees'],
            'normal_python_update':True, 'source_policy':binding['mode'], 'installation_flow':portable_update.FORMAT,
            'legacy_desktop_retired':True, 'remove_old':False,
            'source_paths':[{'old':str(args.old / 'tree'), 'selected':str(visible / 'tree')}
                            for row in rows if row['value'].get('mode') != 'remote']}
    if aliases:
        from .data_relocation import FORMAT
        note['data_relocation'] = {'format':FORMAT, 'state':'retired', 'aliases':aliases}
    if materials is not None:
        write(program_state.operation_root(visible, create=True) / 'source-materials.json',
              dict(materials, target=str(visible)))
    if args.job:jobs.bind_incoming(read(args.job), visible)
    return portable_update.start(SimpleNamespace(**{**vars(args), 'new':visible}), note, stopped)
