"""Switch visible desktop extractions. Never stage, move or retire the roster.

The running application owns preparation and source review. The new helper
only admits its own published extraction, waits for the old host to release
the profile and starts the ordinary application. On Windows only that helper
may retire its verified predecessor after startup. No active-program pointer.
"""
from __future__ import annotations

import os
import subprocess
import time
import uuid

from . import desktop_layout, program_state
from .package_notice import read, write
from .windows_paths import Path

FORMAT = 'helene-desktop-update.v1'
# SHA-256 of Helene/python-package-files.json from each verified Windows ZIP.
# An editable local file list cannot authorize deleting extra files. Future
# incoming helpers add their predecessor here; unknown builds stay on disk.
WINDOWS_INVENTORIES = {
    '4.0.0': 'e582190a05eeaf8171acbf29a6fc5aecfaf73ad44162f9d1b255ab18aaa57c54',
    '4.0.1': '5a0e4a50705fd7e889743a26d5f2b2e1a7645a70295b85f645a4dc48c8891618',
    '4.0.2': '5c33447f8e0184cd8afe2ab6b8328f4542cfe8383d673ee7270a61e84d88d944',
    '4.0.3': 'f4e79aab000b212491767caa79ce8437f0c785a45e3e30942ae1049d870e2e3a',
}
MANUAL = ('Для перехода между старой и новой схемами закрой Hélène и распакуй '
          'новый ZIP в отдельную папку вне профиля Helene и .praxis-desktop. '
          'Запусти приложение оттуда. Прежняя программа и данные сохранены.')


def _legacy_stage(old, new):
    """Leave identification, not deletion authority, for the 3.10 importer.

    Clean senders already wrote this proof. A preserve sender may instead
    leave an unnamed scratch sibling or a nested extraction under OLD.
    Never change its previous proof, settings, job or active pointer.
    """
    stage = new.parent
    if (new.name != 'Helene' or not stage.name.startswith(('Helene-update-', '.helene-update-'))
            or '.praxis-desktop' not in old.parts or not read(old/'python-app.json').get('portable_seed')):
        return
    identity = stage.name.split('update-', 1)[1]
    if stage != program_state.staging(old, identity):return
    path = program_state._plain(new/'.helene/portable-stage/binding.json')
    if not path.exists():write(path, program_state._binding(old, stage, identity))


def selected(old, new):
    """Old senders must refuse before admitting shutdown or legacy migration."""
    before, after = desktop_layout.portable(old), desktop_layout.portable(new)
    if not (before or after):return False
    old, new = program_state._plain(old), program_state._plain(new)
    if not before or not after:raise ValueError(MANUAL)
    home = program_state._plain(desktop_layout.home())
    for root in (old, new):
        if any(root.is_relative_to(base) or base.is_relative_to(root)
               for base in (home, home.parent/'.praxis-desktop')):
            raise ValueError(MANUAL)
    from .clean_update import roots
    roots(old, new)
    if new.name != 'Helene' or not program_state.release_operation(old, new.parent):
        raise ValueError('A desktop update needs its own visible release folder')
    for name in ('helene.json', 'agents', 'kit-birth.json'):
        if os.path.lexists(new/name):raise ValueError(MANUAL)
    return True


def _profiles(old, new):
    from .agents import update_roster
    from .app_migration import discover
    from .clean_update import _outside
    from .life_storage import check_transition
    active, held = update_roster(old)
    if held and not active:
        raise RuntimeError('No active profile can confirm migration; resume a returned profile before updating')
    profiles = []
    for row in discover(old)['agents']:
        tree = _outside(row['tree'], old, new)
        remote = row['value'].get('mode') == 'remote'
        if not tree.is_dir():raise ValueError('Selected agent data is unavailable')
        if not remote:
            check_transition(tree, tree, new, new/'tree')
            if row['code'] != old/'tree':raise ValueError('Unexpected desktop source selection')
        profiles.append({'relative':row['relative'], 'tree':str(tree), 'remote':remote})
    return profiles


def prepare(old, new, progress, *, mode):
    from . import code_transition, portable_app_publication, source_materials, update_source
    from .python_source_updater import prepared_install_path
    if not selected(old, new):raise ValueError(MANUAL)
    path = prepared_install_path(new)
    if path.exists():return validate(old, new, read(path), mode)
    profiles = _profiles(old, new)
    trees = [row['tree'] for row in profiles]
    note = {'format':'helene-python-migration.v1', 'id':uuid.uuid4().hex, 'state':'prepared',
            'old_root':str(old), 'new_root':str(new), 'data_paths':trees, 'old_data_paths':trees,
            'normal_python_update':True, 'source_policy':mode, 'installation_flow':FORMAT,
            'remove_old':False, 'source_paths':[{'old':str(old/'tree'), 'selected':str(new/'tree')}
                                               for row in profiles if not row['remote']]}
    if mode == 'preserve':
        choice = update_source.selected(old, new)
        if not choice or choice['mode'] != mode or not choice.get('require_review'):
            raise ValueError('Preserving desktop source requires its independent review')
        note['portable_folder_switch'] = True
        code_transition.prepare(old, new, note, progress=progress)
        portable_app_publication.publish(new)
        code_transition.validate(new)
        source_materials.capture(new, note)
    elif mode != 'clean':raise ValueError('Choose clean or preserve')
    value = {'format':FORMAT, 'old':str(old), 'new':str(new), 'profiles':profiles,
             'operation':program_state.release_operation(old, new.parent), 'note':note,
             'progress':str(progress.path) if progress else ''}
    write(path, value)
    if progress:progress.phase('prepared', preparation_completed=True)
    return value


def validate(old, new, value, mode=None, *, final=False):
    from . import clean_update, code_transition
    note = value.get('note', {})
    policy = note.get('source_policy')
    if (not selected(old, new) or value.get('format') != FORMAT or value.get('old') != str(old)
            or value.get('new') != str(new) or note.get('old_root') != str(old)
            or note.get('new_root') != str(new) or note.get('installation_flow') != FORMAT
            or note.get('remove_old') is not False or note.get('state') != 'prepared'
            or value.get('operation') != program_state.release_operation(old, new.parent)
            or policy not in ('clean', 'preserve') or (mode and mode != policy)):
        raise ValueError('Desktop update binding differs')
    program_state._identity(note['id'])
    if policy == 'clean':
        if not clean_update.selected(old,new):raise ValueError('Clean source consent is missing')
    else:
        from .update_source import choice_path
        choice = read(choice_path(new))
        if not choice.get('require_review') or choice.get('mode') != policy or choice != note.get('source_choice'):
            raise ValueError('Desktop review policy changed')
        record=read(program_state.operation_root(new)/'code-transition-plan.json')
        if (record.get('choice')!=choice or not record.get('plans') or not record.get('require_review')
                or not record.get('selected_upstream')):
            raise ValueError('Reviewed desktop composition is missing')
        if final:code_transition.validate(new)
    if final:
        profiles = _profiles(old, new)
        if profiles != value['profiles'] or [row['tree'] for row in profiles] != note['data_paths']:
            raise ValueError('Desktop profiles changed during update')
    return value


def run(args, value, stopped):
    from . import migration_lifecycle
    if stopped():raise InterruptedError('Owner stopped desktop update')
    # The old session has closed its observers and exited. Never stop an
    # unrelated application which may have since acquired the same data.
    migration_lifecycle.quiescent(args.old)
    validate(args.old.resolve(), args.new.resolve(), value, final=True)
    # 4.0.0–4.0.3 prepare the same v1 note with remove_old=False. Never turn
    # the note into deletion authority. Only the live incoming helper knows
    # which physical copy it waited for; neither manual open nor 3.10 does.
    previous = None
    if os.name == 'nt' and getattr(args, 'job', None) and value['operation'] == args.job_id:
        from . import desktop_retirement
        previous = desktop_retirement.identity(args.old)
    return start(args, value['note'], stopped, previous=previous)


def check_launcher(new):
    # GUI startup uses pythonw; it doesn't demonstrate that a Shell link
    # can still open the launcher. Check the actual distributed entries.
    from .app_components import digest
    inventory = read(program_state._plain(new/'python-package-files.json')).get('files')
    for name in ('helene.exe', 'app/windows_start.py'):
        if not isinstance(inventory,dict) or digest(program_state._plain(new/name)) != inventory.get(name):
            raise ValueError('Windows launcher differs from the update package')


def _finish_windows(args, old, new, previous, current, stopped, progress):
    from . import desktop_retirement, desktop_update_request as jobs, windows_shortcuts
    from .app_migration import write_note
    # A committed profile is not rolled back on a shell or filesystem error.
    # Never infer permission to retry cleanup from this durable result.
    outcome = {'old_folder_removed': False}
    try:
        job = read(args.job)
        if (current.get('cleanup_errors') or current['startup_proof'].get('stopped') or stopped()
                or job.get('state') != 'handed_off' or job.get('id') != args.job_id
                or not job.get('confirmed_by') or job.get('format') != 'helene-desktop-update-request.v2'
                or current.get('old_root') != str(old) or current.get('new_root') != str(new)
                or job.get('program') != str(old) or job.get('staging') != str(new.parent)
                or job.get('tree') not in current['data_paths'] or job.get('operation')
                or job.get('from_version') != read(old/'python-app.json').get('version')
                or job.get('helper', {}).get('pid') != os.getpid()
                or read(jobs.incoming_reference(new)) != {'id':args.job_id,'path':str(args.job),
                                                          'program':str(old),'incoming':str(new)}
                or program_state.release_operation(old,new.parent) != args.job_id
                or desktop_retirement.identity(old) != previous):
            return
        check_launcher(new)
        current['shortcuts_updated'] = []
        windows_shortcuts.after_update(old,new,changed=current['shortcuts_updated'])
        login = current['login_migration']
        if 'changed-elsewhere' in login.get('outcomes',{}).values() or login.get('state') in ('owner-changed','pending'):
            outcome['reason'] = 'login-changed'
        else:
            progress.phase('removing_old')
            outcome = desktop_retirement.retire(old,new,expected=previous,stopped=stopped,
                expected_manifest=WINDOWS_INVENTORIES.get(job['from_version']))
            if outcome['reason'] == 'cleanup_incomplete':
                current['cleanup_errors'].append('Windows could not finish removing '+str(old))
    except (OSError,ValueError,RuntimeError,KeyError,TypeError) as error:
        outcome['reason'] = 'cleanup-incomplete'
        current['cleanup_errors'].append(str(error))
    current['retirement'] = outcome
    try:write_note(new,current)
    except OSError as error:current['cleanup_errors'].append(str(error))


def start(args, note, stopped, *, previous=None):
    """The visible helper starts the actual program after any legacy import."""
    from . import app_migration, migration_lifecycle, login_migration
    from .python_source_updater import _job_report
    from .python_platform import desktop_argv
    from .update_process import background_flags, permanent_environment, python_launch
    from .update_progress import Progress
    old, new = args.old.resolve(), args.new.resolve()
    if (not desktop_layout.portable(new) or note.get('new_root') != str(new)
            or new.is_relative_to(desktop_layout.home().parent/'.praxis-desktop')
            or new.is_relative_to(desktop_layout.home())):
        raise ValueError(MANUAL)
    receipt = program_state.operation_root(new)/'python-migration.json'
    if receipt.exists():raise ValueError('This desktop handoff already started; open the selected extraction directly')
    progress = Progress(program_state.progress(new,note['id']),note['id'],new)
    _job_report(args, 'handed_off', progress=str(progress.path))
    try:
        if stopped():raise InterruptedError('Owner stopped desktop update')
        for tree in note['data_paths']:
            for name in ('.desktop-owner.lock', 'memory/.control/desktop-session.lock'):
                if not migration_lifecycle.owner_lease_available(Path(tree)/name):
                    raise RuntimeError('Another session still owns the desktop profile')
        if stopped():raise InterruptedError('Owner stopped before new desktop startup')
        if previous is not None:note['windows_update_job'] = args.job_id
        login_migration.capture(new, [old])
        progress.phase('starting')
        app_migration.write_note(new, note)
        argv = desktop_argv(new, ['--root', str(new), '--migration', note['id'], *(['--browser'] if args.browser else [])])
        argv, cwd = python_launch(argv, new)
        process = subprocess.Popen(argv, executable=argv[0], cwd=cwd, env=permanent_environment(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=background_flags(), start_new_session=os.name!='nt')
        deadline = time.monotonic()+120
        while True:
            current = read(receipt)
            if current.get('id') != note['id']:raise ValueError('Desktop startup operation changed')
            if current.get('state') == 'completed' and current.get('startup_proof'):break
            if stopped():raise InterruptedError('Owner stopped desktop update')
            if process.poll() not in (None,0):raise RuntimeError('New application failed to start: '+str(new))
            if time.monotonic() > deadline:raise TimeoutError('New application startup not confirmed: '+str(new))
            time.sleep(.2)
    except BaseException as exc:
        progress.phase('failed', error=str(exc), previous_program_retained=not note.get('legacy_desktop_retired'))
        raise
    if previous is not None:
        _finish_windows(args,old,new,previous,current,stopped,progress)
    retirement = current.get('retirement', {'old_folder_removed':bool(note.get('legacy_desktop_retired'))})
    result = {'installed_root':str(new), 'effect':'committed', 'old_folder_removed':retirement['old_folder_removed'],
              'retirement':retirement, 'shortcuts_updated':len(current.get('shortcuts_updated',[])),
              'startup_receipt':note['id'], 'cleanup_errors':current.get('cleanup_errors',[])}
    progress.phase('completed', **result)
    _job_report(args, 'completed', result=result)
    return 0
