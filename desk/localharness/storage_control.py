"""One explicit, local Life cutover. No persistent request to replay at boot.

The session keeps the window alive and the other profiles running. Retire the
selected supervisor group, require the normal offline locks in a fresh owned
interpreter, then admit the profile again. A receipt is not reader readiness.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import logging
import threading

from . import agents, desktop_layout, owner_stop, runner_startup
from .update_process import interpreter_for, permanent_environment


class StorageControl:
    def __init__(self):
        self.offline = None
        self._results = {}
        self._lock = threading.Lock()
        self.restart_lock = threading.Lock()
        self.worker = None

    @staticmethod
    def profile(agent):
        # A removed agent's slug may be reused, but the new profile gets a
        # fresh data directory. Bind the dialog to the tree it actually saw.
        return hashlib.sha256(str(agent.tree.resolve()).encode('utf-8')).hexdigest()

    @staticmethod
    def _mode(agent):
        from . import life_switch
        try:
            return life_switch.status(agent.tree)
        except (ValueError, RuntimeError, OSError):
            return 'unknown'

    @staticmethod
    def _refusal(owner, agent):
        from . import life_switch, server_transfer
        cfg = agents.read_config(agent.config)
        if (not cfg or cfg.get('mode', 'local') != 'local' or not desktop_layout.portable(owner.root)
                or not life_switch.supported(owner.root / 'tree')):
            return 'unsupported'
        if (not agent.enabled or agent.conflict or cfg.get('return_pending')
                or server_transfer.saved_transfer(agent.config).get('phase') not in (None, 'server-stopped')
                or owner.exiting or owner.stop.is_set() or owner_stop.stopped()
                or getattr(owner, 'bootstrap', False) or getattr(owner, 'runtime_program', None)
                or not runner_startup.committed_program(owner.root)):
            return 'unavailable'
        return ''

    def _status(self, owner, agent):
        key = (agent.id, agent.tree)
        result = self._results.get(key, {'ok': True, 'state': 'idle'})
        if result['state'] == 'running':
            return dict(result)
        mode = self._mode(agent)
        try:
            reason = self._refusal(owner, agent)
            if not reason:
                live = owner.status()['agents'].get(agent.id, {})
                if (not live.get('raised') or live.get('startup', {}).get('state') != 'ready'
                        or mode == 'unknown'):
                    reason = 'unavailable'
        except (OSError, ValueError, RuntimeError):
            reason = 'unavailable'
        if reason == 'unsupported':
            return self._failed(reason)
        if result.get('mode', mode) != mode:
            result = {'ok': True, 'state': 'idle'}
        return dict(result, profile=self.profile(agent), mode=mode, available=not reason,
                    error=result.get('error') or reason)

    @staticmethod
    def _failed(reason, mode='unknown'):
        return dict(ok=False, state='failed', mode=mode, available=False, error=reason)

    @staticmethod
    def _active(child, tree):
        if getattr(child, 'helper_tree', None) != tree or child.handle is None:
            return False
        try:
            # Do not call child.poll(): it consumes the POSIX reply or
            # terminates descendants of an exited Windows leader.
            if hasattr(child, 'job'):
                return bool(child.job.active())
            return child.process.poll() is None
        except OSError:
            return True  # a concurrent close can invalidate the handle

    def invoke(self, owner, command, args):
        agent = owner.current()
        if args.get('agent_id') != agent.id:
            return self._failed('unavailable')
        with self._lock:
            status = self._status(owner, agent)
            if command == 'memory_storage_status':
                return status
            mode, target = status['mode'], args.get('target')
            if status['state'] == 'running':
                return status
            # A rejected new attempt must not resurrect the previous success
            # when the window refreshes. The backup file itself stays put.
            self._results.pop((agent.id, agent.tree), None)
            if args.get('profile') != self.profile(agent):
                return self._failed('profile')
            if (command != 'memory_storage_switch' or not status['available']
                    or args.get('confirmed') is not True or args.get('from') != mode
                    or (mode, target) not in (('files', 'sqlite'), ('sqlite', 'files'))):
                return self._failed('unavailable', mode)
            with ExitStack() as locks:
                for lock in (self.restart_lock, owner.transfer_lock, owner.update_watch_lock):
                    if not lock.acquire(blocking=False):
                        return self._failed('busy', mode)
                    locks.callback(lock.release)
                from . import desktop_update_request as jobs
                # This is a last observation, not a reservation against new
                # arrivals. Refuse an observed live turn before retirement.
                from .package_notice import read
                reader = read(agent.tree / 'memory/.control/desk_inbox/.reader.json')
                if (reader.get('busy') or owner.resume_lock.locked() or getattr(owner, 'update_job', None)
                        or any(jobs.status(a.tree).get('state') in jobs.ACTIVE | {'admitting'}
                               for a in agents.roster(owner.root))):
                    return self._failed('busy', mode)
                key = (agent.id, agent.tree)
                admitted = dict(ok=True, available=False, state='running', stage='stopping', mode=mode,
                                profile=status['profile'])
                # POSIX download guardians keep the profile flock even after
                # its runner exits. Don't consume their protocol reply here.
                with owner.lock:
                    if any(self._active(c, agent.tree) for c in tuple(owner.helpers)):
                        return self._failed('busy', mode)
                    self._results[key] = admitted
                    held = locks.pop_all()
                    owner.maintenance_tree = agent.tree
                    try:
                        self.worker = threading.Thread(target=self._run,
                            args=(owner, agent, mode, target, owner.stop, held),
                            name='helene-life-switch', daemon=True)
                        self.worker.start()
                    except RuntimeError:
                        owner.maintenance_tree = self.worker = None
                        held.close()
                        self._results[key] = self._failed('busy', mode)
                        raise
                return dict(admitted)

    def _run(self, owner, agent, mode, target, stop, locks):
        key = (agent.id, agent.tree)
        def cancelled():
            return stop.is_set() or owner.stop is not stop or owner.exiting or owner_stop.stopped()

        def stage(name):
            with self._lock:
                self._results[key] = dict(self._results[key], stage=name)

        error, backup = 'interrupted', ''
        with locks, owner.selection(agent.id):
            locks.callback(self._release, owner)
            try:
                self.offline = agent.id
                owner.refresh()
                if (cancelled() or agent.id in owner.status()['agents'] or agent != owner.current()
                        or self._refusal(owner, agent) or self._mode(agent) != mode):
                    return
                stage('switching')
                env = permanent_environment()
                for name in ('PRAXIS_BASE', 'HELENE_TREE', 'PRAXIS_DESK_TREE', 'HELENE_MEMORY_UPGRADE'):
                    env.pop(name, None)
                script = owner.root / 'app/localharness/life_switch.py'
                result = owner.helper([str(interpreter_for(owner.root)), '-I', '-B', '-X', 'utf8',
                                       str(script), '--config', str(agent.config), '--expect-tree', str(agent.tree),
                                       '--target', target, '--backup-dir', str(desktop_layout.state(owner.root) / 'life-backups')],
                                      env=env, timeout=7200, helper_tree=agent.tree)
                backup = result.get('backup', '')
                if result.get('ok') is True and result.get('mode') == target and backup:
                    error = ''
                else:
                    error = result.get('error') or 'switch'
            except Exception as exc:
                logging.getLogger(__name__).warning('Life maintenance interrupted: %s', type(exc).__name__)
            finally:
                self.offline = None
                stage('restarting')
                try:
                    if cancelled():
                        error = 'interrupted'
                    else:
                        owner.refresh()
                        proof = owner.readiness(timeout=600, require_runner=True, agent=agent, cancelled=cancelled)
                        if not proof.get('runner_pid') or agent != owner.current():
                            error = 'restart'
                except Exception as exc:
                    logging.getLogger(__name__).warning('Life restart unconfirmed: %s', type(exc).__name__)
                    error = error or 'restart'
                current = self._mode(agent)
                if not error and current != target:
                    error = 'verify'
                with self._lock:
                    self._results[key] = dict(ok=not error, state='failed' if error else 'done',
                                              mode=current, backup=backup, error=error)

    def _release(self, owner):
        with owner.lock:
            owner.maintenance_tree = self.worker = None
