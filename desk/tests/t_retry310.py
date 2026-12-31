"""Interrupted clean-folder cutovers and private first launches; synthetic homes only."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import t_attic310 as attic
import t_clean_switch_0511 as update_fixture
import t_seed_transition as seed_fixture
from localharness import clean_startup as startup, clean_update as clean, first_start
from localharness import portable_profile, python_source_updater, session_exit, window_preferences
from localharness.package_notice import read, write


class RetirementRetry(unittest.TestCase):
    def setUp(self):
        self.f = update_fixture.CleanSwitch()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.old, self.new = self.f.old, self.f.new
        self.cursor = self.new/'python-migration.json'
        window_preferences.change(self.old, {'draft.main': 'copied'})

    def launch(self, *, refresh=True):
        value = self.f.prepare()
        if refresh:
            value = startup._refresh_settings(self.old, self.new, value)
        clean.relocate(self.old, self.new, value)
        return self.f.acknowledge(value)

    def test_interrupted_after_archive_publication_keeps_later_draft(self):
        note = self.launch()
        attic.archive(self.old/'agents-attic')
        with self.assertRaises(InterruptedError):
            clean.finish(self.old, self.new, note, stopped=lambda: bool(read(self.cursor).get('retained_attics')))
        self.assertEqual(read(self.cursor)['state'], 'retiring_old')
        window_preferences.change(self.old, {'draft.main': 'late old draft'})
        window_preferences.change(self.new, {'draft.main': 'new draft'})
        with self.assertRaisesRegex(ValueError, 'settings changed'):
            clean.finish(self.old, self.new, read(self.cursor))
        self.assertEqual(window_preferences.storage(self.old)['draft.main'], 'late old draft')
        self.assertEqual(window_preferences.storage(self.new)['draft.main'], 'new draft')

    def test_late_draft_in_same_attempt_prevents_deletion(self):
        note = self.launch()
        def save_late(*args):
            window_preferences.change(self.old, {'draft.main': 'closing'})
            return {}
        with patch.object(clean, 'preserve_attics', side_effect=save_late), self.assertRaisesRegex(ValueError, 'settings changed'):
            clean.finish(self.old, self.new, note)
        self.assertEqual(window_preferences.storage(self.old)['draft.main'], 'closing')

    def test_partial_cleanup_accepts_missing_but_not_edited_survivors(self):
        note = self.launch()
        prefs = self.old/'window-preferences.json'
        before = prefs.read_bytes()
        def partial(*args, **kwargs):
            (self.old/'helene.json').unlink()
            raise OSError('partial deletion')
        with patch.object(clean.shutil, 'rmtree', side_effect=partial), self.assertRaisesRegex(OSError, 'partial deletion'):
            clean.finish(self.old, self.new, note)
        write(self.cursor, dict(read(self.cursor), state='retirement_incomplete'))
        window_preferences.change(self.old, {'draft.main': 'later'})
        with self.assertRaisesRegex(ValueError, 'settings changed'):
            clean.finish(self.old, self.new, read(self.cursor))
        prefs.write_bytes(before)
        clean.finish(self.old, self.new, read(self.cursor))
        self.assertFalse(self.old.exists())

    def test_without_source_receipt_preserve_old_bytes_outside_both_programs(self):
        note = self.launch(refresh=False)
        window_preferences.change(self.old, {'draft.main': 'unseen by old helper'})
        previous = (self.old/'window-preferences.json').read_bytes()
        clean.finish(self.old, self.new, note)
        self.assertFalse(self.old.exists())
        saved = Path(read(self.cursor)['retained_settings']['window-preferences.json'])
        self.assertTrue(saved.is_relative_to(self.f.base))
        self.assertFalse(saved.is_relative_to(self.new) or saved.is_relative_to(self.old))
        self.assertEqual(saved.read_bytes(), previous)
        self.assertEqual(window_preferences.storage(self.new)['draft.main'], 'copied')

    def test_legacy_journal_cannot_retire_on_failed_private_copy(self):
        note = self.launch()
        journal = self.new/'.helene/clean-settings'/note['id']/'refresh.json'
        previous = read(journal)
        previous.pop('source')  # Legacy journal recorded incoming preimages only.
        write(journal, previous)
        window_preferences.change(self.old, {'draft.main': 'late'})
        with patch('localharness.private_files.write_private', side_effect=OSError('full')), self.assertRaisesRegex(OSError, 'full'):
            clean.finish(self.old, self.new, note)
        self.assertEqual(window_preferences.storage(self.old)['draft.main'], 'late')
        result = clean.finish(self.old, self.new, read(self.cursor))
        self.assertEqual(read(result['retained_settings']['window-preferences.json'])['draft.main'], 'late')
        self.assertFalse(self.old.exists())

    def legacy_moves(self):
        config = read(self.old/'helene.json')
        config['voice']['tts_reference'] = 'reference.wav'
        write(self.old/'helene.json', config)
        (self.old/'reference.wav').write_bytes(b'reference')
        (self.old/'.webview').mkdir()
        (self.old/'backups').mkdir()
        (self.old/'backups/owner.zip').write_bytes(b'backup')
        value = self.f.prepare()
        # 3.9 selected implicit backups at the very end, after voice and .webview.
        order = ['reference.wav', '.webview', 'backups']
        value['moves'].sort(key=lambda row: order.index(Path(row['source']).name))
        self.assertEqual([Path(row['source']).name for row in value['moves']], order)
        config = read(self.new/'helene.json')
        config.pop('backup', None)
        write(self.new/'helene.json', config)
        write(python_source_updater.prepared_install_path(self.new), value)
        return value

    def test_refresh_keeps_39_order_and_binds_implicit_backup(self):
        previous = self.legacy_moves()
        value = startup._refresh_settings(self.old, self.new, previous)
        clean.relocate(self.old, self.new, value)
        witness = read(first_start.receipt(self.new))
        self.assertEqual(witness['clean_handoff'], clean.relocation_binding(previous))
        config = read(self.new/'helene.json')
        self.assertEqual(Path(config['voice']['tts_reference']).read_bytes(), b'reference')
        self.assertEqual((Path(config['backup']['dir'])/'owner.zip').read_bytes(), b'backup')

    def test_refresh_rejects_duplicate_move(self):
        previous = self.legacy_moves()
        previous['moves'].append(previous['moves'][0])
        write(python_source_updater.prepared_install_path(self.new), previous)
        with self.assertRaisesRegex(ValueError, 'Retained data binding changed'):
            startup._refresh_settings(self.old, self.new, previous)
        self.assertTrue((self.old/'reference.wav').exists())


class SeedRetry(unittest.TestCase):
    def setUp(self):
        f = self.f = seed_fixture.SeedTransition()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.value = startup.pending(f.root)
        with startup.handoff(f.root):
            portable_profile.bind_program(f.root)
        window_preferences.change(f.root, {'draft.main': 'private draft'})
        self.exit('first')

    def exit(self, generation):
        session_exit.record(self.f.root, {'program': str(self.f.root), 'tree': str(self.f.data), 'generation': generation})

    def test_only_manual_restart_can_rejoin_the_exited_seed_before_ack(self):
        f = self.f
        with self.assertRaises(startup.Deferred), startup.handoff(f.root, automatic=True):pass
        self.assertTrue(session_exit.requested(f.root))
        write(f.latch, {'id': 'do not resume'})
        with startup.handoff(f.root, automatic=False):
            portable_profile.bind_program(f.root)
            # Host.run consumes only NEW's Exit on a manual launch.
            session_exit.clear_for_manual_start(f.root)
        self.assertEqual(f.confirm(f.root, self.value)['state'], 'completed')
        self.assertFalse(session_exit.requested(f.root))
        self.assertTrue(session_exit.requested(f.old))
        self.assertEqual(read(f.latch), {'id': 'do not resume'})
        self.assertEqual(window_preferences.storage(f.root), {'draft.main': 'private draft'})

    def test_exit_during_launch_custody_is_not_the_previous_request(self):
        original = startup._quiet
        def exit_while_waiting(*args):
            original(*args)
            self.exit('newer')
        with patch.object(startup, '_quiet', side_effect=exit_while_waiting), self.assertRaises(startup.Deferred), startup.handoff(self.f.root):pass
        self.assertEqual(read(session_exit.path(self.f.root))['generation'], 'newer')

    def test_profile_only_exit_with_no_stop_allows_manual_not_automatic(self):
        f = self.f
        session_exit.clear_for_manual_start(f.old)
        session_exit.path(f.root).unlink()
        self.assertTrue(session_exit.requested(f.root))
        with self.assertRaises(startup.Deferred), startup.handoff(f.root, automatic=True):pass
        with startup.handoff(f.root):
            portable_profile.bind_program(f.root)
            self.assertTrue(session_exit.requested(f.root))
            session_exit.clear_for_manual_start(f.root)
        self.assertEqual(f.confirm(f.root, self.value)['state'], 'completed')
        self.assertFalse(f.latch.exists())
