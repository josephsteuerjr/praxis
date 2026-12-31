"""Start a disposable profile only up to the session boundary. No native UI or agent."""
from contextlib import contextmanager, nullcontext
from io import BytesIO
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).parent)]
import first_start_window
import python_app
import t_first_start_400 as fixture
import t_legacy_desktop as legacy
import t_portable_update_bridge as update
import windows_start
from localharness import desktop_layout, desktop_status as status, portable_seed, ui_language
from localharness.python_controller import Controller


class Presentation(unittest.TestCase):
    def setUp(self):
        self.frames = []
        self.closed = 0
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('HELENE_FIRST_WINDOW_VISIBLE', None)
        self.enterContext(patch.object(status, '_wizard_owns', False))
        self.enterContext(patch.object(ui_language, 'system_tags', return_value=('ru',)))
        for backend in ('_windows', '_posix'):
            self.enterContext(patch.object(status, backend, self.presenter))
        self.addCleanup(status.close)

    @contextmanager
    def presenter(self, title, detail, *, startup=False):
        self.assertTrue(startup, 'must reuse, not nest the preparation window')
        self.assertFalse(self.frames, 'second bootstrap must not reopen the presenter')
        self.frames.append((title, detail))
        try:
            yield lambda *frame:self.frames.append(frame)
        finally:
            self.closed += 1

    def profile(self):
        f = fixture.DesktopSetup('test_windows_birth_and_switch')
        f.setUp()
        self.addCleanup(f.doCleanups)
        return f

    def test_windows_existing_agent_and_real_runpy_reentry_boundary(self):
        f = self.profile()
        fixture.put(f.data/'memory/.control/profile-identity.json', dict(id='agent',agent_name='Known'))
        fixture.put(f.config, dict(tree=str(f.data),setup_complete=True,model=dict(model='fixture'),lang='fr'))
        argv = ['--root', str(f.program)]
        with patch.object(windows_start, '__name__', '__main__'), \
             patch.object(windows_start, 'ordinary', return_value=19), \
             patch.object(first_start_window, 'main', side_effect=AssertionError('unexpected wizard')):
            self.assertEqual(windows_start.main(argv, places=f.places), 19)
            with patch.object(python_app, '__name__', '__main__'):
                self.assertIsNone(python_app.seed_before_imports(argv))
            host = MagicMock()
            host.current = Controller(f.program, None).current
            host.channel.return_value = {'needs_local_setup':False}
            with patch('localharness.bootstrap_ready.attach'), patch('localharness.linux_desktop.configure'), \
                 patch('localharness.portable_start.initialize'), \
                 patch('localharness.program_state.tidy_program'), \
                 patch('localharness.clean_startup.handoff', return_value=nullcontext(False)), \
                 patch('localharness.owner_stop.stopped', return_value=False), \
                 patch('localharness.session_host.attach', return_value=host), \
                 patch.object(python_app, 'Application') as application:
                application.return_value.serve.side_effect = InterruptedError('before serve')
                fixture.put(f.program/'app/static/index.html', b'fixture')
                with self.assertRaisesRegex(InterruptedError,'before serve'):
                    python_app._main(argv)
        ru, fr = ui_language._catalog('ru'), ui_language._catalog('fr')
        self.assertEqual(self.frames[0][0], ru['native.desktop.checking'])
        self.assertIn((fr['native.desktop.memory'], fr['native.desktop.checked']), self.frames)
        self.assertEqual(self.frames[-1], (fr['native.progress.9f67948724'],
            fr['native.desktop.checked']+'\n'+fr['native.desktop.connected']))
        self.assertEqual(self.closed, 0)
        app = MagicMock()
        shown = app.window.events.shown
        with patch.object(python_app, 'guard_maximized_move'), patch.object(sys, 'platform', 'linux'):
            python_app.bind_window_state(app)
            shown.__iadd__.call_args.args[0]()
        self.assertEqual(self.closed, 1)

    def test_fast_recovery_keeps_history_in_first_poll_and_blank_profile_does_not_claim_memory(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                f = self.profile()
                if existing:
                    fixture.put(f.data/'memory/llm.json', dict(roles=dict(voice=dict(model='fixture',framework='openai'))))
                self.frames.clear()
                portable_seed.bootstrap(f.program, [], interactive=True)
                with patch.object(python_app.Application,'__init__',return_value=None):
                    wizard = first_start_window.FirstStartWindow(f.program, f.places)
                    wizard.root = f.program
                status.close()
                wizard.prepare()
                state = wizard.invoke('first_status', {})
                self.assertEqual(state['stage'], 'ready' if existing else 'create', state)
                self.assertEqual(state['steps'], ['native.desktop.checked'] + (['native.desktop.connected'] if existing else []))

    def test_explicit_connect_only_reports_local_memory_for_configured_local_profile(self):
        f = self.profile()
        flow = MagicMock()
        flow.connect.return_value = f.places
        with patch.object(python_app.Application,'__init__',return_value=None), \
             patch('localharness.owner_stop.stopped', return_value=False), \
             patch('localharness.standalone_relay.ensure_configured') as relay:
            wizard = first_start_window.FirstStartWindow(f.program, f.places, flow=flow)
            wizard.root = f.program
            flow.configured.return_value = False
            with self.assertRaises(ValueError):
                wizard.invoke('first_connect', {'path':str(f.data)})
            relay.assert_not_called()
            self.assertNotIn('native.desktop.connected', wizard.status()['steps'])
            flow.configured.return_value = True
            flow.ensure_config.return_value = {'mode':'remote'}
            wizard.invoke('first_connect', {'path':str(f.data)})
            self.assertEqual(wizard.status()['steps'], ['native.desktop.configured'])

    def test_cleanup_reached_but_not_announced_as_complete_before_retirement(self):
        f = legacy.Import('test_real_bootstrap_retries_from_visible_folder_after_interruption')
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.install()
        with patch.object(desktop_layout, 'home', return_value=f.home):
            with patch.object(legacy.migration, '_retire', side_effect=InterruptedError()), self.assertRaises(InterruptedError):
                portable_seed.bootstrap(f.new, [], interactive=True)
            self.assertTrue(f.legacy.is_dir())
            self.assertEqual(self.frames[-1][0], ui_language._catalog('ru')['native.desktop.cleanup'])
            self.assertEqual(status.steps(), ['native.desktop.checked'])
            status.close()
            self.frames.clear()
            portable_seed.bootstrap(f.new, [], interactive=True)
            self.assertFalse(f.legacy.exists())
            self.assertEqual(status.steps(), ['native.desktop.checked', 'native.desktop.cleaned'])

    def test_bridge_presents_actual_retirement_and_closes_before_start(self):
        show = status.show
        f = update.Bridge('test_clean_handoff_and_visible_proof')
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.prepare()
        f.args.browser = False
        f.publish()
        def start(*args):
            self.assertEqual(self.closed, 1)
            self.assertFalse(f.private.exists())
            return 0
        with patch.object(status, 'show', show), patch.object(update.bridge, '_start', side_effect=start):
            self.assertEqual(f.resume(), 0)
        ru = ui_language._catalog('ru')
        self.assertIn(ru['native.desktop.cleanup'], [title for title, _ in self.frames])
        self.assertIn(ru['native.desktop.cleaned'], self.frames[-1][1])

    def test_no_memory_claim_for_remote_roster(self):
        f = self.profile()
        fixture.put(f.config, dict(tree=str(f.data), mode='remote', setup_complete=True))
        portable_seed.bootstrap(f.program, [], interactive=True)
        status.connecting(Controller(f.program, None))
        status.opening({'local_agent':False}, True)
        self.assertEqual(status.steps(), ['native.desktop.checked', 'native.desktop.configured'])

    def test_selected_remote_or_pending_return_does_not_inherit_local_primary_caption(self):
        f = self.profile()
        fixture.put(f.config, dict(tree=str(f.data), mode='local', setup_complete=True))
        fixture.put(f.folder/'agent-default.json', {'id':'peer'})
        for selected, cfg, channel in [('', {'mode':'remote'}, {'local_agent':False}),
                                      ('peer', {'mode':'remote'}, {'local_agent':False}),
                                      ('peer', {'mode':'local','return_pending':'hold'}, {'local_agent':True,'control_only':True})]:
            fixture.put(f.folder/'agents/peer/helene.json', cfg)
            self.frames.clear()
            status.begin(['--agent',selected] if selected else [])
            status.checked(f.program, True)
            host = Controller(f.program, None, agent=selected)
            self.assertEqual(host.selected, 'peer')
            status.connecting(host)
            status.opening(channel, True)
            self.assertNotIn(ui_language.text('native.desktop.memory','ru'), [title for title, _ in self.frames])
            self.assertEqual(status.steps(), ['native.desktop.checked', 'native.desktop.configured'])
            status.close()

    def test_bad_catalog_during_retirement_does_not_change_control_flow(self):
        status.begin([])
        with patch.object(ui_language, 'text', side_effect=KeyError('damaged translation')), \
             patch.object(status, '_console') as diagnostic:
            status.cleanup()
            status.cleaned()
        self.assertEqual(diagnostic.call_count, 2)
        self.assertEqual(status.steps(), ['native.desktop.checked', 'native.desktop.cleaned'])

    def test_no_presentation_for_control_paths_or_already_visible_wizard(self):
        for args in (['--panic'], ['--prepare-only'], ['--session-job=job'], ['--migration','id'],
                     ['--launch-intent','automatic'], ['--launch-intent=automatic'], ['--browser']):
            status.begin(args)
            self.assertEqual(self.frames, [])
        os.environ['HELENE_FIRST_WINDOW_VISIBLE'] = '1'
        status.begin([])
        status.begin([])
        self.assertNotIn('HELENE_FIRST_WINDOW_VISIBLE', os.environ)
        self.assertEqual(self.frames, [])


class PosixStatus(unittest.TestCase):
    def test_qt_and_cocoa_show_rapid_updates_and_exit_on_eof(self):
        widgets, cocoa = MagicMock(), MagicMock()
        modules = {'PySide6':MagicMock(), 'PySide6.QtCore':MagicMock(), 'PySide6.QtWidgets':widgets,
                   'Cocoa':cocoa, 'objc':MagicMock()}
        for render in (status._qt, status._cocoa):
            with patch.dict(sys.modules, modules), patch.dict(os.environ), patch.object(os, 'write'), \
                 patch.object(sys, 'stdin') as stdin, patch.object(status.select, 'select', return_value=([0],[],[])):
                stdin.buffer.raw = BytesIO('["memory","checked"]\n["open","checked\\nconnected"]\n'.encode())
                render('initial', 'automatic', True)
        widgets.QLabel.return_value.setText.assert_called_with('checked\nconnected')
        cocoa.NSTextField.wrappingLabelWithString_.return_value.setStringValue_.assert_called_with('checked\nconnected')


if __name__ == '__main__':
    unittest.main()
