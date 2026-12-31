"""Disposable extraction failure, with a private roster and no network or GUI."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import python_app
from localharness import (agents, desktop_layout, desktop_supervisor as supervisor,
                          desktop_update_request as jobs, first_start, owner_stop,
                          portable_profile, session_exit, session_host as session)
from localharness.package_notice import read, write
from localharness.windows_paths import Path as FilePath, logical


class WindowStartup(unittest.TestCase):
    def setUp(self):
        base = FilePath(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = base/'user/Helene'
        self.tree = self.home/'data'
        self.config = self.home/'desktop/helene.json'
        self.a, self.b = base/'A', base/'Б'
        self.tree.mkdir(parents=True)
        write(self.tree/'memory/existing.json', {'keep': True})
        self.enterContext(patch.dict(os.environ, HOME=str(self.home.parent), USERPROFILE=str(self.home.parent),
                                     HELENE_USER_DATA=str(self.tree), LOCALAPPDATA=str(base/'appdata')))
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        self.enterContext(patch.object(first_start.Places, 'current', return_value=Mock(data=self.tree)))
        for folder in (self.a, self.b):
            self.package(folder)
        write(self.config, portable_profile.rebase_program(
            {'tree':str(self.tree), 'port':8120, 'setup_complete':True}, self.a))
        self.enterContext(patch.object(desktop_layout, '__file__', str(self.a/'app/localharness/desktop_layout.py')))
        self.enterContext(patch.object(owner_stop, 'stopped', return_value=False))
        self.enterContext(patch('http.server.ThreadingHTTPServer.__init__', self.no_socket))
        self.enterContext(patch('python_app._LoopbackHTTPServer', return_value=Mock(server_port=39001)))
        self.enterContext(patch('localharness.linux_desktop.configure'))
        self.enterContext(patch('localharness.channel_port.ensure_available'))
        self.enterContext(patch('localharness.windows_mcp_runtime.manager'))
        self.enterContext(patch('localharness.desktop_update_request.watch'))
        self.enterContext(patch('localharness.prepared_update.monitor'))
        self.enterContext(patch.object(supervisor, '_port_busy', return_value=False))
        self.enterContext(patch.object(session.Controller, 'sync_publishers'))
        self.enterContext(patch('urllib.request.build_opener', return_value=Mock(open=self.http)))
        self.enterContext(patch.object(session, '_rpc', self.transport))
        self.real_spawn = supervisor.JobChild.spawn
        self.enterContext(patch.object(supervisor.JobChild, 'spawn', side_effect=self.spawn))
        self.actual_state = session.process_state
        self.enterContext(patch.object(session, 'process_state', self.process_state))
        self.enterContext(patch.object(python_app.Application, 'serve', self.render))
        self.browser = self.enterContext(patch('webbrowser.open', return_value=False))
        self.hosts, self.commands = {}, []
        self.addCleanup(self.stop)

    @staticmethod
    def no_socket(server, *_):
        server.server_port = 39000

    def package(self, root):
        write(root/'python-app.json', {'delivery':'portable', 'desktop_profile':desktop_layout.FORMAT,
                                      'version':'4.0.0'})
        for path in ('app/static/index.html', agents.DEFAULT_PYTHON, 'app/deskapp.py',
                     'app/localharness/runner.py', 'app/localharness/session_host.py'):
            write(root/path, {})

    def stop(self):
        for host, thread in self.hosts.values():
            host.stop.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def process_state(self, value):
        if value.get('generation') in self.hosts:
            return 'alive' if self.hosts[value['generation']][1].is_alive() else 'absent'
        return self.actual_state(value)

    def spawn(self, argv, **kwargs):
        self.commands.append((argv, kwargs['cwd']))
        if '--root' not in argv:
            role = Path(argv[2]).stem
            if role == 'deskapp' and self.host.root == self.a:
                # Run a genuinely broken channel under the Windows Job, without
                # importing the product, opening a listener or using a profile.
                if os.name == 'nt':
                    script = self.a/'app/deskapp.py'
                    script.write_text('import missing_fixture_module_400\n')
                    return self.real_spawn([sys.executable, *argv[1:]], **kwargs)
                return Mock(pid=81, handle=None, poll=Mock(return_value=1))
            return Mock(pid=82 if role == 'deskapp' else 83, handle=None, poll=Mock(return_value=None))
        root = Path(argv[argv.index('--root')+1])
        host = self.host = session.Host(root, window_start='--window-start' in argv)
        host.server = Mock()
        host.descriptor['pid'] = 10000000 + len(self.hosts)
        thread = threading.Thread(target=host.run, daemon=True)
        self.hosts[host.descriptor['generation']] = host, thread
        thread.start()
        self.child = Mock(pid=host.descriptor['pid'], poll=Mock(return_value=None), stop=host.stop.set)
        return self.child

    def transport(self, descriptor, action, args=None, **_):
        host = self.hosts[descriptor['generation']][0]
        if action == 'readiness':
            host.owner.refresh()  # a real supervisor tick; don't wait the production 30s
            args = dict(args, timeout=0)
        return host.dispatch(action, args or {})

    def http(self, url, **_):
        if self.host.root == self.a:
            if os.name == 'nt':
                until = time.monotonic()+5
                while b'missing_fixture_module_400' not in (self.tree/'deskapp.log').read_bytes() and time.monotonic()<until:
                    time.sleep(.02)
            raise ConnectionRefusedError('broken channel')
        result = ({'pid':82, 'product':'Hélène', 'root':str(self.config.parent)} if '/api/who' in url
                  else {'tree':str(self.tree)})
        return io.BytesIO(json.dumps(result).encode())

    @staticmethod
    def render(app):
        app.stopping.set()

    def open(self, root):
        desktop_layout.__file__ = str(root/'app/localharness/desktop_layout.py')
        return python_app._main(['--root', str(root), '--browser'])

    def test_failed_fresh_channel_releases_profile_for_b_but_failed_reattach_does_not(self):
        with self.assertRaisesRegex(TimeoutError, 'broken channel'):
            self.open(self.a)
        self.assertEqual(self.process_state(self.host.descriptor), 'absent')
        self.assertFalse(session_exit.requested(self.a))
        if os.name == 'nt':
            self.assertIn('missing_fixture_module_400', (self.tree/'deskapp.log').read_text())
        self.assertFalse(any('runner.py' in str(argv) for argv, _ in self.commands))
        self.assertEqual(self.open(self.b), 0)
        self.assertEqual(Path(read(self.config)['code']), self.b/'tree')
        self.assertTrue(read(self.tree/'memory/existing.json')['keep'])
        self.host.owner.refresh()
        self.assertIn('runner', self.host.owner.status()['agents']['main']['roles'])
        with patch.object(self.host.owner, 'admit_window', side_effect=RuntimeError('observer failed')):
            with self.assertRaisesRegex(RuntimeError, 'observer failed'):
                self.open(self.b)
        self.assertEqual(self.process_state(self.host.descriptor), 'alive')
        self.assertFalse(self.host.stop.is_set())
        self.assertFalse(self.host.observers)
        self.assertEqual(len(self.hosts), 2)

    def test_serve_failure_and_first_attach_failure(self):
        with patch.object(python_app.Application, 'serve', side_effect=RuntimeError('GUI failed')):
            with self.assertRaisesRegex(RuntimeError, 'GUI failed'):
                self.open(self.b)
        self.assertEqual(self.process_state(self.host.descriptor), 'absent')
        with patch.object(session, 'SessionClient', side_effect=RuntimeError('registration failed')):
            with self.assertRaisesRegex(RuntimeError, 'registration failed'):
                self.open(self.b)
        self.child.release.assert_not_called()
        self.assertTrue(self.host.stop.is_set())
        self.assertIsNone(self.host.owner.thread)

    def attach(self):
        return session.attach(self.a, lambda *_:None, 'http://127.0.0.1:39101', window_start=True)

    def test_other_observer_commits_while_first_is_failing(self):
        first = self.attach()
        second = self.attach()
        first.close()
        self.assertFalse(self.host.stop.is_set())
        second.window_ready()
        second.close()
        self.assertTrue(self.host.window_gate.is_set())
        self.assertFalse(self.host.stop.is_set())

    def test_native_close_before_ready_and_automatic_render(self):
        desktop_layout.__file__ = str(self.b/'app/localharness/desktop_layout.py')
        self.enterContext(patch('localharness.first_start_profile.prepared', return_value=True))
        self.enterContext(patch('localharness.first_start.configured', return_value=True))
        self.enterContext(patch('localharness.portable_start.initialize'))
        self.enterContext(patch('localharness.windows_shortcuts.after_import'))
        self.enterContext(patch('localharness.login_migration.commit'))
        self.enterContext(patch('python_app.bind_native_reload'))
        self.enterContext(patch('python_app.bind_window_state'))
        self.enterContext(patch('localharness.cocoa_js_bridge.install'))
        self.enterContext(patch('python_app.window_geometry', return_value={'width':1024, 'height':768}))
        webview = Mock(settings={}, screens=[None])
        self.enterContext(patch.dict(sys.modules, webview=webview))
        rendered = []
        self.enterContext(patch.object(python_app.Application, 'serve', lambda app: rendered.append(app)))
        args = ['--root', str(self.b), '--launch-intent', 'automatic']
        python_app._main(args)
        self.assertEqual(self.process_state(self.host.descriptor), 'absent')

        def render(**_):
            app = rendered[-1]
            self.assertFalse(self.host.window_gate.is_set())
            app.invoke('python_ready', {})
            self.assertTrue(self.host.window_gate.is_set())
            self.host.owner.refresh()
            self.assertIn('runner', self.host.owner.status()['agents']['main']['roles'])
        webview.start.side_effect = render
        self.assertEqual(python_app._main(args), 0)
        self.assertEqual(self.process_state(self.host.descriptor), 'alive')

    def test_migration_proof_can_see_runner(self):
        client = self.attach()
        self.addCleanup(client.close)
        app = python_app.Application(self.a, self.a/'app/static')
        self.addCleanup(app.close)
        app.host, app.migration_id = client, 'operation'
        from localharness.program_state import operation_root
        write(operation_root(self.a, create=True)/'python-migration.json', {'id':'operation'})
        def proof(*args, **kwargs):
            self.assertTrue(self.host.window_gate.is_set())
            return {'id':'main'}
        with patch.object(python_app, 'migration_proof', side_effect=proof) as check, \
             patch('localharness.windows_shortcuts.after_import'), \
             patch('localharness.app_migration.confirm_started', return_value={'state':'completed'}):
            self.assertTrue(app.confirm_ui()['confirmed'])
            check.assert_called_once()

    def test_unconfirmed_close_is_not_minimize_and_stop_survives(self):
        import ast, python_tray
        client = self.attach()
        app = Mock(exiting=False, relaunch=False, host=client)
        self.assertTrue(python_app.linux_window_closing(app))
        node = next(n for n in ast.walk(ast.parse(Path(python_tray.__file__).read_text(encoding='utf-8')))
                    if isinstance(n, ast.FunctionDef) and n.name == 'closing')
        native = Mock()
        scope = dict(app=app, native=native, CloseReason=Mock(UserClosing=1))
        exec(compile(ast.Module(body=[node], type_ignores=[]), 'tray-closing', 'exec'), scope)
        event = Mock(CloseReason=1, Cancel=False)
        scope['closing'](None, event)
        self.assertFalse(event.Cancel)
        native.Hide.assert_not_called()
        latch = self.tree/'owner-stop.json'
        write(latch, {'via':'fixture'})
        with patch.object(owner_stop, 'stopped', return_value=True):
            client.start()
            client.close()
            self.assertEqual(self.process_state(self.host.descriptor), 'absent')
            self.assertTrue(latch.is_file())
            self.assertFalse(session.ensure_available(self.b))

    def test_suspended_download_without_writer_does_not_pin_failed_window(self):
        for state in ('attention', 'paused'):
            with self.subTest(state=state):
                client = self.attach()
                job = dict(state=state, phase='downloading', kind='download', program=str(self.a),
                           paused_from='running', execution_owner={'pid':os.getpid()})
                write(jobs.path(self.tree), job)
                with self.host.lock:
                    observers = dict(self.host.observers)
                    self.host.observers.clear()
                    self.assertFalse(self.host._rollback_window())  # unknown birth
                    self.host.observers.update(observers)
                job['execution_owner']['birth'] = -1
                write(jobs.path(self.tree), job)
                client.close()
                self.assertEqual(self.process_state(self.host.descriptor), 'absent')
                self.assertEqual(jobs.status(self.tree)['state'], state)
                jobs.path(self.tree).unlink()

    def test_hold_stop_busy_and_other_observer_birth(self):
        client = self.attach()
        host = self.host
        with host.lock:
            host.observers.clear()
            for lock in (host.owner.transfer_lock, host.owner.resume_lock, host.owner.update_watch_lock):
                with lock:self.assertFalse(host._rollback_window())
            with patch.object(owner_stop, 'stopped', return_value=True):
                self.assertFalse(host._rollback_window())
            with patch.object(host.owner, 'update_job', {'id':'fixture'}, create=True):
                self.assertFalse(host._rollback_window())
            write(jobs.path(self.tree), {'state':'running', 'program':str(self.a)})
            self.assertFalse(host._rollback_window())
            self.assertEqual(jobs.status(self.tree)['state'], 'running')
            jobs.path(self.tree).unlink()
            host.observers['other'] = {'pid':os.getpid(), 'origin':''}
            self.assertFalse(host._rollback_window())  # unknown birth
            host.observers['other']['birth'] = -1
            self.assertTrue(host._rollback_window())   # changed birth, no live observer
        client.close()
        self.assertFalse(session_exit.requested(self.a))

    @unittest.skipUnless(os.name=='nt', 'Win32 CreateProcess')
    def test_long_owner_channel_runner_launches(self):
        deep = self.b/('Э'*102)/('a'*102)/('b'*70)
        self.package(deep)
        self.assertEqual(self.open(deep), 0)
        self.host.owner.refresh()
        self.assertEqual(len(self.commands), 3)
        write(self.tree/'memory/.control/desk_inbox/.reader.json',
              {'pid':83, 'at':time.time(), 'code':os.fspath(deep/'tree')})
        self.assertEqual(self.host.owner.readiness(timeout=0, require_runner=True)['code'], str(deep/'tree'))
        self.host.owner.background([str(deep/agents.DEFAULT_PYTHON), '-B',
            str(deep/'app/localharness/remote_computer_client.py')], self.tree/'remote.log')
        self.assertEqual(len(self.commands), 4)
        for argv, cwd in self.commands:
            self.assertLess(len(str(cwd).encode('utf-16-le')), 500)
            index = 3 if '--root' in argv else 2
            self.assertTrue(argv[0].startswith('\\\\?\\'))
            self.assertTrue(argv[index].startswith('\\\\?\\'))
            script = FilePath(logical(argv[index]))
            self.assertTrue(script.is_relative_to(deep))
            script.write_text('import sys; print(sys.dont_write_bytecode, sys.argv[1:])\n')
            log = self.tree/(script.stem+'.test.log')
            child = self.real_spawn([sys.executable, *argv[1:]], cwd=cwd,
                env=dict(os.environ), log=log, stopped=lambda:False)
            try:
                until = time.monotonic()+10
                while (code := child.poll()) is None and time.monotonic()<until:time.sleep(.02)
                self.assertEqual(code, 0, log.read_bytes())
                self.assertIn(b'True', log.read_bytes())
            finally:
                if child.handle is not None:child.stop()


if __name__ == '__main__':
    unittest.main()
