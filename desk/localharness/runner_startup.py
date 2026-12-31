"""Startup evidence is separate from the inbox reader's readiness heartbeat."""
from pathlib import Path
import os
import logging
import subprocess
import time

from .package_notice import read, write


def _receipt(path):
    # Missing is normal; package_notice.read alone also returns {} on errors.
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return read(path)


def take_memory_upgrade():
    """Consume desktop launch intent before importing the core or starting helpers."""
    enabled = os.environ.pop('HELENE_MEMORY_UPGRADE', None)
    root = os.getenv('HELENE_WINDOW_ROOT')
    tree = os.getenv('HELENE_TREE')
    if (enabled != '1' or not root or not tree or os.getenv('HELENE_SUPERVISOR') != 'python-owner'
            or os.getenv('PRAXIS_TEST') or os.getenv('HELENE_TEST_SOURCE_ROOT')):
        return False
    # A deferred profile move must finish before first enrollment.
    try:
        program = Path(root).resolve(strict=True)
        if Path(tree).resolve(strict=True).is_relative_to(program):
            return False
        return committed_program(program)
    except (OSError, RuntimeError):
        return False


def committed_program(program):
    """Neither a data move nor first enrollment may invalidate rollback."""
    # new_app_started is a window acknowledgement, still subject to rollback.
    from .program_state import operation_root, operation_private
    note = _receipt(operation_root(program)/'python-migration.json')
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
