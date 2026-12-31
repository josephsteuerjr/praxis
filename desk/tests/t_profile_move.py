"""Committed overlay relaunch and clean handoff, synthetic desktop folders only."""
from contextlib import closing
import errno
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import (agents, clean_update, first_start, life_storage,
                          migration_lifecycle, portable_profile, profile_move)
from localharness.package_notice import read, write


class ProfileMove(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base/'Hélène — программа'
        self.main = self.base/'customer'/'Helene'/'data'
        self.peer = self.root/'agents/luna/data'
        self.config = self.peer.parent/'helene.json'
        self.ticket = self.config.with_name('kit-birth.json')
        self.enterContext(patch.object(portable_profile, 'default_data', return_value=self.main))
        self.program(self.root)
        self.main.mkdir(parents=True)
        write(self.root/'helene.json', {'tree':str(self.main), 'code':'tree'})
        write(self.config, {'tree':'data', 'code':'../../tree', 'backup':{'dir':'data/backups'},
                            'voice':{'tts_reference':str(self.peer/'voice.wav')}})
        write(self.ticket, {'tree':str(self.peer), 'source':'agents.create', 'schema':1, 'state':'complete'})
        write(self.peer/'memory/.control/profile-identity.json', {'id':'luna'})
        write(self.peer/'memory/.control/desk_inbox/next.json', {'pending':True})
        write(self.peer/'backups/saved.json', {'saved':True})
        (self.peer/'voice.wav').write_bytes(b'voice')
        self.active(self.peer)

    def program(self, root):
        write(root/'python-app.json', {'format':'helene-python-app.v1', 'version':'3.9.1'})
        (root/'app/localharness').mkdir(parents=True)
        (root/'app/localharness/life_storage.py').touch()
        (root/'tree').mkdir()
        (root/'tree/forks_service.py').touch()
        (root/'tree/forks_runtime.py').write_bytes(b'VERSION=11\nPORTABLE_LIFE=1\n')

    def active(self, tree):
        state = tree/'memory/.state'
        epoch = 'a' * 32
        (state/'epoch'/('sql-'+epoch)).mkdir(parents=True)
        (state/'forks.mode').write_bytes(b'active\n')
        (state/'forks.epoch').write_bytes((epoch+'\n').encode())
        (state/'forks.archive-only.json').write_bytes(b'{}\n')
        with closing(sqlite3.connect(state/'forks2.sqlite3')) as db:
            db.execute('PRAGMA user_version=11')
            db.execute('CREATE TABLE control(id PRIMARY KEY, root, incarnation, status)')
            db.execute('INSERT INTO control VALUES(1,?,?,?)', (str(tree/'memory'),epoch,'ready'))
            db.commit()

    def moved(self):
        profile = portable_profile.bind_program(self.root)
        target = agents.find(self.root, 'luna').tree
        self.assertTrue(target.is_relative_to(portable_profile.peer_root()))
        self.assertFalse(target.is_relative_to(self.main))
        self.assertEqual(profile['profiles']['agents/luna/helene.json'], {'id':'luna','path':str(target)})
        self.assertNotIn('moving', read(self.root/'portable-program.json'))
        self.assertFalse(self.peer.exists())
        self.assertEqual(read(self.ticket)['tree'], str(target))
        self.assertEqual(read(self.ticket)['state'], 'complete')
        self.assertEqual(read(target/'memory/.control/desk_inbox/next.json'), {'pending':True})
        self.assertEqual(read(Path(read(self.config)['backup']['dir'])/'saved.json'), {'saved':True})
        self.assertEqual(Path(read(self.config)['voice']['tts_reference']).read_bytes(), b'voice')
        life_storage.check_transition(target, target, self.root, self.root/'tree')
        self.assertEqual(portable_profile.bind_program(self.root), profile)
        return target

    def test_preserve_trial_retains_old_home_then_committed_bind_detaches_it_once(self):
        receipt = self.root/'python-migration.json'
        note = {'source_policy':'preserve', 'state':'new_app_started', 'startup_proof':{'pid':1}}
        write(receipt, note)
        profile = portable_profile.bind_program(self.root)
        self.assertEqual(profile['profiles']['agents/luna/helene.json']['path'], str(self.peer))
        inode = self.peer.stat().st_ino
        write(receipt, dict(note, state='completed'))
        target = self.moved()
        self.assertEqual(inode, target.stat().st_ino)
        places = first_start.Places(self.base/'customer', (), (), self.base/'downloads')
        profiles = first_start.configurations([self.root], places)
        self.assertEqual(len(profiles), 2)
        self.assertEqual(first_start.data_sources([], profiles, places), [self.main])

    def test_interruption_after_move_recovers_binding_without_rebirth(self):
        with patch.object(profile_move, '_write', side_effect=OSError('synthetic settings interruption')), self.assertRaisesRegex(OSError, 'settings interruption'):
            portable_profile.bind_program(self.root)
        self.assertFalse(self.peer.exists())
        expected = read(self.root/'portable-program.json')['moving']['target']
        self.assertEqual(str(self.moved()), expected)

    def test_different_volume_keeps_empty_epoch(self):
        original = profile_move.Path.rename
        def cross(path, target):
            if path == self.peer or path.is_relative_to(self.peer):
                raise OSError(errno.EXDEV, 'synthetic volume boundary')
            return original(path, target)
        with patch.object(profile_move.Path, 'rename', cross):
            self.moved()

    def test_live_or_uncertain_previous_owner_defers_the_move(self):
        with patch.object(migration_lifecycle, 'owner_lease_available', return_value=False):
            portable_profile.bind_program(self.root)
        self.assertTrue(self.peer.exists())
        lock = self.peer/'memory/.state/harness.lock'
        lock.touch()
        portable_profile.bind_program(self.root)
        self.assertTrue(self.peer.exists())
        lock.unlink()
        self.moved()

    def test_existing_primary_never_uses_another_profile(self):
        write(self.root/'helene.json', {'tree':'data','code':'tree'})
        write(self.main/'memory/.control/profile-identity.json', {'id':'other'})
        write(self.root/'data/memory/.control/profile-identity.json', {'id':'mine'})
        portable_profile.bind_program(self.root)
        selected = agents.find(self.root,'main').tree
        self.assertFalse(selected.is_relative_to(self.root))
        self.assertNotEqual(selected,self.main)
        self.assertEqual(read(selected/'memory/.control/profile-identity.json')['id'],'mine')
        self.assertEqual(read(self.main/'memory/.control/profile-identity.json')['id'],'other')

    def test_dead_runner_heartbeat_does_not_defer_every_launch(self):
        import platform, subprocess
        child = subprocess.Popen([sys.executable, '-I', '-c', 'pass'])
        self.assertEqual(child.wait(timeout=30), 0)
        for home in (self.main, self.peer):
            write(home/'memory/.state/harness.lock', dict(pid=child.pid, host=platform.node(), token='old'))
        self.assertEqual(read(self.moved()/'memory/.state/harness.lock')['pid'], child.pid)

    def test_different_epoch_prevents_any_move(self):
        (self.peer/'memory/.state/forks.epoch').write_bytes(b'b'*32)
        with self.assertRaises(RuntimeError):
            portable_profile.bind_program(self.root)
        self.assertTrue(self.peer.exists())
        self.assertEqual(read(self.config)['tree'],'data')
        self.assertFalse((self.root/'portable-program.json').exists())

    def test_clean_switch_rechecks_after_shutdown_and_can_restore_every_profile(self):
        incoming = self.base/'new'
        self.program(incoming)
        value = clean_update.prepare(self.root, incoming)
        target = agents.find(incoming, 'luna').tree
        self.assertEqual(agents.find(incoming,'main').tree,self.main)
        self.assertFalse(target.is_relative_to(incoming) or target.is_relative_to(self.root))
        self.assertFalse(target.exists())
        epoch = self.peer/'memory/.state/forks.epoch'
        with patch.object(migration_lifecycle, 'quiescent'):
            epoch.write_bytes(b'b'*32)
            with self.assertRaises(RuntimeError):
                clean_update.relocate(self.root, incoming, value)
            self.assertTrue(self.peer.exists())
            epoch.write_bytes(b'a'*32)
            clean_update.relocate(self.root, incoming, value)
        self.assertFalse(self.peer.exists())
        life_storage.check_transition(target, target, incoming, incoming/'tree')
        places = first_start.Places(self.base/'customer', (), (), self.base/'downloads')
        self.assertTrue(first_start.external_peer(target,'agents/luna/helene.json',places))
        self.assertFalse(first_start.external_peer(target,'agents/other/helene.json',places))
        clean_update.restore(value)
        self.assertTrue(self.peer.exists())
        self.assertFalse(target.exists())
        self.assertEqual(read(self.peer/'memory/.control/desk_inbox/next.json'), {'pending':True})

    def test_fresh_migration_cannot_seed_inside_program(self):
        import python_migrate
        for exact in (True,False):
            with self.assertRaisesRegex(ValueError,'separate'):
                python_migrate.fresh(self.root, self.root, self.root/'data', prepared=True, data_exact=exact, launch=False)
        self.assertFalse((self.root/'data').exists())

    def test_clean_switch_hands_off_unstarted_peer_once_and_restores_spent_receipt(self):
        peer = agents.create(self.root,'Dawn',soul={'kind':'text','text':'My private seed'})
        source = peer.config.with_name('kit-birth.json')
        skills = peer.config.parent/'skills-seed'
        skills.mkdir()
        (skills/'example.md').write_bytes(b'First skill')
        incoming = self.base/'replacement'
        self.program(incoming)
        value = clean_update.prepare(self.root,incoming)
        ticket = incoming/source.relative_to(self.root)
        self.assertTrue(source.exists())
        self.assertFalse(ticket.exists())
        with patch.object(migration_lifecycle, 'quiescent'):
            clean_update.relocate(self.root,incoming,value)
            clean_update.relocate(self.root,incoming,value)  # handoff receipt replay
        self.assertFalse(source.exists())
        self.assertEqual(read(ticket)['tree'], str(peer.tree))
        self.assertEqual(read(ticket)['state'],'prepared')
        self.assertEqual(ticket.with_name('soul-seed.md').read_bytes(),source.with_name('soul-seed.md').read_bytes())
        self.assertEqual((ticket.parent/'skills-seed/example.md').read_bytes(),b'First skill')
        write(ticket,dict(read(ticket),state='complete'))
        write(ticket.with_name('kit-birth.json.claim'),{'tree':str(peer.tree)})
        clean_update.restore(value)
        self.assertFalse(ticket.exists())
        self.assertTrue(source.with_name('kit-birth.json.claim').exists())
        self.assertEqual(read(source)['state'],'complete')

    def test_clean_switch_preserves_unstarted_390_peer(self):
        cfg = self.root/'agents/unborn/helene.json'
        write(cfg, {'tree':'data','code':'../../tree'})
        write(cfg.with_name('kit-birth.json'), dict(schema=1, source='agents.create', state='prepared', tree=str(cfg.parent/'data')))
        incoming = self.base/'new'
        self.program(incoming)
        value = clean_update.prepare(self.root,incoming)
        with patch.object(migration_lifecycle, 'quiescent'):
            clean_update.relocate(self.root,incoming,value)
        moved = incoming/cfg.relative_to(self.root)
        target = Path(read(moved)['tree'])
        self.assertTrue(target.is_dir())
        self.assertEqual(read(moved.with_name('kit-birth.json'))['tree'], str(target))
        clean_update.restore(value)
        self.assertEqual(read(cfg.with_name('kit-birth.json'))['tree'],str(cfg.parent/'data'))

    def test_clean_switch_keeps_implicit_backups_reachable(self):
        from localharness import essential_backup as backup
        folder = self.root/'backups'
        folder.mkdir()
        (folder/'old.zip').write_bytes(b'previous')
        incoming = self.base/'replacement'
        self.program(incoming)
        value = clean_update.prepare(self.root,incoming)
        with patch.object(migration_lifecycle, 'quiescent'):
            clean_update.relocate(self.root,incoming,value)
        self.assertEqual((backup.destination(incoming)/'old.zip').read_bytes(),b'previous')
        clean_update.restore(value)
        self.assertEqual((folder/'old.zip').read_bytes(),b'previous')

    def test_secondary_inherits_imported_sample_from_data(self):
        voice = self.main/'voice-references/example.wav'
        voice.parent.mkdir()
        voice.write_bytes(b'example')
        write(self.root/'helene.json', {'tree':str(self.main),'voice':{'tts_reference':'voice-references/example.wav'}})
        peer = agents.create(self.root,'Dawn')
        self.assertEqual(Path(read(peer.config)['voice']['tts_reference']), voice)

    def test_no_session_after_import_keeps_both_peers(self):
        from contextlib import nullcontext
        from unittest.mock import Mock
        self.moved()
        self.main.joinpath('soul').mkdir()
        (self.main/'soul/SOUL.md').write_bytes(b'proof')
        agents.create(self.root,'Dawn',soul={'kind':'text','text':'My private seed'})
        incoming = self.base/'replacement'
        self.program(incoming)
        for name in ('runtime/python.exe','app/python_app.py','app/deskapp.py','app/windows_start.py',
                     'app/resources/first-start.html','tree/agent.py','tree/llm.py'):
            path = incoming/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.touch()
        places = first_start.Places(self.base/'customer', (), (), self.base/'downloads')
        import zipfile
        archive = self.base/'Helene-3.9.1.zip'
        with zipfile.ZipFile(archive,'w') as bundle:
            bundle.writestr('Helene/helene.exe',b'fixture')
        write(first_start.receipt(self.root),dict(format=first_start.FORMAT,state='completed',
              data=str(self.main),completed_at='2026-12-30T12:00:00+00:00'))
        backend = Mock(exclusive=Mock(return_value=nullcontext()), assert_quiet=Mock(), registered=Mock(return_value=[]))
        with patch.object(migration_lifecycle, 'quiescent'):
            result = first_start.prepare(incoming,places=places,backend=backend)
        self.assertTrue(archive.exists())
        self.assertTrue(result['clean_switch'])
        self.assertTrue(agents.find(incoming,'luna').tree.is_dir())
        self.assertEqual(read(incoming/'agents/dawn/kit-birth.json')['state'],'prepared')
        self.assertEqual((incoming/'agents/dawn/soul-seed.md').read_bytes(), b'My private seed')

    def test_backup_default_is_external_and_previous_archives_are_not_recaptured(self):
        import zipfile
        from localharness import essential_backup as backup
        target = backup.destination(self.root)
        self.assertFalse(target.is_relative_to(self.main) or target.is_relative_to(self.root))
        backup.snapshot(self.root, target)
        second = backup.snapshot(self.root, target)
        with zipfile.ZipFile(second['path']) as saved:
            self.assertFalse(any(name.endswith(('.zip','.tmp')) for name in saved.namelist()))
            self.assertIn('agents/luna/data/memory/.control/desk_inbox/next.json',saved.namelist())
        self.assertEqual(len(backup.listing(self.root)['items']),2)
        write(self.root/'helene.json', {'tree':str(self.main),'code':'tree','backup':{'dir':'../private'}})
        self.assertEqual(backup.destination(self.root), self.base/'private')

    def test_preserve_default_backup_survives_without_moving_unrelated_zip(self):
        from localharness import essential_backup as backup
        folder = self.root/'backups'
        folder.mkdir()
        saved = folder/'20261229-235955-123456-manual.zip'
        saved.write_bytes(b'old')
        (folder/'personal.zip').write_bytes(b'unrelated')
        self.moved()
        self.assertEqual((backup.destination(self.root)/saved.name).read_bytes(), b'old')
        self.assertEqual((folder/'personal.zip').read_bytes(), b'unrelated')
