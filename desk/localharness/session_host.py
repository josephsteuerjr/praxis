"""Attachable installation/session owner; windows are disposable observers.

The existing Controller/supervisor owns Jobs, the update watcher and cancellation.
This module adds only local authenticated transport and a singleton process lease.
Its descriptor and update work live in the selected persistent agent data, not UI
memory. A lost RPC reply is uncertainty: clients never replay mutating commands.
"""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = 'localharness'

from . import agents, desktop_layout, owner_stop
from .package_notice import read, write
from .python_controller import Controller

FORMAT = 'helene-session-host.v1'


def control_path(root):
    primary = agents.find(Path(root), agents.BASE_ID)
    if primary is None:
        raise ValueError('Select an existing installation/profile before starting its host')
    portable = desktop_layout.portable(root)
    if portable:
        from .portable_profile import desktop_tree
        desktop_tree(primary.config.parent, primary.tree)
    current = primary.tree.resolve() / 'memory/.control/desktop-session.json'
    from .program_state import directory
    hint = read(directory(root, 'desktop-supervisor', create=False) / 'session-location.json')
    if hint.get('tree') and hint['tree'] != str(primary.tree.resolve()):
        # A server return may rebind main.tree while this installation still
        # owns other runners. Rejoin only the exact observed host generation.
        tree = Path(hint['tree'])
        if portable:
            tree = desktop_tree(primary.config.parent, tree)
        previous = tree / 'memory/.control/desktop-session.json'
        descriptor = read(previous)
        if (tree.is_absolute() and descriptor.get('format') == FORMAT
                # Another extraction shares this profile: surface its live
                # owner to admission even after a return moved the main tree.
                and (descriptor.get('program') == str(Path(root).resolve()) or portable)
                and descriptor.get('tree') == str(tree)
                and all(descriptor.get(key) == hint.get(key) for key in ('pid', 'birth', 'generation'))
                and descriptor.get('state') in ('starting', 'running', 'owner-stopped')
                and process_state(descriptor) in ('alive', 'unknown')):
            return previous
    return current


def _extraction(program):
    """The same path may now hold a freshly extracted, different release."""
    import hashlib
    folder = program.stat()
    metadata = program / 'python-app.json'
    return [folder.st_dev, folder.st_ino, metadata.stat().st_ino,
            hashlib.sha256(metadata.read_bytes()).hexdigest()]


def _same_program(program, descriptor):
    return (descriptor.get('program') == str(program)
            and (not desktop_layout.portable(program) or descriptor.get('extraction') == _extraction(program)))


def ensure_available(program):
    """Check before changing a shared roster. True means rejoin, do not rebind."""
    program = Path(program).resolve()
    target = control_path(program)
    try:
        value = json.loads(target.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return False
    if not isinstance(value, dict):
        raise ValueError('Unreadable desktop session descriptor')
    observed = process_state(value)
    if observed in ('absent', 'changed'):
        return False
    if (observed != 'alive' or value.get('format') != FORMAT
            or value.get('tree') != str(target.parents[2]) or not _same_program(program, value)):
        raise RuntimeError('This profile may still be open in another copy of Hélène. Exit it before switching versions.')
    return True


def process_state(value):
    """PID alone is never authority to reuse, replace or stop an owner."""
    import psutil
    try:
        process = psutil.Process(int(value['pid']))
        if process.create_time() != value['birth']:
            return 'changed'
        return 'absent' if process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD) else 'alive'
    except psutil.NoSuchProcess:
        return 'absent'
    except (psutil.Error, KeyError, TypeError, ValueError):
        return 'unknown'


def _origin(value):
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise ValueError('Observer must use an exact local window origin')
    return value


def allowed_origin(tree, origin):
    """Dynamic exact CORS admission, without restarting a channel on UI reopen."""
    value = read(Path(tree) / 'memory/.control/desktop-session.json')
    return _registered_origin(value,tree,origin)


def _registered_origin(value,tree,origin):
    return (value.get('format') == FORMAT and value.get('tree') == str(Path(tree).resolve())
            and value.get('state') in ('starting', 'running') and process_state(value) == 'alive'
            and origin in value.get('observer_origins', []))


def configured_origin(config, origin):
    """Only this configured installation's authenticated observer registrations."""
    if not config:
        return False
    config = Path(config).resolve()
    root = config.parent.parent.parent if config.parent.parent.name == 'agents' else config.parent
    root = desktop_layout.program_for(root)
    primary = agents.find(root, agents.BASE_ID)
    if primary is None or config not in {row.config.resolve() for row in agents.roster(root)}:
        return False
    selected=os.environ.get('HELENE_MIGRATION_SESSION_TREE')
    identity=os.environ.get('HELENE_MIGRATION_SESSION_JOB')
    if selected or identity:
        if not selected or not identity:return False
        from . import desktop_update_request as jobs
        from .migration_job import observer_descriptor
        try:
            job=jobs.status(Path(selected));package=job.get('migration',{}).get('package')
            descriptor=observer_descriptor(root,package,identity,tree=selected)
        except (OSError,ValueError,TypeError):return False
        return _registered_origin(descriptor,selected,origin)
    path = control_path(root)
    value = read(path)
    return _same_program(root, value) and _registered_origin(value, path.parents[2], origin)


def _rpc(descriptor, action, args=None, *, timeout=30):
    parsed = urllib.parse.urlsplit(descriptor.get('origin', ''))
    _origin(descriptor.get('origin', ''))
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *unused, **kwargs):
            return None
    body = json.dumps({'generation': descriptor['generation'], 'action': action,
                       'args': args or {}}, ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(descriptor['origin'] + '/session', data=body,
        headers={'Content-Type': 'application/json', 'X-Helene-Session': descriptor['token']})
    # This endpoint is strictly loopback HTTP (validated above). build_opener
    # also constructs HTTPSHandler, loading Windows' certificate store on every
    # observer poll even though no TLS connection can ever be made here.
    http = urllib.request.OpenerDirector()
    for handler in (urllib.request.HTTPHandler(), urllib.request.HTTPDefaultErrorHandler(),
                    NoRedirect(), urllib.request.HTTPErrorProcessor()):
        http.add_handler(handler)
    try:
        with http.open(request, timeout=timeout) as response:
            value = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            value = json.load(exc)
        except (ValueError, OSError):
            raise RuntimeError('Session host refused the request') from exc
        finally:
            exc.close()
        raise RuntimeError(value.get('error') or 'Session host refused the request') from exc
    if value.get('generation') != descriptor['generation']:
        raise RuntimeError('Session host generation changed; reattach, do not replay effects')
    return value['result']


def invoke_timeout(command, args):
    """Observer RPC only. The owner enforces individual VPS command timeouts.

    Full transfers include unbounded archive I/O. A short observer timeout
    falsely invites a second click while the first command is still running.
    """
    action = args.get('action')
    if command == 'owner_control' and action == 'resume':
        return 610
    if (command == 'server_transfer' and action in ('run', 'recover-local', 'return', 'return-scope', 'transfer-scope')
            or command == 'server_install' and action in ('install', 'connect', 'update')):
        return None
    return 180


class SessionClient(Controller):
    """Compatibility-shaped client, never a second supervisor in the window."""
    def __init__(self, root, descriptor, event, origin='', agent='', browser_mode=False, *, session_job=''):
        super().__init__(Path(root), event, origin, agent)
        self.descriptor = descriptor
        self.session_job = session_job
        self.browser_mode = browser_mode
        self.observer = secrets.token_hex(16)
        self._detached = threading.Event()
        self._selection_lock = threading.Lock()
        attached = self._request('attach', {
            'observer': self.observer, 'origin': origin,
            'agent': self.selected, 'browser_mode': bool(browser_mode),
            'pid': os.getpid(), 'birth': __import__('psutil').Process().create_time()})
        # This window reads a fresh channel. Never replay a previous window's
        # replace-window (e.g. the local channel from before a server move).
        self._cursor = attached['cursor']
        self.pending_window = attached.get('pending_window', False)
        self._events = threading.Thread(target=self._observe, name='helene-session-observer', daemon=True)
        self._events.start()

    def _request(self, action, args=None, timeout=30):
        arguments={'agent':self.selected,**(args or {})}
        if self.session_job:arguments['session_job']=self.session_job
        return _rpc(self.descriptor, action, arguments, timeout=timeout)

    def _observe(self):
        while not self._detached.wait(.35):
            try:
                result = self._request('events', {'after': self._cursor, 'observer': self.observer})
                for row in result['events']:
                    # The host publishes replace-window before replying to
                    # switch_agent. Don't discard it under the old selection.
                    with self._selection_lock:
                        deliver = not row.get('agent') or row['agent'] == self.selected
                        self._cursor = row['seq']
                    if deliver:
                        self.event(row['name'], row['data'])
            except (OSError, ValueError, RuntimeError) as exc:
                if not self._detached.is_set():
                    from . import session_exit
                    if session_exit.matches(self.root,self.descriptor):
                        self.event('session-exited',{'generation':self.descriptor['generation']})
                    else:
                        self.event('session-unavailable', {'error': str(exc), 'generation': self.descriptor['generation']})
                return  # retain last UI state; no replacement host or replay here

    def start(self):
        return self._request('start')

    def window_ready(self):
        if self.pending_window:
            self._request('window_ready', {'observer': self.observer})
            self.pending_window = False

    def status(self):
        return self._request('status')

    def channel(self, *, program=False, bootstrap=False):
        if program:
            return self._request('program_channel', {'ready': bootstrap}, timeout=45)
        return self._request('channel')

    def readiness(self, timeout=30, require_runner=False, agent=None, *, window=False):
        return self._request('readiness', {'agent': agent.id if agent is not None else self.selected,
            'timeout': timeout, 'require_runner': require_runner, 'window': window}, timeout=max(5, timeout + 5))

    def refresh(self):
        return self._request('refresh')

    def invoke(self, command, args):
        params = {'command': command, 'arguments': args, 'observer': self.observer}
        if command != 'switch_agent':
            return self._request('invoke', params, timeout=invoke_timeout(command, args))
        with self._selection_lock:
            result = self._request('invoke', params, timeout=invoke_timeout(command, args))
            self.selected = result['id']
            return result

    def close(self):
        """Detach only. UI close is not job cancellation or process-owner Exit."""
        if self._detached.is_set():
            return
        self._detached.set()
        result = None
        try:
            result = self._request('detach', {'observer': self.observer}, timeout=3)
        except (OSError, ValueError, RuntimeError):
            pass  # disposal made no claim about process exit
        if threading.current_thread() is not self._events:
            self._events.join(4)
        if result and result.get('startup_rollback') is True:
            self._wait_exit()

    def shutdown(self,*,owner_exit=True):
        try:
            result = (self._request('exit',timeout=45) if owner_exit else
                      self._request('exit',{'owner_exit':False},timeout=45))
        except OSError:
            # Another observer may already have completed Exit. Resolve only
            # this exact PID birth; never replay Exit against a replacement or
            # turn a lost reply into an unsupported cleanup-success claim.
            deadline=time.monotonic()+5
            while process_state(self.descriptor) not in ('absent','changed'):
                if process_state(self.descriptor)=='unknown' or time.monotonic()>=deadline:raise
                time.sleep(.05)
            result={'session_exited':True,'already_exited':True}
        self._wait_exit()
        self.close()
        result['session_exited']=True
        return result

    def _wait_exit(self):
        deadline=time.monotonic()+15
        while True:
            state=process_state(self.descriptor)
            if state in ('absent','changed'):break
            if state=='unknown' or time.monotonic()>=deadline:
                raise RuntimeError('Session shutdown is not confirmed; the exact owner is still live or unknown')
            time.sleep(.05)

    def retirement(self):return self._request('retirement_start')


def attach_migration(root, package, identity, event, origin='', agent='', browser_mode=False, *, tree=None):
    """Rejoin only the exact bootstrap. Never create a replacement owner."""
    from .migration_job import observer_descriptor
    descriptor=observer_descriptor(root,package,identity,tree=tree)
    return SessionClient(root,descriptor,event,origin,agent,browser_mode,session_job=identity)


def attach(root, event, origin='', agent='', browser_mode=False, *, timeout=30, _launch_locked=False,
           window_start=False):
    """Rejoin exact owner or start once after proving the former birth absent."""
    from .config_transaction import transaction
    from .desktop_supervisor import JobChild
    from .update_process import interpreter_for, python_launch
    from . import session_exit
    root = Path(root).resolve()
    if os.environ.get('HELENE_RECOVERY_AUTOMATIC')=='1' and session_exit.requested(root):
        raise InterruptedError('Owner exited the programme; automatic recovery cancelled')
    target = control_path(root)
    # A prepared clean startup keeps this exact fence from old-owner exit
    # through profile binding and admission. Kernel file locks are not recursive.
    with (nullcontext() if _launch_locked else transaction(target.with_name('desktop-session-launch'))):
        if desktop_layout.portable(root):
            # Two launchers can both finish setup before either one starts
            # the owner. Bind the winner again under the actual launch lock.
            from .portable_profile import bind_program
            if target != control_path(root):
                raise RuntimeError('Session location changed; reopen Hélène')
            bind_program(root, launch_locked=True)
            if target != control_path(root):
                raise RuntimeError('Profile moved during session launch; reopen Hélène')
        descriptor = read(target)
        state = process_state(descriptor) if descriptor else 'absent'
        if state == 'unknown':
            raise RuntimeError('Earlier session owner identity is unknown; inspect it before starting another')
        if state == 'alive':
            if not _same_program(root, descriptor):
                raise RuntimeError('This data is still owned from another program folder; stop that owner before moving it')
            _rpc(descriptor, 'status', timeout=5)
        else:
            # Keep the former descriptor as evidence, not an authorization token.
            if descriptor:
                write(target.with_name('desktop-session-previous.json'), descriptor)
            command = [str(interpreter_for(root)), '-B', '-s',
                       str(root / 'app/localharness/session_host.py'), '--root', str(root)]
            if window_start and desktop_layout.portable(root):
                command.append('--window-start')
            command, cwd = python_launch(command, root)
            child = JobChild.spawn(command,
                cwd=cwd, env=dict(os.environ), log=target.with_name('desktop-session.log'),
                stopped=lambda:False)  # control endpoint may open under Stop; Controller cannot admit workers
            try:
                deadline = time.monotonic() + timeout
                while True:
                    descriptor = read(target)
                    if (descriptor.get('pid') == child.pid and process_state(descriptor) == 'alive'
                            and _same_program(root, descriptor)):
                        _rpc(descriptor, 'status', timeout=3)
                        if '--window-start' not in command:
                            child.release()  # independent CLI or legacy host
                            break
                        # Keep the crash fuse through registration. A failed
                        # first attach cannot leave an unattached new owner.
                        client = SessionClient(root, descriptor, event, origin, agent, browser_mode)
                        child.release()
                        return client
                    if child.poll() is not None:
                        raise RuntimeError('Session host did not admit ownership; inspect desktop-session.log')
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Session host admission unconfirmed; no replacement owner started')
                    time.sleep(.05)
            except BaseException:
                if child.handle is not None:
                    child.stop()
                raise
    return SessionClient(root, descriptor, event, origin, agent, browser_mode)


class Host:
    def __init__(self, root, *, controller_factory=Controller, control_tree=None, migration_request=None,
                 window_start=False):
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
        from socketserver import TCPServer
        import psutil
        self.root = Path(root).resolve()
        extraction = _extraction(self.root) if desktop_layout.portable(self.root) else None
        self.path = (Path(control_tree).resolve()/'memory/.control/desktop-session.json'
                     if control_tree is not None else control_path(self.root))
        self.control_tree = Path(control_tree).resolve() if control_tree is not None else agents.find(self.root,agents.BASE_ID).tree.resolve()
        self.migration_request = Path(migration_request) if migration_request else None
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.exit_lock = threading.Lock()
        self.exit_result = None
        self.exit_owner = False
        self.observers = {}
        self.events = deque(maxlen=512)
        self.sequence = 0
        self.owner = controller_factory(self.root, self.event)
        self.window_gate = None
        if window_start and extraction is not None and self.migration_request is None:
            self.window_gate = self.owner.window_ready = threading.Event()
            self.window_attached = False
            self.startup_calls = 0
        self.owner.session_host = True
        self.owner.shutdown_session = self.request_exit
        self.owner.session_resuming = self._resuming
        class Server(ThreadingHTTPServer):
            daemon_threads = True
            def server_bind(server):
                TCPServer.server_bind(server)
                server.server_name = 'localhost'
                server.server_port = server.server_address[1]
        self.server = Server(('127.0.0.1', 0), self._handler(BaseHTTPRequestHandler))
        self.descriptor = {'format': FORMAT, 'program': str(self.root), 'tree': str(self.control_tree),
            'pid': os.getpid(), 'birth': psutil.Process().create_time(),
            'generation': secrets.token_hex(24), 'token': secrets.token_urlsafe(32),
            'origin': f'http://127.0.0.1:{self.server.server_port}', 'observer_origins': [],
            'state': 'starting', 'started': time.time()}
        if extraction is not None:
            self.descriptor['extraction'] = extraction

    def publish(self, state=None):
        with self.lock:
            if state:
                self.descriptor['state'] = state
            self.descriptor['observer_origins'] = sorted({r['origin'] for r in self.observers.values() if r['origin']})
            self.descriptor['observers'] = list(self.observers.values())
            write(self.path, self.descriptor)
            if os.name != 'nt':
                self.path.chmod(0o600)

    def _resuming(self):
        # The new channel can answer the attached window before the runner
        # reports readiness. Do not leave its exact origin fenced by stale Stop.
        with self.lock:
            if (self.descriptor['state'] == 'owner-stopped' and not self.stop.is_set()
                    and not owner_stop.stopped()):
                self.publish('starting')

    def event(self, name, data):
        with self.lock:
            self.sequence += 1
            self.events.append({'seq': self.sequence, 'name': name, 'data': data,
                                'agent': self.owner.selected if hasattr(self, 'owner') else ''})

    def _program_restart(self, arguments):
        """MiniApp asks the computer's programme window to restart the whole programme.

        A window-only reconnect is the phone's own reload and never reaches here.
        Exactly one attached window performs it; with none open nobody can.
        """
        if arguments.get('full') is not True:
            return {'ok': True, 'restarting': False}
        from .program_presentation import restart_target
        with self.lock:
            target = restart_target(self.observers)
            if target is None:
                raise ValueError('Окно программы на компьютере закрыто: перезапусти программу там, '
                                 'с телефона её некому перезапустить.')
            self.sequence += 1
            # Every agent's observer reads it; only the addressed window acts.
            self.events.append({'seq': self.sequence, 'name': 'program-restart',
                                'data': {'observer': target}, 'agent': ''})
        return {'ok': True, 'restarting': True}

    def _latch_exit(self):
        self.stop.set()
        # start() replaces its stop Event under this lock. Latch the current
        # event atomically with the terminal flag, before cancellation/join.
        with self.owner.lock:
            self.owner.exiting=True
            self.owner.stop.set()

    def request_exit(self):
        self._latch_exit()
        from . import session_exit
        session_exit.record(self.root,self.descriptor)

    def exit(self, *, owner_exit=True):
        # Never hold the event/publication lock while joining its producer.
        with self.exit_lock:
            self._latch_exit()
            if self.exit_result is not None and (not owner_exit or self.exit_owner):return self.exit_result
            failures=[]
            if owner_exit:
                from . import session_exit
                try:session_exit.record(self.root,self.descriptor)
                except Exception as exc:failures.append(str(exc))
            pending=False;observations={}
            if owner_exit:
                pending=True
                try:pending,observations=self.cancel_owned_jobs('Owner explicitly exited the application')
                except Exception as exc:failures.append(str(exc))
                self.exit_owner=not failures
            # Durable cancellation is bookkeeping, never a prerequisite for stop.
            if self.exit_result is None:
                self.owner.close()
                self.publish('stopped')
            self.exit_result={'stop_requested':True,'stopped':not pending and not failures,
                              'producers':observations}
            if failures:self.exit_result['errors']=failures
            return self.exit_result

    def cancel_owned_jobs(self,reason):
        """Exit/Stop intent survives process death; observer detach never calls this."""
        from . import desktop_update_request as jobs
        roots={self.root.resolve(),self.owner.root.resolve()}
        trees=({self.control_tree} if self.migration_request is not None else
               {self.control_tree,*(row.tree.resolve() for row in agents.roster(self.owner.root))})
        observations={}
        pending=False
        for tree in trees:
            value=jobs.status(tree)
            if value.get('state') not in jobs.ACTIVE or Path(value.get('program','')).resolve() not in roots:continue
            jobs.request(tree,'cancel',root=Path(value['program']),identity=value['id'],reason=reason,by='window')
            active,facts=jobs.producers_pending(value)
            pending=pending or active;observations[value['id']]=facts
        return pending,observations

    def _rollback_window(self):
        """Only a new, unconfirmed, unobserved, idle desktop can retire itself.

        Called under the observer lock; latch admissions only. Host.run owns
        actual teardown outside this lock. No Exit marker, no job cancellation.
        """
        gate = getattr(self, 'window_gate', None)
        if (gate is None or gate.is_set() or not self.window_attached or self.startup_calls
                or self.stop.is_set() or self.owner.transfer_lock.locked() or self.owner.resume_lock.locked()
                or getattr(self.owner, 'update_job', None)
                or (owner_stop.stopped() and self.descriptor['state'] != 'owner-stopped')
                or any(process_state(row) not in ('absent', 'changed') for row in self.observers.values())):
            return False
        if not self.owner.update_watch_lock.acquire(blocking=False):
            return False
        try:
            from . import desktop_update_request as jobs
            for tree in {self.control_tree, *(row.tree for row in agents.roster(self.root))}:
                job = jobs.status(tree)
                if job.get('program') == str(self.root) and job.get('state') in jobs.ACTIVE | {'admitting'}:
                    # A suspended download with no writer cannot resume on this
                    # watcher by itself. Leave its receipt for the next window.
                    if (job['state'] in ('attention', 'paused') and jobs.download_only(job)
                            and not jobs.producers_pending(job)[0]):
                        continue
                    return False
            self.stop.set()
            self.owner.stop.set()  # the watcher cannot pick up work after this decision
            return True
        finally:
            self.owner.update_watch_lock.release()

    def dispatch(self, action, args):
        gate = getattr(self, 'window_gate', None)
        if gate is not None and not gate.is_set() and action in (
                'start', 'refresh', 'invoke', 'program_channel', 'resume_job', 'retirement_start'):
            with self.lock:
                self.startup_calls += 1
            try:
                return self._dispatch(action, args)
            finally:
                with self.lock:
                    self.startup_calls -= 1
        return self._dispatch(action, args)

    def _dispatch(self, action, args):
        # Authenticated installation Exit must survive a deleted agent/stale job.
        if action=='exit':return self.exit(owner_exit=args.get('owner_exit') is not False)
        if action == 'detach':
            with self.lock:
                self.observers.pop(args.get('observer'), None)
                rollback = self._rollback_window()
                if not rollback:self.publish()
            return {'detached': True, 'owner_continues': not rollback, 'startup_rollback': rollback}
        if action == 'window_ready':
            with self.lock:
                if self.window_gate is None or self.stop.is_set() or args.get('observer') not in self.observers:
                    raise RuntimeError('Programme Exit is already in progress')
                self.window_gate.set()
            return {'ready': True}
        if self.stop.is_set() and action not in ('status','job_status','events','detach'):
            raise RuntimeError('Programme Exit is already in progress')
        if args.get('session_job'):
            from . import desktop_update_request as jobs
            job=jobs.status(self.control_tree)
            if self.migration_request is None or job.get('kind') not in ('migration','source-update') or job.get('id')!=args['session_job']:
                raise ValueError('Migration observer job identity changed; reattach before any action')
        if action in ('job_status','cancel_job','pause_job','resume_job'):
            from . import desktop_update_request as jobs
            job=jobs.status(self.control_tree)
            if action=='job_status':return job
            if action=='pause_job' or (action=='resume_job' and job.get('state')=='paused'):
                return jobs.session_pause(self.control_tree,self.root,job.get('id'),action=='pause_job')
            if action=='resume_job':
                if self.migration_request and getattr(self,'migration_thread',None) and self.migration_thread.is_alive():
                    raise ValueError('No matching resumable job')
                result=jobs.request(self.control_tree,'resume',root=self.root,identity=job.get('id'))
                owner_stop.change_pause(self.control_tree,False,reason='explicit owner resume',via='session-control')
                if self.migration_request:
                    from . import migration_job
                    self.migration_thread=threading.Thread(target=migration_job.execute,args=(self,self.owner,result),
                        name='helene-migration-work',daemon=True)
                    self.migration_thread.start()
                return result
            return jobs.request(self.control_tree,'cancel',root=self.root,identity=job.get('id'),by='window')
        if action=='retirement_start':
            from .portable_retirement import start
            return start(self.root,owner=self.owner)
        if action=='clean_lease' and os.name!='nt':
            from .migration_posix import clean_lease
            return clean_lease(self, args)
        if action == 'events':
            with self.lock:
                identity = args.get('observer')
                observer = self.observers.get(identity) if isinstance(identity, str) else None
                if observer is not None and args.get('agent') == observer['agent']:
                    # The authenticated attached window only observes this
                    # in-memory queue. It has no need to re-read the roster.
                    return {'events': [row for row in self.events if row['seq'] > int(args.get('after') or 0)]}
        selected = args.get('agent') or self.owner._default()
        if agents.find(self.root, selected) is None:
            raise ValueError('Selected agent is unavailable')
        with self.owner.selection(selected):
            if action == 'program_channel':
                target = self.owner.current()
                if not target.enabled or target.conflict:
                    raise ValueError('Agent unavailable')
                # A phone observer never changes the native window selection.
                bootstrap = args.get('ready') is True
                if bootstrap:
                    self.owner.admit_window(target)
                return self.owner.channel(program=True, bootstrap=bootstrap)
            if action == 'attach':
                origin = _origin(args['origin']) if args.get('origin') else ''
                identity = str(args['observer'])
                if not identity.isalnum() or len(identity) > 64:
                    raise ValueError('Invalid observer identity')
                with self.lock:
                    if self.stop.is_set():
                        raise RuntimeError('Programme Exit is already in progress')
                    if process_state(args) != 'alive':
                        raise ValueError('Observer process birth is not current')
                    self.observers[identity] = {'origin': origin, 'agent': selected,
                        'pid': args['pid'], 'birth': args['birth'],
                        'browser_mode': args.get('browser_mode') is True}
                    self.publish()
                    self.window_attached = True
                    # Registration and subscription share the event producer's lock.
                    return {'generation': self.descriptor['generation'], 'pid': os.getpid(),
                            'cursor': self.sequence,
                            'pending_window': self.window_gate is not None and not self.window_gate.is_set()}
            if action == 'events':
                with self.lock:
                    return {'events': [row for row in self.events if row['seq'] > int(args.get('after') or 0)]}
            if action == 'status':
                try:
                    status = self.owner.status()
                except RuntimeError as exc:
                    status = {'agents': {}, 'engine_error': str(exc)}
                return {**status, 'session': {k: self.descriptor[k] for k in ('pid', 'birth', 'generation', 'state')}}
            if action == 'channel':
                return self.owner.channel()
            if action == 'start':
                self.owner.start()
                self.publish('owner-stopped' if owner_stop.stopped() else 'running')
                return {'started': not owner_stop.stopped(), 'generation': self.descriptor['generation']}
            if action == 'readiness':
                if args.get('window') is True and not args.get('require_runner'):
                    return self.owner.admit_window(self.owner.current(), timeout=float(args.get('timeout', 30)))
                return self.owner.readiness(timeout=float(args.get('timeout', 30)),
                    require_runner=args.get('require_runner') is True, agent=self.owner.current())
            if action == 'refresh':
                self.owner.refresh()
                return {'refreshed': True}
            if action == 'invoke':
                command, arguments = args.get('command'), args.get('arguments')
                if not isinstance(command, str) or not isinstance(arguments, dict):
                    raise ValueError('Expected a desktop command and object arguments')
                browser_program = args.get('presentation') == 'miniapp'
                if command in ('memory_storage_status', 'memory_storage_switch'):
                    observer = self.observers.get(args.get('observer'))
                    if (browser_program or not observer or observer['agent'] != selected
                            or arguments.get('agent_id') != selected or self.migration_request is not None):
                        return {'ok': False, 'available': False, 'state': 'failed',
                                'mode': 'unknown', 'error': 'unsupported'}
                    return self.owner.storage.invoke(self.owner, command, arguments)
                if command == 'memory_upgrade_retry' and (browser_program or args.get('observer') not in self.observers):
                    return {'ok': False}
                if browser_program:
                    from . import program_commands, program_presentation as phone
                    refused = phone.refusal(command, arguments)
                    if refused:
                        raise ValueError(refused)
                    if command == 'restart_self':
                        return self._program_restart(arguments)
                    if command == 'config_save':
                        arguments = {**arguments, 'config': phone.restore(arguments.get('config'), self.owner.current().config)}
                    result = program_commands.invoke(self.root, self.root, command, arguments)
                    if result is not program_commands.UNHANDLED:
                        return result
                    if command == 'switch_agent':
                        raise ValueError('Select the MiniApp channel without replacing native windows')
                    if command == 'component_install' and arguments.get('name') == 'relay':
                        from . import standalone_relay
                        return standalone_relay.install(self.root)
                    if command == 'components_start':
                        self.owner.start()
                        return {'ok': True}
                if command=='update_ready_restart':
                    from .prepared_update import restart_args
                    arguments=restart_args(self.owner,**arguments)
                    command='update_start'
                durable_restore=False
                if command=='restore_upstream':
                    from .upstream_recovery import modern
                    durable_restore=modern(self.root)
                if command in ('update_install','update_start') or durable_restore:
                    from .desktop_update_request import admit_install,admit_download,admit_restore
                    observer = self.observers.get(args.get('observer'))
                    if ((command=='restore_upstream' and not observer and not browser_program)
                            or args.get('observer') and (not observer or observer['agent']!=selected)):
                        raise ValueError('Update observer is no longer registered for this agent')
                    presentation = browser_program or bool(observer and observer.get('browser_mode'))
                    arguments = {**arguments,'browser_mode':presentation}
                    admission = (admit_restore if command=='restore_upstream' else
                                 admit_install if command=='update_install' else admit_download)
                    return admission(self.owner, **arguments)
                try:
                    result = self.owner.invoke(command, arguments)
                    if command == 'switch_agent' and not browser_program:
                        with self.lock:
                            observer = self.observers.get(args.get('observer'))
                            if observer is not None:
                                observer['agent'] = result['id']
                                self.publish()
                    if browser_program and command == 'config_load':
                        from . import program_presentation as phone
                        result = phone.redact(result)
                    return result
                finally:
                    if command=='owner_control' and not self.stop.is_set():
                        self.publish('owner-stopped' if owner_stop.stopped() else 'running')
        raise ValueError('Unknown session operation')

    def _handler(self, base):
        host = self
        class Handler(base):
            def log_message(self, *args):
                pass
            def reply(self, code, value):
                raw = json.dumps(value, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # effect/result remains in its canonical job state
            def do_POST(self):
                origin = host.descriptor['origin']
                if (self.path != '/session' or self.headers.get('Host') != urllib.parse.urlsplit(origin).netloc
                        or self.headers.get('Origin', origin) != origin
                        or not secrets.compare_digest(self.headers.get('X-Helene-Session', ''), host.descriptor['token'])):
                    return self.reply(403, {'error': 'Session owner authentication required'})
                body={}
                try:
                    count = int(self.headers.get('Content-Length') or 0)
                    if not 0 < count <= 90 * 1024 * 1024:
                        raise ValueError('Invalid session request length')
                    body = json.loads(self.rfile.read(count))
                    if body.get('generation') != host.descriptor['generation'] or not isinstance(body.get('args'), dict):
                        raise ValueError('Session generation/arguments differ')
                    result = host.dispatch(body['action'], body['args'])
                    return self.reply(200, {'generation': host.descriptor['generation'], 'result': result})
                except Exception as exc:
                    try:
                        from .operation_diagnostics import record
                        args=body.get('args',{}) if isinstance(body,dict) else {}
                        command=args.get('command') or (body.get('action') if isinstance(body,dict) else None)
                        record(host.root,command,exc,values=args,data=host.control_tree)
                    except Exception:pass
                    code=400 if isinstance(exc,(OSError,ValueError,KeyError,RuntimeError,TimeoutError)) else 500
                    return self.reply(code, {'error': str(exc),'error_type':type(exc).__name__,'generation': host.descriptor['generation']})
        return Handler

    def run(self):
        from .phone_tunnel.platform_support import acquire_file_lock, release_file_lock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lease = acquire_file_lock(self.path.with_name('desktop-session.lock'), timeout_sec=1)
        server=None
        try:
            previous = read(self.path)
            if previous and process_state(previous) not in ('absent', 'changed'):
                raise RuntimeError('Another live or unknown session owner already holds this profile')
            from . import session_exit
            if os.environ.get('HELENE_RECOVERY_AUTOMATIC')=='1':
                if session_exit.requested(self.root):raise InterruptedError('Owner exited the programme')
            else:
                session_exit.clear_for_manual_start(self.root)
            if self.migration_request is None and self.window_gate is None:
                self.owner.start()
            self.publish('running')
            if self.migration_request is None:
                from .program_state import directory
                location = directory(self.root, 'desktop-supervisor') / 'session-location.json'
                write(location, {key: self.descriptor[key] for key in ('tree', 'pid', 'birth', 'generation')})
            server = threading.Thread(target=self.server.serve_forever, name='helene-session-control', daemon=True)
            server.start()
            if self.migration_request is None:
                from .prepared_update import monitor
                threading.Thread(target=monitor,args=(self.owner,self.stop),daemon=True,
                    name='helene-release-monitor').start()
            if self.migration_request is not None:
                from . import migration_job, desktop_update_request as jobs
                value=read(self.migration_request)
                if (self.migration_request.resolve()!=jobs.path(self.control_tree).resolve()
                        or value.get('kind') not in ('migration','source-update') or value.get('state')!='admitting'
                        or value.get('program')!=str(self.root) or value.get('tree')!=str(self.control_tree)):
                    raise ValueError('Migration bootstrap request differs')
                jobs.checkpoint(self.owner,value,state='running',phase='preparing',
                    admission={key:self.descriptor[key] for key in ('pid','birth','generation')})
                self.migration_thread=threading.Thread(target=migration_job.execute,args=(self,self.owner,value),
                    name='helene-migration-work',daemon=True)
                self.migration_thread.start()
            while not self.stop.wait(.2):
                if owner_stop.stopped() and self.descriptor['state'] != 'owner-stopped':
                    self.cancel_owned_jobs('Owner Stop')
                    self.owner.close()
                    self.publish('owner-stopped')
                    # Keep a control endpoint so explicit Resume can still act.
                if self.window_gate is not None and not self.window_gate.is_set():
                    with self.lock:
                        self._rollback_window()  # lost detach or an actual window crash
        finally:
            original=sys.exc_info()[1]
            failures=[]
            self._latch_exit()
            try:
                with self.exit_lock:
                    self.owner.close()
                    self.publish('stopped')
            except Exception as exc:failures.append(exc)
            try:
                if server is not None and server.is_alive():
                    self.server.shutdown()
                    server.join(5)
            except Exception as exc:failures.append(exc)
            try:self.server.server_close()
            except Exception as exc:failures.append(exc)
            try:release_file_lock(lease)
            except Exception as exc:failures.append(exc)
            if failures:
                detail='Session shutdown incomplete: '+'; '.join(str(exc) for exc in failures)
                if original is not None:original.add_note(detail)
                else:raise RuntimeError(detail) from failures[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--control-tree',type=Path)
    parser.add_argument('--migration-request',type=Path)
    parser.add_argument('--window-start', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--runtime-root',type=Path)
    parser.add_argument('--control',choices=('status','stop','pause','resume','exit'))
    args = parser.parse_args(argv)
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ['HELENE_ROOT'] = str(args.root.resolve())
    if desktop_layout.portable(args.root):
        home = desktop_layout.home()
        os.environ['HELENE_USER_DATA'] = str(home / 'data' if os.name == 'nt' else home)
    if args.control:
        descriptor=read(args.control_tree/'memory/.control/desktop-session.json') if args.control_tree else read(control_path(args.root))
        if descriptor.get('program')!=str(args.root.resolve()):raise ValueError('Selected host belongs to another program')
        if process_state(descriptor)!='alive':
            from . import desktop_update_request as jobs
            tree=Path(descriptor['tree']);job=jobs.status(tree)
            if args.control=='status':
                print(json.dumps({'job':job,'host':process_state(descriptor),
                    'helper':process_state(job.get('helper') or {})},ensure_ascii=False));return 0
            if args.control in ('stop','exit'):
                result=jobs.request(tree,'cancel',root=args.root,identity=job.get('id'),by='window')
            else:
                result=jobs.session_pause(tree,args.root,job.get('id'),args.control=='pause',detached=True)
            print(json.dumps(result,ensure_ascii=False));return 0
        action={'status':'job_status','stop':'cancel_job','pause':'pause_job','resume':'resume_job','exit':'exit'}[args.control]
        print(json.dumps(_rpc(descriptor,action),ensure_ascii=False));return 0
    if args.runtime_root:
        from .source_admission import activate
        activate(args.runtime_root)
    Host(args.root,control_tree=args.control_tree,migration_request=args.migration_request,
         window_start=args.window_start).run()
    return 0


def retire_observers(root, timeout=25):
    """Close only authenticated registered readers, not the session owner/job."""
    from .migration_windows import request_python_exit
    root = Path(root).resolve()
    descriptor = read(control_path(root))
    observers = descriptor.get('observers', [])
    for observer in observers:
        state = process_state(observer)
        if state in ('absent', 'changed'):
            continue
        if state != 'alive':
            raise RuntimeError('Observer process identity unknown; cutover not admitted')
        request_python_exit(root, observer['pid'], observer_only=True)
    deadline = time.monotonic() + timeout
    while True:
        remaining = [row for row in observers if process_state(row) not in ('absent', 'changed')]
        if not remaining:
            return {'readers_exited': True, 'observed': len(observers)}
        if time.monotonic() >= deadline:
            raise RuntimeError('Old window readers did not confirm exit; no application replacement admitted')
        time.sleep(.1)


if __name__ == '__main__':
    raise SystemExit(main())
