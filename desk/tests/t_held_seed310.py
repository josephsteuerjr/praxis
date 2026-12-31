"""Private archive adoption and retry, with no network or real owner processes."""
import os
from contextlib import nullcontext
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import python_app
import t_seed_transition as fixture
from localharness import agents, app_migration, clean_startup as startup, clean_update as clean
from localharness import first_start, migration_lifecycle, owner_stop, session_host, window_preferences
from localharness.package_notice import read, write
from localharness.python_controller import Controller


class HeldSeed(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        self.f = fixture.SeedTransition()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def hold_main(self):
        f = self.f
        marker = 'a'*24
        agents.set_enabled(f.old, 'dawn', False)
        agents.set_default(f.old, 'main')
        write(f.old/'helene.json', dict(read(f.old/'helene.json'), mode='local', return_pending=marker))
        receipt = f.data/'memory/.state/server-transfer.json'
        write(receipt, dict(id=marker, phase='server-stopped', returned={'id':'here'}))
        self.assertFalse(owner_stop.stopped())
        return receipt

    def test_return_without_stop_adopts_only_rendered_control_window(self):
        f = self.f
        receipt = self.hold_main()
        original = read(receipt)
        write(f.root/'app/static/index.html', {})
        host = Mock()
        host.channel.side_effect = lambda: Controller(f.root, Mock()).channel()
        def ready(*, timeout, window):
            self.assertTrue(window)
            return {'control_only':True}
        host.readiness.side_effect = ready
        def render(app):
            self.assertTrue(app.channel['control_only'])
            self.assertEqual(app.channel['agent_id'], 'main')
            with self.assertRaises(RuntimeError):python_app.migration_proof(host, f.root)
            write(receipt, dict(original, returned={'id':'replaced'}))
            with self.assertRaises(ValueError):app.confirm_ui()
            self.assertEqual(read(f.root/'migration-ready.json')['state'], 'pending')
            write(receipt, original)
            config = f.root/'helene.json'
            saved = config.read_bytes()
            write(config, dict(read(config), lang='fr'))
            with self.assertRaises(ValueError):app.confirm_ui()
            write(config, {k:v for k,v in read(config).items() if k != 'lang'})
            self.assertEqual(config.read_bytes(), saved)
            app.channel['control_only'] = False
            with self.assertRaises(ValueError):app.confirm_ui()
            app.channel = host.channel()
            self.assertTrue(app.invoke('python_ready', {})['confirmed'])
            app.stopping.set()
        with patch.object(first_start.Places, 'current', return_value=Mock(data=f.data)), \
                patch.object(session_host, 'attach', return_value=host) as attach, \
                patch.object(python_app, '_LoopbackHTTPServer'), patch.object(python_app.Application, 'serve', render), \
                patch('localharness.portable_retirement.start'), patch('webbrowser.open'):
            self.assertEqual(python_app._main(['--root', str(f.root), '--browser']), 0)
        attach.assert_called_once()
        host.readiness.assert_called_once_with(timeout=30, window=True)
        note = read(f.root/'python-migration.json')
        self.assertEqual(note['state'], 'completed')
        proof = note['startup_proof']
        self.assertTrue(proof['control_only'])
        self.assertNotIn('runner_pid', proof)
        self.assertNotIn('channel_pid', proof)
        self.assertNotIn('stopped', proof)
        self.assertEqual(proof['pending_returns'], agents.update_roster(f.root)[1])
        self.assertEqual(read(receipt), original)
        self.assertEqual(read(f.root/'helene.json')['return_pending'], original['id'])
        self.assertTrue((f.root/f.ticket).is_file())
        self.assertTrue((f.old/'unknown.dat').is_file())
        self.assertFalse(f.latch.exists())
        self.assertIsNone(clean.start_retirement(f.root))

    def test_retiring_update_refuses_all_held_before_data_move(self):
        f = self.f
        self.hold_main()
        value = clean.prepare(f.old, f.root)
        with self.assertRaisesRegex(RuntimeError, 'No active profile'), startup.handoff(f.root):pass
        self.assertTrue((f.old/f.ticket).is_file())
        self.assertFalse((f.root/f.ticket).exists())
        self.assertFalse(first_start.receipt(f.root).exists())
        # Even with all data present the UI-only acknowledgement is forbidden.
        Path(value['note']['data_paths'][1]).mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'Only a private adoption'):
            app_migration.confirm_started(f.root, value['note']['id'], proof={'control_only':True,'id':'main'})

    def test_archive_refreshes_after_old_exit(self):
        from localharness import python_archive_update
        f = self.f
        def stop(old):window_preferences.change(old, {'draft.main':'last archive draft'})
        with patch.object(migration_lifecycle, 'stop', side_effect=stop):
            python_archive_update.prepare(f.root, f.root, f.old, f.data, progress=lambda *args:None)
        self.assertEqual(window_preferences.storage(f.root), {'draft.main':'last archive draft'})
        with startup.handoff(f.root):pass
        self.assertTrue(read(f.root/'python-migration.json')['app_retirement'])

    def test_first_start_refreshes_after_old_exit_and_rejoins_legacy_receipt(self):
        f = self.f
        control = session_host.control_path(f.old)
        write(control, {'program':str(f.old)})
        def stop(*args):
            window_preferences.change(f.old, {'draft.main':'last first-start draft'})
            control.unlink()
        backend = SimpleNamespace(exclusive=lambda target:nullcontext(), stop=stop, assert_quiet=lambda *args:None)
        result = first_start.prepare(f.root, places=SimpleNamespace(data=f.data), backend=backend)
        self.assertTrue(result['clean_switch'])
        self.assertEqual(window_preferences.storage(f.root), {'draft.main':'last first-start draft'})
        self.assertTrue(read(f.root/'python-migration.json')['app_retirement'])
        witness = read(first_start.receipt(f.root))
        witness.pop('clean_handoff');witness.pop('clean_pins')
        write(first_start.receipt(f.root), witness)
        with patch.object(startup, '_refresh_settings', side_effect=AssertionError('replayed')), startup.handoff(f.root):pass

    def test_pre_move_rejoin_refreshes_again_and_retains_initial_preimage(self):
        f = self.f
        args, value = f.update()
        preimage = (args.new/'window-preferences.json').read_bytes()
        value = startup._refresh_settings(args.old, args.new, value)
        self.assertFalse(startup._relocation_snapshot(args.old, args.new, value))
        window_preferences.change(args.old, {'draft.main':'newer'})
        window_preferences.change(args.new, {'draft.main':'incoming edit'})
        incoming_edit = (args.new/'window-preferences.json').read_bytes()
        peer = args.old/f.peer/'helene.json'
        write(peer, dict(read(peer), lang='fr'))
        with startup.handoff(args.new):pass
        self.assertEqual(window_preferences.storage(args.new), {'draft.main':'newer'})
        self.assertEqual(read(args.new/f.peer/'helene.json')['lang'], 'fr')
        retained = args.new/'.helene/clean-settings'/value['note']['id']/'incoming/window-preferences.json'
        self.assertEqual(retained.read_bytes(), preimage)
        retries = retained.parents[1]/'retries'
        self.assertIn(incoming_edit, [p.read_bytes() for p in retries.glob('*/window-preferences.json')])

    def test_drift_after_move_refuses_replay_and_retirement(self):
        f = self.f
        args, value = f.update()
        with startup.handoff(args.new):pass
        window_preferences.change(args.new, {'draft.main':'new owner'})
        window_preferences.change(args.old, {'draft.main':'changed old'})
        with self.assertRaisesRegex(ValueError, 'settings changed'), startup.handoff(args.new):pass
        note = f.confirm(args.new, value)
        with self.assertRaisesRegex(ValueError, 'settings changed'), patch.object(migration_lifecycle, 'cleanup_installation', side_effect=AssertionError()):
            clean.finish(args.old, args.new, note)
        self.assertEqual(window_preferences.storage(args.new), {'draft.main':'new owner'})
        self.assertEqual(window_preferences.storage(args.old), {'draft.main':'changed old'})
