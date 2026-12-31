"""Startup evidence is separate from the inbox reader's readiness heartbeat."""
from pathlib import Path
import os
import logging
import subprocess
import time

from .package_notice import read, write

# Only this runner leaves; its channel and every other agent stay live.
UPDATE_RESTART = 43


def _receipt(path):
    # Missing is normal; package_notice.read alone also returns {} on errors.
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return read(path)


def take_memory_launch():
    """Consume first-enrollment intent: run now, defer to update commit, or neither."""
    enabled = os.environ.pop('HELENE_MEMORY_UPGRADE', None)
    root = os.getenv('HELENE_WINDOW_ROOT')
    tree = os.getenv('HELENE_TREE')
    if (enabled != '1' or not root or not tree or os.getenv('HELENE_SUPERVISOR') != 'python-owner'
            or os.getenv('PRAXIS_TEST') or os.getenv('HELENE_TEST_SOURCE_ROOT')):
        return False, None
    # A deferred profile move must finish before first enrollment.
    try:
        program = Path(root).resolve(strict=True)
        profile = Path(tree).resolve(strict=True)
        if profile.is_relative_to(program):
            return False, None
        from .program_state import operation_root
        path = operation_root(program)/'python-migration.json'
        note = _receipt(path)
        if _committed(program, note):
            return True, None
        # A visible desktop update commits on the real reader's startup proof.
        # This is not a legacy relocation or a five-minute archive trial.
        from . import desktop_layout, life_storage, portable_update
        if (note and note.get('installation_flow') == portable_update.FORMAT and note.get('id')
                and note.get('state') == 'prepared' and note.get('new_root') == str(program)
                and isinstance(note.get('data_paths'), list) and str(profile) in note['data_paths']
                and desktop_layout.portable(program) and not life_storage.enrolled(profile)):
            return False, (path, note['id'])
    except (OSError, RuntimeError):
        pass
    return False, None


def finish_memory_launch(pending, owner_stop):
    """After reader proof, before intake: yield once for ordinary storage startup.

    The supervisor owns the respawn and checks Stop. The new runner must still
    pass committed_program and the ordinary storage gates, including retry.
    An unconfirmed update leaves the live file reader in place.
    """
    path, identity = pending
    deadline = time.monotonic() + 120  # portable_update.start's confirmation window
    while True:
        if owner_stop.stopped():
            raise SystemExit(owner_stop.OWNER_STOP_EXIT)
        note = read(path)
        if note and note.get('id') != identity:
            break
        if note.get('state') == 'completed' and note.get('startup_proof'):
            raise SystemExit(UPDATE_RESTART)
        # An empty read can be a transient Windows sharing denial.
        if (note and note.get('state') != 'prepared') or time.monotonic() >= deadline:
            break
        time.sleep(.2)
    logging.getLogger(__name__).warning('Desktop update unconfirmed; Life upgrade deferred')


def committed_program(program):
    """Neither a data move nor first enrollment may invalidate rollback."""
    from .program_state import operation_root
    return _committed(program, _receipt(operation_root(program)/'python-migration.json'))


def _committed(program, note):
    # new_app_started is a window acknowledgement, still subject to rollback.
    from .program_state import operation_private
    if note is not None and (not note.get('startup_proof') or
                             note.get('state') not in ('completed', 'retirement_incomplete')):
        return False
    # A Windows archive can have a five-minute trial *without* a migration note.
    trial = _receipt(operation_private(program)/'retirement.json')
    if trial is None:
        return True
    if trial.get('state') != 'completed':
        return False
    return trial.get('mode') == 'archive' or (trial.get('mode') == 'update' and bool(trial.get('finalized_at')))


def phase(tree, name, *, selected_code=None):
    write(Path(tree) / 'memory/.state/runner-startup.json',
          {'pid': os.getpid(), 'phase': name, 'at': time.time()})
    if name in ('code', 'ready') and os.environ.get('HELENE_CONFIG'):
        from . import proposal_recovery
        try:
            proposal_recovery.observe_code(tree, name, os.environ['HELENE_CONFIG'], selected_code=selected_code)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            logging.getLogger(__name__).warning('proposal recovery unavailable: %s', exc)


def observe(tree, pid):
    if not pid:
        return {'state': 'stopped', 'phase': '', 'elapsed': 0}
    reader = read(Path(tree) / 'memory/.control/desk_inbox/.reader.json')
    stamp = reader.get('at')
    if (reader.get('pid') == pid and type(stamp) in (int, float)
            and 0 <= time.time() - stamp < 15):
        return {'state': 'ready', 'phase': 'ready', 'elapsed': 0}
    startup = read(Path(tree) / 'memory/.state/runner-startup.json')
    name = startup.get('phase') if startup.get('pid') == pid else 'launch'
    if name not in ('launch', 'layout', 'code', 'sandbox', 'services', 'recovery', 'ready'):
        name = 'launch'
    stamp = startup.get('at') if startup.get('pid') == pid else None
    elapsed = max(0, int(time.time() - stamp)) if type(stamp) in (int, float) else 0
    # A stale ready reader is a loss of contact, never a fresh startup proof.
    return {'state': 'unconfirmed' if name == 'ready' else 'starting',
            'phase': name, 'elapsed': elapsed}
