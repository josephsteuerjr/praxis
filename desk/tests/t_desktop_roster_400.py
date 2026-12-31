"""The extraction supplies code only. Disposable profiles test the actual writers."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import (agents, config_cli, desktop_layout, essential_backup,
                          portable_profile as profile, profile_move, profile_reconnect, session_host)
from localharness.package_notice import read, write


class DesktopRoster(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        user = self.base / 'customer'
        self.home = user / 'Helene'
        self.folder = self.home / 'desktop'
        self.tree = self.home / 'data'
        self.tree.mkdir(parents=True)
        self.config = self.folder / 'helene.json'
        self.marker = self.folder / 'portable-program.json'
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        self.enterContext(patch.object(Path, 'home', return_value=user))
        self.enterContext(patch.dict(os.environ, {'HOME': str(user), 'USERPROFILE': str(user),
            'LOCALAPPDATA': str(user / 'Local'), 'XDG_DATA_HOME': str(user / 'XDG')}))
        self.one, self.two = self.base / 'v.1', self.base / 'v.2'
        for program in (self.one, self.two):
            write(program / 'python-app.json', {'format':'helene-python-app.v1', 'delivery':'portable',
                  'desktop_profile':desktop_layout.FORMAT})
            doctor = program / 'app/resources/souls/doctor.md'
            doctor.parent.mkdir(parents=True)
            doctor.write_text('Doctor: ' + program.name)
        self.original = self.files(self.one)
        self.initial = {'tree':str(self.tree), 'mode':'local', 'model':{'model':'keep me'},
                        'setup_complete':True, 'code':'tree', 'app':'legacy.py'}
        write(self.config, self.initial)

    @staticmethod
    def files(program):
        return {p.relative_to(program):p.read_bytes() if p.is_file() else None for p in program.rglob('*')}

    def assert_program(self, config, program):
        value = read(config)
        self.assertEqual(value['code'], str(program / 'tree'))
        self.assertEqual(value['python'], str(program / agents.DEFAULT_PYTHON))
        self.assertEqual(value['app'], str(program / 'app/deskapp.py'))
        self.assertEqual(value['runner'], str(program / 'app/localharness/runner.py'))

    def test_select_downgrade_and_delete_program_preserve_all_agents(self):
        before = profile.bind_program(self.one)
        doctor = agents.create(self.one, 'Doctor', soul={'kind':'doctor'})
        self.assertEqual(doctor.config, self.folder / 'agents/doctor/helene.json')
        self.assertEqual(doctor.tree.parent.parent, self.home / 'agents')
        self.assertEqual(doctor.config.with_name('soul-seed.md').read_text(), 'Doctor: v.1')
        self.assert_program(doctor.config, self.one)
        agents.set_default(self.one, doctor.id)
        agents.set_enabled(self.one, doctor.id, False)
        self.assertEqual(read(self.folder / 'agent-default.json'), {'id':doctor.id})
        write(self.config, dict(read(self.config), relay={'enabled':True, 'executable':str(self.one/'relay-product/old')}))
        other = agents.create(self.one, 'Remote', brain_from_base=False)
        write(other.config, dict(read(other.config), mode='remote', key='fixture'))
        for program in (self.two, self.one):
            bound = profile.bind_program(program)
            self.assertEqual(bound['id'], before['id'])
            self.assertEqual(bound['profiles']['helene.json'], before['profiles']['helene.json'])
            self.assertEqual(set(bound['profiles']), {'helene.json', 'agents/doctor/helene.json'})
            self.assertEqual([a.id for a in agents.roster(program)], ['main', 'doctor', 'remote'])
            self.assertFalse(agents.find(program, doctor.id).enabled)
            for path in (self.config, doctor.config, other.config):
                self.assert_program(path, program)
        self.assertEqual(read(self.config)['relay'], {'enabled':True})
        self.assertEqual(read(self.config)['model'], self.initial['model'])
        self.assertEqual(self.files(self.one), self.original)
        shutil.rmtree(self.one)
        profile.bind_program(self.two)
        before = [path.stat().st_mtime_ns for path in (doctor.config, self.config, self.marker)]
        profile.bind_program(self.two)
        self.assertEqual(before, [path.stat().st_mtime_ns for path in (doctor.config, self.config, self.marker)])
        self.assert_program(doctor.config, self.two)
        attic = agents.remove_agent(self.two, doctor.id)
        self.assertEqual(attic.parent, self.home / 'agents/removed')
        self.assertEqual(read(attic / 'helene.json')['tree'], str(doctor.tree))
        self.assertFalse((self.folder / 'agent-default.json').exists())
        replacement = agents.create(self.two, 'Doctor')
        self.assertNotEqual(replacement.tree, doctor.tree)
        profile.bind_program(self.two)
        self.assertEqual(set(self.files(self.two)), set(self.original))

    def test_incomplete_setup_does_not_preempt_birth(self):
        write(self.config, dict(self.initial, setup_complete=False))
        self.assertEqual(profile.bind_program(self.one)['profiles'], {})
        self.assertFalse((self.tree / 'memory/.control/profile-identity.json').exists())
        self.assert_program(self.config, self.one)

    def test_interrupted_legacy_export_does_not_get_a_new_local_identity(self):
        profile.bind_program(self.one)
        peer = agents.create(self.one, 'Peer')
        receipt = peer.tree/'memory/.state/server-transfer.json'
        write(receipt, {'id':'a'*24,'phase':'ready'})
        profile.bind_program(self.two)
        identity = peer.tree/'memory/.control/profile-identity.json'
        self.assertFalse(identity.exists())
        write(receipt, {'id':'a'*24,'phase':'server-stopped'})
        profile.bind_program(self.two)
        self.assertFalse(identity.exists())  # recover_local still permits a late return
        write(receipt, {'id':'a'*24,'phase':'server-stopped','returned':{'id':'b'*16}})
        profile.bind_program(self.two)
        self.assertTrue(read(identity)['id'])

    def test_live_session_and_uncertain_writer_prevent_rebase(self):
        profile.bind_program(self.one)
        descriptor = self.tree / 'memory/.control/desktop-session.json'
        write(descriptor, {'format':session_host.FORMAT, 'tree':str(self.tree), 'program':str(self.one),
                          'extraction':session_host._extraction(self.one)})
        before = self.files(self.home)
        with patch.object(session_host, 'process_state', return_value='alive'):
            profile.bind_program(self.one)
            with self.assertRaises(RuntimeError):
                profile.bind_program(self.two)
        self.assertEqual(self.files(self.home), before)
        descriptor.unlink()
        write(self.tree / 'memory/.state/harness.lock', {'unconfirmed':True})
        with self.assertRaises(RuntimeError):
            profile.bind_program(self.two)
        self.assert_program(self.config, self.one)

    def test_settings_cannot_replace_the_runtime_or_move_data(self):
        profile.bind_program(self.one)
        peer = agents.create(self.one, 'Peer')
        with patch.object(desktop_layout, '__file__', str(self.one/'app/localharness/desktop_layout.py')):
            for path in (self.config, peer.config):
                edited = dict(read(path), code=str(self.two / 'tree'), python='old.exe')
                self.assertTrue(config_cli.save(path, json.dumps(edited), config_cli.mtime_ns(path))['ok'])
                self.assert_program(path, self.one)
                with self.assertRaisesRegex(ValueError, 'profile import'):
                    config_cli.save(path, json.dumps(dict(edited, tree=str(self.base/'elsewhere'))), None)
        self.assertEqual(self.files(self.one), self.original)

    def test_other_extraction_cannot_save_settings_over_selected_launch(self):
        profile.bind_program(self.one)
        with patch.object(desktop_layout, '__file__', str(self.two/'app/localharness/desktop_layout.py')):
            with self.assertRaisesRegex(ValueError, 'different launch'):
                config_cli.save(self.config, json.dumps(read(self.config)), None)
        self.assert_program(self.config, self.one)

    def test_reconnect_writes_external_config_and_selected_program(self):
        self.config.unlink()
        write(profile_reconnect.record(self.tree), {'format':profile_reconnect.FORMAT,
              'data':str(self.tree), 'old_program':str(self.one), 'config':self.initial})
        with patch.object(profile_reconnect.socket, 'socket') as socket:
            socket.return_value.__enter__.return_value.getsockname.return_value = ('127.0.0.1', 12345)
            self.assertTrue(profile_reconnect.restore(self.two, self.tree))
        self.assert_program(self.config, self.two)
        self.assertFalse((self.two / 'helene.json').exists())
        self.assertEqual(read(self.config)['model'], self.initial['model'])

    def test_legacy_posix_main_backup_separates_config_and_peers(self):
        write(self.config, dict(self.initial, tree=str(self.home)))
        profile.bind_program(self.one)
        peer = agents.create(self.one, 'Peer')
        write(self.home / 'memory/story.json', {'main':True})
        write(peer.tree / 'memory/story.json', {'peer':True})
        write(self.folder / 'private.json', {'never':'include'})
        dest = essential_backup.destination(self.one)
        self.assertEqual(dest, self.folder / 'backups')
        self.assertTrue(essential_backup.due(self.one))
        archive = essential_backup.snapshot(self.one, dest)
        self.assertFalse(essential_backup.due(self.one))
        with zipfile.ZipFile(archive['path']) as bundle:
            self.assertEqual(json.loads(bundle.read('data/memory/story.json')), {'main':True})
            self.assertEqual(json.loads(bundle.read('agents/peer/data/memory/story.json')), {'peer':True})
            self.assertIn('agents/peer/helene.json', bundle.namelist())
            self.assertIn('helene.json', bundle.namelist())
            self.assertFalse(any('private.json' in n or 'desktop/' in n or n.startswith('data/agents/')
                                 for n in bundle.namelist()))
        self.assertEqual(self.files(self.one), self.original)

    def old_peer(self, tree):
        config = self.folder / 'agents/peer/helene.json'
        write(config, {'tree':str(tree), 'backup':{'dir':str(tree.parent / 'backups')},
                       'voice':{'tts_reference':str(tree / 'sample.wav')}})
        write(config.with_name('kit-birth.json'), {'schema':1, 'state':'complete', 'tree':str(tree)})
        write(tree / 'memory/.control/profile-identity.json', {'id':'old-peer'})
        write(tree.parent / 'backups/old.json', {'data':'kept'})
        (tree / 'sample.wav').write_bytes(b'old voice')
        return config

    def test_interrupted_legacy_posix_peer_move_resumes(self):
        old = self.home.parent / 'Helene-agents/peer-000/data'
        config = self.old_peer(old)
        sibling = old.parent.parent / 'other/do-not-move.json'
        write(sibling, {'stay':True})
        with patch.object(profile_move, '_write', side_effect=OSError('power failure')):
            with self.assertRaisesRegex(OSError, 'power failure'):
                profile.bind_program(self.one)
        self.assertFalse(old.exists())
        self.assertEqual(read(self.marker)['moving']['name'], 'agents/peer/helene.json')
        result = profile.bind_program(self.two)
        tree = self.home / 'agents/peer-000/data'
        self.assertEqual(result['profiles']['agents/peer/helene.json'], {'id':'old-peer', 'path':str(tree)})
        self.assertNotIn('moving', read(self.marker))
        self.assertEqual(read(config)['tree'], str(tree))
        self.assertEqual(read(config.with_name('kit-birth.json'))['tree'], str(tree))
        self.assertEqual(Path(read(config)['voice']['tts_reference']).read_bytes(), b'old voice')
        self.assertEqual(read(Path(read(config)['backup']['dir']) / 'old.json'), {'data':'kept'})
        self.assertEqual(read(sibling), {'stay':True})
        self.assert_program(config, self.two)

    def test_retained_peer_moves_only_its_own_subfolder(self):
        nonce = 'a' * 32
        retained = self.home / ('retained-' + nonce)
        config = self.old_peer(retained / 'agents/peer/data')
        write(retained / 'data/memory/other.json', {'other':True})
        profile.bind_program(self.one)
        self.assertEqual(Path(read(config)['tree']), self.home / 'agents' / ('peer-' + nonce) / 'data')
        self.assertEqual(read(retained / 'data/memory/other.json'), {'other':True})

    def test_stable_vps_peer_keeps_its_launch_hold_and_archive(self):
        tree = self.home.parent / 'Helene-agents/peer-000/data'
        config = self.old_peer(tree)
        receipt = tree / 'memory/.state/server-transfer.json'
        archive = tree.parent / 'agent.zip'
        archive.write_bytes(b'local archive')
        write(receipt, {'phase':'installing', 'archive':str(archive)})
        with self.assertRaisesRegex(RuntimeError, 'transfer'):
            profile_move.check_peer_move(self.one, self.folder, tree)
        write(receipt, {'phase':'ready', 'archive':str(archive), 'id':'a' * 24})
        profile.bind_program(self.one)
        new = Path(read(config)['tree'])
        transferred = read(new / receipt.relative_to(tree))
        self.assertEqual(transferred['phase'], 'ready')
        self.assertEqual(Path(transferred['archive']).read_bytes(), b'local archive')

    def test_foreign_data_or_occupied_destination_never_adopted(self):
        external = self.base / 'not-a-profile'
        external.mkdir()
        write(self.config, dict(self.initial, tree=str(external)))
        with self.assertRaisesRegex(ValueError, 'Import'):
            profile.bind_program(self.one)
        self.assertEqual(list(external.iterdir()), [])
        write(self.config, self.initial)
        old = self.home.parent / 'Helene-agents/peer-000/data'
        self.old_peer(old)
        (self.home / 'agents/peer-000/data').mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            profile.bind_program(self.one)
        self.assertEqual((old / 'sample.wav').read_bytes(), b'old voice')
        self.assertFalse(self.marker.exists())

    def test_reconnected_primary_and_peer_keep_switched_identity(self):
        for side in ('returns','imports'):
            tree = self.folder / side / 'fixture/roots/data'
            tree.mkdir(parents=True)
            write(self.folder / 'agents' / side / 'helene.json', {'tree':str(tree)})
        write(self.config, dict(self.initial, tree=str(self.home)))
        before = profile.bind_program(self.one)
        self.assertEqual(len(before['profiles']), 3)
        self.assertEqual(profile.bind_program(self.two)['profiles'], before['profiles'])
        write(self.home / 'memory/.control/profile-identity.json', {'id':'wrong'})
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            profile.bind_program(self.one)
        self.assert_program(self.config, self.two)


if __name__ == '__main__':
    unittest.main()
