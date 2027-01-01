"""Python-owned desktop control: no helene-host subprocess or native retry loop."""
from __future__ import annotations
import json
import os
from pathlib import Path
from queue import Queue
import secrets
import threading
import time
import typing  # Complete before GUI imports and owner-thread dataclasses can race.
import contextvars
from contextlib import contextmanager

from . import agents, config_cli
from .desktop_layout import state
from .essential_backup import load


class Controller:
    @property
    def selected(self):
        scoped = self._selection.get() if hasattr(self, '_selection') else None
        return scoped if scoped is not None else self._selected

    @selected.setter
    def selected(self, value):
        if hasattr(self, '_selection') and self._selection.get() is not None:
            self._selection.set(value)
        else:
            self._selected = value

    @contextmanager
    def selection(self, identity):
        """Each attached observer selects independently; no cross-window race."""
        token = self._selection.set(identity)
        try:
            yield
        finally:
            self._selection.reset(token)

    def __init__(self, root: Path, event, origin='', agent=''):
        self.root = root.resolve()
        self.event = event
        self.origin = origin
        self._selection = contextvars.ContextVar('helene_observer_agent', default=None)
        self.selected = agent or self._default()
        self.thread = None
        self.stop = threading.Event()
        self.exiting = False
        self.commands = Queue()
        self.nonce = secrets.token_hex(16)
        self.error = None
        self.lock = threading.RLock()
        self.helpers = []
        self.maintenance_tree = None
        self.publishers = {}
        self.transfer_lock=threading.Lock()
        from .storage_control import StorageControl
        self.storage = StorageControl()
        self.resume_lock=threading.Lock()
        self.update_watch_lock=threading.Lock()  # old download may still be closing on engine restart
        self.status_lock=threading.Lock()
        self.owner_status=None
        self.status_seen=0.0
        self.refresh_waiters={}
        self.locating = {}
        self.locator_lock = threading.Lock()

    def _default(self):
        try:
            value = json.loads((state(self.root)/'agent-default.json').read_text(encoding='utf-8'))
            found = agents.find(self.root, value['id'])
            if found and found.enabled:
                return found.id
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return agents.BASE_ID

    def current(self):
        found = agents.find(self.root, self.selected)
        if found is None:
            raise ValueError('Selected agent no longer exists')
        return found

    def control_only(self, agent):
        """An interrupted return needs the desktop controls, not a live channel.

        Never use this as a readiness or migration proof. After a successful
        explicit Resume the new channel is identified in the ordinary way.
        """
        cfg = agents.read_config(agent.config)
        if cfg.get('return_pending'):
            from .server_return import pending_marker
            return bool(pending_marker(agent.config, cfg, self.root))
        if cfg.get('mode') != 'remote':
            return False
        from .server_transfer import saved_transfer
        row = saved_transfer(agent.config)
        return bool(row.get('return') or row.get('return_offline') or row.get('phase') == 'server-stopped')

    def admit_window(self, agent, timeout=30):
        """The SSH return controls must open even when the HTTPS channel is down.

        Only a local listener needs ownership proof before publishing its key.
        Remote windows discover and connect after launch; this is never a
        migration or Resume proof, even if a saved address exists.
        """
        if self.control_only(agent):
            return {'control_only': True}
        if agents.read_config(agent.config).get('mode') == 'remote':
            return {'remote': True, 'deferred': True}
        return self.readiness(agent=agent, timeout=timeout)

    def _located_base(self, agent, cfg):
        """Share concurrent gateway probes, never cache a rotated tunnel URL."""
        from concurrent.futures import Future
        from .remote_locator import locate
        identity = (agent.id, json.dumps(cfg, sort_keys=True))
        with self.locator_lock:
            flight = self.locating.get(identity)
            if flight is None:
                self.locating[identity] = flight = Future()
                leader = True
            else:
                leader = False
        if leader:
            try:
                flight.set_result(locate(cfg))
            except BaseException as exc:
                flight.set_exception(exc)
            finally:
                with self.locator_lock:
                    del self.locating[identity]
        base = flight.result()
        if agents.read_config(agent.config) != cfg or self.control_only(agent):
            raise RuntimeError('Remote profile changed during discovery')
        return base

    def channel(self, *, program=False, bootstrap=False):
        agent = self.current()
        cfg = agents.read_config(agent.config)
        common = {'agent': agent.name, 'agent_id': agent.id, 'product':'Hélène',
                  'lang':cfg.get('lang',''),
                  'agents':[a.as_dict() for a in agents.roster(self.root)]}
        if self.control_only(agent):
            # Do not publish a stale VPS token or create a local channel key
            # while there is no listener belonging to this generation.
            return dict(common, base='', key='', local_agent=cfg.get('mode') != 'remote', control_only=True)
        if cfg.get('mode') == 'remote':
            discover = cfg.get('server_locator') == 'telegram-menu'
            base = cfg.get('base', '')
            if program and discover:
                # The MiniApp keeps /program/<id> and its device key. Only the
                # computer-side gateway may address the verified VPS directly.
                if bootstrap:
                    return dict(common, base='', key='', local_agent=False)
                base = self._located_base(agent, cfg)
            return dict(common, base=base, key=cfg.get('key',''),
                        local_agent=False, needs_remote=not cfg.get('base'),
                        discover_server=discover and not program)
        from .desktop_supervisor import _token
        from .python_relay import signature
        needs_login=bool((cfg.get('onboarding') or {}).get('subscription_login') and
            (cfg.get('relay') or {}).get('enabled') is True and
            not any(signature(agent.tree/'relay',slot) for slot in ('primary','secondary')))
        return dict(common, base=f'http://127.0.0.1:{agent.port}', key=_token(agent.tree),
                    needs_local_setup=cfg.get('setup_complete') is False,needs_subscription_login=needs_login)

    def start(self):
        """Jobs live in this Python process: process death closes every Job handle."""
        with self.lock:
            if self.exiting:raise RuntimeError('Programme Exit is already in progress')
            from . import owner_stop
            # Portable delivery: inherit the absent broker in every child.
            os.environ['HELENE_BROKER_DISABLED'] = '1'
            if owner_stop.stopped():
                return  # keep the control window available; only explicit Resume clears Stop
            if any(child.handle is not None and getattr(child, 'custody_uncertain', False)
                   for child in self.helpers):
                raise RuntimeError('Earlier child custody remains unconfirmed: ' + str(self.error))
            if self.thread and self.thread.is_alive():
                return
            from .channel_port import ensure_available
            for agent in agents.roster(self.root):
                changed=ensure_available(agent.config)
                if changed:self.event('channel-port-changed',{'agent':agent.id,**changed})
            self.stop = threading.Event()
            self.commands = Queue()
            self.nonce = secrets.token_hex(16)
            self.error = None
            with self.status_lock:
                self.owner_status=None
                self.status_seen=0.0
            def observe(value):
                # The owner and controller share a process. File export remains
                # independent for native/CLI readers, never a control dependency.
                snapshot=json.loads(json.dumps(value))
                with self.status_lock:
                    self.owner_status=snapshot
                    self.status_seen=time.monotonic()
                    waiter=self.refresh_waiters.get(snapshot.get('ack'))
                    if waiter is not None:waiter.set()
            # Resume and server return wait for a working reader on a deadline.
            # Only an ordinary window launch can wait on the channel alone.
            ordinary = (getattr(self, 'session_host', False) and not getattr(self, 'bootstrap', False)
                        and not self.resume_lock.locked() and not self.transfer_lock.locked())
            def own():
                try:
                    from . import desktop_supervisor
                    environment=dict(os.environ)
                    for key in ('HELENE_MIGRATION_SESSION_TREE','HELENE_MIGRATION_SESSION_JOB'):
                        environment.pop(key,None)
                    job=getattr(self,'update_job',None) or {}
                    if getattr(self,'bootstrap',False) and job.get('kind')=='migration':
                        environment.update(HELENE_MIGRATION_SESSION_TREE=str(Path(job['tree']).resolve()),
                                           HELENE_MIGRATION_SESSION_JOB=job['id'])
                    desktop_supervisor.run(state(self.root)/'helene.json', stop=self.stop,
                        desktop_roster=True, status_nonce=self.nonce, commands=self.commands,
                        runtime_program=getattr(self,'runtime_program',None),environ=environment,
                        status_observer=observe, memory_upgrade=ordinary and not job,
                        window_ready=getattr(self, 'window_ready', None), maintenance=self.storage)
                except BaseException as exc:
                    # Transfer the same uncertain handles, not just their text.
                    # Do not take self.lock: close() may be joining this thread.
                    for child in getattr(exc, 'children', ()):
                        child.custody_uncertain = True
                        if child.handle is not None and child not in self.helpers:
                            self.helpers.append(child)
                    self.error = str(exc)
                    try:
                        import traceback
                        from .program_state import directory
                        with (directory(self.root,'logs')/'engine-startup-error.log').open('a',encoding='utf-8') as log:
                            traceback.print_exception(exc,file=log)
                    except OSError:pass
                    self.event('engine-error', {'error':self.error})
            if self.origin:
                os.environ['HELENE_ORIGINS'] = self.origin
            self.thread = threading.Thread(target=own, name='helene-python-owner', daemon=True)
            self.thread.start()
            from .windows_mcp_runtime import manager
            manager(self).start()
            from .desktop_update_request import watch
            threading.Thread(target=watch,args=(self,self.stop),name='helene-update-requests',daemon=True).start()
            self.sync_publishers()

    def status(self):
        if self.error:
            raise RuntimeError(self.error)
        if not self.thread or not self.thread.is_alive():
            return {'agents':{}}
        with self.status_lock:
            if self.owner_status is None or time.monotonic()-self.status_seen > 3:
                raise RuntimeError('Python owner status not yet available')
            value=json.loads(json.dumps(self.owner_status))
        if value.get('nonce') != self.nonce:
            raise RuntimeError('Python owner generation differs')
        return value

    def refresh(self):
        if not self.thread or not self.thread.is_alive():
            self.sync_publishers()
            return
        identity = secrets.token_hex(16)
        waiter=threading.Event()
        with self.status_lock:self.refresh_waiters[identity]=waiter
        try:
            self.commands.put(identity)
            deadline = time.monotonic()+15
            while time.monotonic()<deadline:
                if waiter.wait(.1):
                    self.sync_publishers()
                    return
                if self.error:raise RuntimeError(self.error)
            raise TimeoutError('Configuration saved; process refresh is unconfirmed. Inspect before retrying.')
        finally:
            with self.status_lock:self.refresh_waiters.pop(identity,None)

    def sync_publishers(self):
        """Remote desktop export is Python-owned too, without a local brain."""
        from .server_bridge import Manager
        if not hasattr(self,'server_bridges'):self.server_bridges=Manager(self)
        self.server_bridges.sync()
        import sys
        desired={}
        for agent in agents.roster(self.root):
            cfg=load(agent.config)
            if cfg.get('mode')=='remote' and agent.enabled and not agent.conflict:
                if ((cfg.get('computer') or {}).get('remote') or {}).get('enabled') is True:
                    desired[agent.id]=agent
        for identity,child in list(self.publishers.items()):
            if identity not in desired or child.poll() is not None:
                child.stop();self.helpers.remove(child);del self.publishers[identity]
        for identity,agent in desired.items():
            if identity in self.publishers:continue
            argv=[sys.executable,'-B',str(self.root/'app/localharness/remote_computer_client.py'),
                  'run','--config',str(agent.config),'--data',str(agent.tree)]
            # This helper serves exactly the remote profile. An unscoped POSIX
            # guardian inherits every held local lease and can keep a disabled
            # peer locked until the publisher exits.
            env=dict(os.environ,HELENE_TREE=str(agent.tree.resolve()))
            self.publishers[identity]=self.background(argv,agent.tree/'remote-computer.log',env)

    def readiness(self, timeout=30, require_runner=False, agent=None, cancelled=None):
        """Identify anonymously before sending a tree key; measure owned runner."""
        import urllib.request
        import urllib.error
        import urllib.parse
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self,*args,**kwargs): return None
        http=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
        target=agent or self.current()
        cfg=load(target.config)
        if cfg.get('mode')=='remote':
            from .python_updates import request_json
            if self.control_only(target):
                raise RuntimeError('Remote channel unavailable during return')
            base = (self._located_base(target, cfg) if cfg.get('server_locator') == 'telegram-menu'
                    else str(cfg.get('base', '')).rstrip('/'))
            value=request_json(base+'/api/home', headers={'Authorization': 'Bearer ' + str(cfg.get('key',''))})
            if not isinstance(value,dict) or not value.get('tree'):raise ValueError('Remote channel identity unavailable')
            # The migration receipt binds the configured profile separately
            # from the current origin proved by the agent's menu challenge.
            return {'remote':True,'base':cfg.get('base'),'connected_base':base,'connected':True}
        from .desktop_supervisor import _token
        base=f'http://127.0.0.1:{target.port}'
        end=time.monotonic()+timeout
        last='channel is starting'
        while True:
            if self.stop.is_set() or (cancelled is not None and cancelled()):
                raise InterruptedError('Startup cancelled before readiness confirmation')
            state = {}
            try:
                state=self.status().get('agents',{}).get(target.id,{})
                who=json.load(http.open(base+'/api/who',timeout=2))
                if who.get('product')!='Hélène' or Path(who.get('root','')).resolve()!=target.config.parent.resolve():
                    raise ValueError('Foreign process owns the selected channel port')
                home=json.load(http.open(base+'/api/home?key='+urllib.parse.quote(_token(target.tree)),timeout=2))
                if Path(home.get('tree','')).resolve()!=target.tree.resolve():
                    raise ValueError('Channel data identity differs')
                if not state.get('raised') or who.get('pid')!=state.get('pids',{}).get('channel'):
                    raise RuntimeError('Channel is not owned by this Python generation')
                proof={'id':target.id,'tree':str(target.tree.resolve()),'channel_pid':who['pid'],
                       'problems':state.get('problems',{})}
                from .desktop_supervisor import runner_required
                if require_runner and runner_required(cfg, target.id):
                    if state.get('problems',{}).get('runner'):
                        raise ValueError(state['problems']['runner'])
                    reader=load(target.tree/'memory/.control/desk_inbox/.reader.json')
                    # Deep Windows scripts may report an extended __file__,
                    # while the profile always records the logical DOS path.
                    from .windows_paths import Path as FilePath
                    code=FilePath(target.config.parent, str(cfg.get('code') or '../../live')).resolve()
                    if reader.get('pid')!=state.get('pids',{}).get('runner') or not 0 <= time.time()-reader.get('at',0)<15:
                        raise RuntimeError('Runner ownership heartbeat unconfirmed')
                    if FilePath(reader.get('code','')).resolve()!=code:
                        raise ValueError('Runner did not import the preserved source')
                    proof.update(runner_pid=reader['pid'],code=str(code))
                return proof
            except (OSError, RuntimeError) as exc:
                last=str(exc)
                startup=state.get('startup',{}) if isinstance(state,dict) else {}
                if require_runner and startup.get('state') == 'starting':
                    last += f" (startup: {startup.get('phase')}, {startup.get('elapsed',0)}s)"
            if time.monotonic()>=end: raise TimeoutError(last)
            time.sleep(.2)

    def close(self):
        self.stop.set()  # No cancellation/import/config failure may skip this barrier.
        try:
            from .python_updates import cancel_waiting
            cancel_waiting(self)
        except Exception:pass  # Bookkeeping cannot bypass captured child custody.
        from .desktop_supervisor import stop_children
        with self.lock:
            self.stop.set()  # also wakes the primary supervisor's own fanout
            failures = []
            if hasattr(self,'server_setup_jobs'):
                from .server_bridge_install import close as close_server_setup
                try:close_server_setup(self)
                except RuntimeError as exc:failures.append(str(exc))
            if hasattr(self,'server_bridges'):
                try:self.server_bridges.close()
                except RuntimeError as exc:failures.append(str(exc))
            def stop_helpers():
                snapshot = tuple(self.helpers)
                try:
                    stop_children({f'helper:{i}': c for i, c in enumerate(snapshot)
                                   if c.handle is not None})
                except (OSError, RuntimeError) as exc:
                    failures.append(str(exc))
                # Keep unknown handles even if a concurrent helper returned.
                self.helpers[:] = list(dict.fromkeys(
                    c for c in (*self.helpers, *snapshot) if c.handle is not None))
            stop_helpers()
            if self.thread:
                self.thread.join(15)
                if self.thread.is_alive():
                    failures.append('Python child shutdown unconfirmed')
                else:
                    self.thread = None
                    stop_helpers()  # may have received the supervisor's faults
                if self.error:
                    failures.append(self.error)
            if failures:
                self.error = '; '.join(dict.fromkeys(failures))
                raise RuntimeError(self.error)
            self.publishers.clear()

    def background(self, argv, log, env=None, *, helper_tree=None):
        from .desktop_supervisor import JobChild, CustodyFault
        from . import owner_stop
        with self.lock:
            if self.exiting:raise RuntimeError('Programme Exit is already in progress')
            if (helper_tree is not None and getattr(self, 'maintenance_tree', None) == helper_tree
                    and self.storage.worker is not threading.current_thread()):
                raise RuntimeError('memory_storage_busy')
            if any(c.handle is not None and getattr(c, 'custody_uncertain', False)
                   for c in self.helpers):
                raise CustodyFault('Earlier helper admission remains unconfirmed')
            try:
                from .update_process import python_launch
                argv, cwd = python_launch(argv, self.root)
                custody = {} if os.name == 'nt' else {'helper_tree': helper_tree}
                child=JobChild.spawn(argv,cwd=cwd,env=env or dict(os.environ),log=log,
                                     stopped=lambda:self.stop.is_set() or owner_stop.stopped(), **custody)
            except CustodyFault as exc:
                for child in getattr(exc, 'children', ()):
                    child.custody_uncertain = True
                    if child.handle is not None and child not in self.helpers:
                        self.helpers.append(child)
                self.error = str(exc)
                raise
            if helper_tree is not None:
                child.helper_tree = helper_tree
            self.helpers.append(child)
        return child

    def helper(self, argv, env=None, timeout=90, *, helper_tree=None):
        import tempfile
        with tempfile.TemporaryDirectory(prefix='helene-helper-') as temporary:
            log=Path(temporary)/'output'
            child=self.background(argv,log,env,helper_tree=helper_tree)
            try:
                deadline=time.monotonic()+timeout
                while time.monotonic()<deadline:
                    code=child.poll()
                    if code is not None:
                        if code:raise RuntimeError('Helper failed; inspect its component state')
                        return json.loads(log.read_text(encoding='utf-8').splitlines()[-1])
                    time.sleep(.1)
                raise TimeoutError('Helper did not finish')
            finally:
                try:
                    if child.handle is not None:
                        child.stop()
                except (OSError, RuntimeError) as exc:
                    child.custody_uncertain = True
                    self.error = str(exc)
                    raise
                finally:
                    if child.handle is None and child in self.helpers:
                        self.helpers.remove(child)

    def invoke(self, command, args):
        if command == 'update_progress':
            from .python_updates import update_progress
            return update_progress(self)
        agent = self.current()
        if command == 'config_load':
            from .config_transaction import read_snapshot
            try:value,seen=read_snapshot(agent.config)
            except FileNotFoundError:value,seen={},None
            return {'config':value, 'path':str(agent.config),
                    'tree':str(agent.tree), 'exe_dir':str(self.root),
                    'agent_id':agent.id,'agent_name':agent.name,
                    'mtime_ns':seen}
        if command == 'config_save':
            operation=args.get('phone_operation')
            if operation is not None and (not isinstance(operation,str) or not __import__('re').fullmatch('[a-f0-9]{32}',operation)):
                raise ValueError('Invalid phone settings operation')
            result = config_cli.save(agent.config,args['config'],args.get('mtimeNs'))
            if result.get('ok'):
                from . import boot, brain_trail
                saved=load(agent.config)
                from .package_notice import write
                # Manual archive updates recover the latest agent settings
                # from data, independently of the previous code directory.
                try:
                    write(agent.tree/'memory/.state/helene-profile.json',
                        {key:value for key,value in saved.items() if key not in ('tree','code','python','app','runner','port','installed')})
                except OSError as error:result['warning']='Настройки сохранены; копия настроек в данных не обновилась: '+str(error)
                if operation:
                    try:
                        write(agent.tree/'memory/.state/phone-settings-receipt.json',{'operation':operation,
                            'state':'saved','mtime_ns':result.get('mtime_ns'),'at':time.time()})
                    except OSError as error:result['warning']='Настройки сохранены; квитанция сохранения не записалась: '+str(error)
                code=Path(str(saved.get('code') or '../../live'))
                if not code.is_absolute():code=(agent.config.parent/code).resolve()
                try:
                    brain_trail.project(agent.tree,agent.config,saved,
                        lambda tree,cfg:boot.project_brain(tree,cfg,code_dir=code))
                except (OSError,ValueError,RuntimeError) as exc:
                    # The config save already committed. Report the un-applied
                    # projection rather than pretending the save never happened.
                    result['warning']='Settings saved; selected model consumer has not applied them: '+str(exc)
                self.refresh()
                if (load(agent.config).get('relay') or {}).get('enabled'):
                    from .python_relay import hot_settings
                    try:
                        hot_settings(agent)
                        result['relay']='Настройки реле применены без перезапуска'
                    except (OSError,ValueError) as exc:
                        result['warning']='Settings saved; relay has not applied them: '+str(exc)
                        result['relay']=result['warning']
            return result
        if command == 'engine_restart':
            if not self.storage.restart_lock.acquire(blocking=False):
                raise RuntimeError('memory_storage_busy')
            try:
                self.close(); self.start()
                return {'ok':True}
            finally:
                self.storage.restart_lock.release()
        if command == 'agents_list':
            states=self.status().get('agents',{})
            return {'agents':[dict(a.as_dict(), current=a.id==self.selected,
                         default=a.id==self._default(),
                         raised=states.get(a.id,{}).get('raised',False))
                    for a in agents.roster(self.root)],'current':self.selected,'owner':'python'}
        if command == 'switch_agent':
            target=agents.find(self.root,args['id'])
            if not target or not target.enabled or target.conflict:
                raise ValueError('Agent unavailable')
            self.admit_window(target)
            self.selected=target.id
            self.event('replace-window',{'script':'window.DESK_CONFIG_OVERRIDE = '+json.dumps(self.channel())+';'})
            return {'ok':True,'id':target.id,'name':target.name}
        if command == 'agent_default_set':
            target=agents.set_default(self.root,args['id'])
            return {'ok':True,'id':target.id,'name':target.name}
        if command == 'agent_add':
            soul=args.get('soul') or {'kind':args.get('soulKind','canonical'),'text':args.get('soulText','')}
            result=agents.create(self.root,args['name'],soul=soul,donor_id=args.get('soulFrom'))
            self.refresh()
            return result.as_dict()
        if command == 'agent_enabled_set':
            result=agents.set_enabled(self.root,args['id'],args['enabled'])
            self.refresh()
            return {'ok':True,'id':result.id,'enabled':result.enabled,'owner':'python'}
        if command == 'agent_remove':
            target=agents.find(self.root,args['id'])
            if target is None or target.base or target.enabled or target.id==self.selected:
                raise ValueError('Disable the non-base agent before removal')
            self.refresh()
            if self.status().get('agents',{}).get(target.id,{}).get('roles'):
                raise RuntimeError('Agent still has owned processes')
            return {'ok':True,'attic':str(agents.remove_agent(self.root,target.id))}
        if command.startswith('local_files_'):
            from . import local_files_cli
            return local_files_cli.handle(dict(args,action=command.removeprefix('local_files_')))
        from .python_desktop_commands import invoke
        return invoke(self,command,args)
