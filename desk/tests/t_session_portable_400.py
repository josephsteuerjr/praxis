"""One desktop profile, two disposable extractions; no live processes or services."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK), str(DESK/'localharness')]
from localharness import (agents, desktop_layout, desktop_supervisor, owner_resume,
                          owner_stop, portable_profile, program_commands,
                          session_exit, session_host, ui_language, window_preferences)
from localharness.package_notice import read, write
from localharness.python_controller import Controller


class PortableSession(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = base / 'profile/Helene'
        self.state = self.home / 'desktop'
        self.tree = self.home / 'data'
        self.peer = self.state / 'agents/second/helene.json'
        self.config = self.state / 'helene.json'
        self.program = base / 'first copy'
        self.other = base / 'second copy'
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home.parent), USERPROFILE=str(self.home.parent),
                                     LOCALAPPDATA=str(base/'appdata'), HELENE_USER_DATA=str(self.home)))
        self.enterContext(patch.object(desktop_layout, '__file__', str(self.program/'app/localharness/desktop_layout.py')))
        for folder in (self.program, self.other):
            write(folder/'python-app.json', {'desktop_profile':desktop_layout.FORMAT,
                  'delivery':'portable', 'version':'4.0.0'})
            for name in (agents.DEFAULT_PYTHON, 'app/deskapp.py', 'app/localharness/runner.py'):
                path = folder / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
        for config, tree, port in ((self.config, self.tree, 8094),
                                   (self.peer, self.home/'agents/second/data', 8095)):
            tree.mkdir(parents=True)
            write(config, portable_profile.rebase_program(
                {'tree':str(tree), 'port':port, 'lang':'ru', 'setup_complete':True}, self.program))
        write(self.state/'agent-default.json', {'id':'second'})
        self.origin = 'http://127.0.0.1:39101'
        self.descriptor = {'program':str(self.program), 'tree':str(self.tree),
            'format':session_host.FORMAT, 'state':'running', 'pid':212, 'birth':42.5,
            'generation':'synthetic', 'observer_origins':[self.origin],
            'extraction':session_host._extraction(self.program)}

    def test_external_settings_launch_real_supervisor_plans_from_selected_program(self):
        controller = Controller(self.program, lambda *_:None)
        loaded = controller.invoke('config_load', {})
        self.assertEqual(loaded['agent_id'], 'second')
        self.assertEqual(Path(loaded['path']), self.peer)
        self.assertEqual(Path(loaded['exe_dir']), self.program)
        controller.session_host = True
        with (patch.object(owner_stop, 'stopped', return_value=False),
              patch.object(controller, 'sync_publishers'), patch('localharness.channel_port.ensure_available'),
              patch('localharness.windows_mcp_runtime.manager'), patch('localharness.desktop_update_request.watch'),
              patch.object(desktop_supervisor, 'run') as run):
            controller.start()
            controller.thread.join(5)
            self.assertIsNone(controller.error)
            self.assertEqual(run.call_args.args[0], self.config)
            self.assertTrue(run.call_args.kwargs['memory_upgrade'])
        plans = desktop_supervisor._plans(self.config, session_host=False, desktop_roster=True)
        self.assertEqual(set(plans), {'main', 'second'})
        for name, config in (('main', self.config), ('second', self.peer)):
            tree, group = plans[name]
            for role in ('channel', 'runner'):
                spec = group[name+':'+role]
                self.assertEqual(Path(spec.env['HELENE_CONFIG']), config)
                self.assertEqual(Path(spec.env['HELENE_WINDOW_ROOT']), self.program)
                self.assertTrue(Path(spec.argv[0]).is_relative_to(self.program))
                self.assertTrue(Path(spec.argv[2]).is_relative_to(self.program))
                self.assertTrue(spec.log.is_relative_to(tree))
                self.assertIn('B', spec.argv[1])
        write(self.config, portable_profile.rebase_program(read(self.config), self.other))
        with self.assertRaisesRegex(ValueError, 'Program paths'):
            desktop_supervisor._plans(self.config, session_host=False, desktop_roster=True)
        bad = self.program / 'unwanted-data'
        write(self.config, portable_profile.rebase_program(dict(read(self.config), tree=str(bad)), self.program))
        with self.assertRaises(ValueError):
            desktop_supervisor._plans(self.config, session_host=False, desktop_roster=True)
        self.assertFalse(bad.exists())

    def test_preferences_language_and_exit_survive_replacement(self):
        program_commands.invoke(self.program, self.program, 'window_preferences',
                                {'key':'draft.main', 'value':'keep me'})
        self.assertEqual(ui_language.for_root(self.other), 'ru')
        session_exit.record(self.program, self.descriptor)
        self.assertTrue(session_exit.matches(self.program, self.descriptor))
        self.assertFalse(session_exit.matches(self.other, self.descriptor))
        self.assertTrue(session_exit.requested(self.other))
        self.assertEqual(window_preferences.storage(self.other), {'draft.main':'keep me'})
        for program in (self.program, self.other):
            self.assertFalse((program/'window-preferences.json').exists())
            self.assertFalse((program/'.helene').exists())
        self.assertTrue((self.state/'window-preferences.json').is_file())
        session_exit.clear_for_manual_start(self.other)
        self.assertFalse(session_exit.requested(self.other))

    def test_live_program_identity_and_origin_follow_rebound_profile_not_stale_root(self):
        control = session_host.control_path(self.program)
        write(control, self.descriptor)
        hint = self.state/'.helene/desktop-supervisor/session-location.json'
        write(hint, {k:self.descriptor[k] for k in ('tree', 'pid', 'birth', 'generation')})
        write(self.config, dict(read(self.config), tree=str(self.home/'returned')))
        with patch.object(session_host, 'process_state', return_value='alive'):
            self.assertTrue(session_host.ensure_available(self.program))
            self.assertEqual(session_host.control_path(self.other), control)
            self.assertTrue(session_host.configured_origin(self.peer, self.origin))
            self.assertTrue(session_host.configured_origin(self.config, self.origin))
            self.assertFalse(session_host.configured_origin(self.config, self.origin+'1'))
            self.assertFalse(session_host.configured_origin(self.state/'other.json', self.origin))
            before = self.config.read_bytes()
            with self.assertRaisesRegex(RuntimeError, 'another copy'):
                portable_profile.bind_program(self.other)
            self.assertEqual(self.config.read_bytes(), before)
            write(self.program/'python-app.json', dict(read(self.program/'python-app.json'), version='4.0.1'))
            self.assertFalse(session_host.configured_origin(self.config, self.origin))
            with self.assertRaisesRegex(RuntimeError, 'another copy'):
                session_host.ensure_available(self.program)
        with patch.object(session_host, 'process_state', return_value='absent'):
            self.assertFalse(session_host.ensure_available(self.other))

    def test_launch_winner_rebinds_after_a_competing_prepare(self):
        for config in (self.config, self.peer):
            write(config, portable_profile.rebase_program(read(config), self.other))
        def spawn(argv, **kwargs):
            self.assertEqual(kwargs['cwd'], self.program)
            for config in (self.config, self.peer):
                self.assertEqual(read(config)['python'], str(self.program/agents.DEFAULT_PYTHON))
            write(session_host.control_path(self.program), self.descriptor)
            return Mock(pid=self.descriptor['pid'])
        with (patch.object(desktop_supervisor.JobChild, 'spawn', side_effect=spawn) as launch,
              patch.object(session_host, 'SessionClient'), patch.object(session_host, '_rpc'),
              patch.object(session_host, 'process_state', return_value='alive')):
            session_host.attach(self.program, lambda *_:None)
            session_host.attach(self.program, lambda *_:None)
            launch.assert_called_once()
            with self.assertRaisesRegex(RuntimeError, 'another copy'):
                session_host.attach(self.other, lambda *_:None)
            launch.assert_called_once()

    def test_published_descriptor_identifies_extraction_and_rejects_replaced_folder(self):
        def fake_server(server, *_):
            server.server_port = 39000
        with patch('http.server.ThreadingHTTPServer.__init__', fake_server):
            host = session_host.Host(self.program)
        host.publish('running')
        self.assertTrue(session_host.ensure_available(self.program))
        self.program.rename(self.program.with_name('retired copy'))
        self.other.rename(self.program)
        with self.assertRaisesRegex(RuntimeError, 'another copy'):
            session_host.ensure_available(self.program)

    def test_windows_imported_stop_remains_until_explicit_resume(self):
        client = self.tree/'owner-stop.json'
        imported = self.state/'owner-stop.json'
        write(imported, {'via':'legacy'})
        windows = Mock(wraps=os, name='windows')
        windows.name = 'nt'
        with (patch.object(owner_stop, 'os', windows), patch.object(owner_resume, 'os', windows),
              patch.object(owner_stop, 'client_file', return_value=client),
              patch.object(owner_stop, 'legacy_client_file', return_value=None),
              patch.object(owner_stop, 'seed_file', return_value=None)):
            self.assertTrue(owner_stop.stopped())
            self.assertIn('legacy-roster', owner_resume.clear())
            self.assertFalse(owner_stop.stopped())
            self.assertFalse(imported.exists())

    def test_posix_desktop_stop_is_external_and_native_stop_still_counts(self):
        posix = Mock(wraps=os, environ=os.environ)
        posix.name = 'posix'
        with (patch.object(owner_stop, 'os', posix), patch.object(owner_resume, 'os', posix)):
            self.assertEqual(owner_stop.client_file(), self.tree/'owner-stop.json')
            write(owner_stop.seed_file(), {'via':'prior desktop'})
            self.assertTrue(owner_stop.stopped())
            owner_stop.latch_client('window')
            self.assertTrue((self.tree/'owner-stop.json').exists())
            self.assertFalse((self.state/'owner-stop.json').exists())
            write(self.state/'owner-stop.json', {'via':'legacy'})
            owner_resume.clear()
            self.assertFalse(owner_stop.stopped())

    def test_windows_runner_panic_needs_no_adjacent_native_installation(self):
        import emergency
        with (patch.object(emergency, 'WINDOWS', True),
              patch.dict(os.environ, HELENE_BROKER_DISABLED='1', HELENE_SUPERVISOR='python-owner'),
              patch.object(emergency.owner_stop, 'latch_client') as latch,
              patch.object(emergency.owner_stop, 'stopped', return_value=True),
              patch.object(emergency, 'installation') as lookup):
            result = emergency.request(self.peer, via='telegram')
            self.assertEqual(result['scope'], 'client')
            latch.assert_called_once()
            lookup.assert_not_called()


if __name__ == '__main__':
    unittest.main()
