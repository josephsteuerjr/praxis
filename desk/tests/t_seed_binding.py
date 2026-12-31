"""An embedded 3.9 primary follows its exact, receipted seed handoff."""
import errno
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import app_migration, clean_startup as startup, clean_update as clean, first_start
from localharness import migration_lifecycle as lifecycle, owner_stop, portable_profile as profile
from localharness import portable_seed as seed, posix_first_start as posix, session_host
from localharness.package_notice import read
from localharness.python_platform import runtime_target
from t_portable_seed import put, release


class SeedBinding(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = base/'user'
        self.old = base/'download'/'Helene'
        self.data = self.old/'data'
        self.places = posix.Places(home/'empty')
        for mock in (patch.object(seed, '_profile', return_value=home),
                     patch.object(profile, 'default_data', return_value=home/'default'),
                     patch.object(owner_stop, 'stopped', return_value=False),
                     patch.object(session_host, 'process_state', return_value='absent'),
                     patch.object(session_host, '_rpc', side_effect=AssertionError('unexpected RPC')),
                     patch.object(lifecycle, 'quiescent', return_value=True),
                     patch.object(lifecycle, 'owned_processes', create=True, return_value=[]),
                     patch.object(lifecycle, 'cleanup_installation', return_value={}),
                     patch.object(lifecycle, 'install_shortcuts', return_value=[]),
                     patch('localharness.login_migration.commit', return_value={})):
            self.enterContext(mock)
        put(self.old/'python-app.json', {'format':'helene-python-app.v1', 'version':'3.9.0', 'target':runtime_target()})
        put(self.old/'tree/agent.py', b'# old')
        put(self.old/'helene.json', {'tree':'data', 'code':'tree', 'setup_complete':True})
        put(self.data/'memory/groups/history', b'only copy')
        put(self.data/'memory/.control/desktop-session.json', {'format':session_host.FORMAT,
            'program':str(self.old), 'tree':str(self.data), 'state':'exited'})
        self.identity = clean.directory_identity(self.data)
        self.root = seed.prepare(release(base/'new'/'Helene', runtime_target()))
        put(self.root/'helene.json', {'tree':str(self.places.data), 'setup_complete':False})
        put(first_start.receipt(self.root), {'format':first_start.FORMAT, 'state':'completed',
            'data':str(self.places.data), 'completed_at':'2026-01-01T00:00:00+00:00'})

    def connect(self):
        return posix.connect(self.root, self.data, places=self.places).data

    def confirm(self, target):
        self.assertFalse(self.data.exists())
        self.assertEqual(self.identity, clean.directory_identity(target))
        self.assertEqual((target/'memory/groups/history').read_bytes(), b'only copy')
        value = startup.pending(self.root)
        with startup.handoff(self.root):
            profile.bind_program(self.root)
        proof = dict(id='main', tree=str(target), channel_pid=1, runner_pid=2, code=str(self.root/'tree'))
        note = app_migration.confirm_started(self.root, value['note']['id'], proof=proof)
        self.assertEqual(note['state'], 'completed')
        self.assertFalse(note['remove_old'])
        self.assertTrue((self.old/'tree/agent.py').is_file())
        self.assertIsNone(startup.pending(self.root))

    def test_explicit_connect_reopens_and_confirms_same_directory(self):
        target = self.connect()
        self.assertFalse(target.is_relative_to(self.old) or target.is_relative_to(self.root))
        self.confirm(target)

    def test_restart_after_parent_rename_before_completion(self):
        container = self.old/'container'
        container.mkdir()
        self.data = self.data.rename(container/'nested')
        put(self.old/'helene.json', {'tree':'container/nested', 'code':'tree', 'setup_complete':True,
                                      'backup':{'dir':'container'}})
        put(self.data/'memory/.control/desktop-session.json', {'format':session_host.FORMAT,
            'program':str(self.old), 'tree':str(self.data), 'state':'exited'})
        with patch.object(clean, '_peer_births', side_effect=OSError('power loss')), self.assertRaisesRegex(OSError, 'power loss'):
            self.connect()
        witness = read(first_start.receipt(self.root))
        self.assertEqual(witness['state'], 'handoff')
        self.confirm(Path(witness['data']))

    def test_no_substitute_directory_or_stale_receipt(self):
        target = self.connect()
        saved = target.with_name('saved')
        target.rename(saved)
        shutil.copytree(saved, target)
        with self.assertRaises(ValueError):
            startup.pending(self.root)
        saved.rename(self.data)
        with self.assertRaises(ValueError):
            seed.previous(self.root)
        self.data.rename(saved)
        shutil.rmtree(target)
        saved.rename(target)
        self.data.mkdir()
        with self.assertRaises(ValueError):
            startup.pending(self.root)
        self.data.rmdir()
        path = first_start.receipt(self.root)
        witness = read(path)
        witness['clean_handoff']['id'] = 'a'*32
        put(path, witness)
        with self.assertRaises(ValueError):
            startup.pending(self.root)
        self.assertEqual((target/'memory/groups/history').read_bytes(), b'only copy')

    def test_different_volume_refused_before_wizard_binding(self):
        identity = clean.directory_identity

        def another_volume(path):
            device, inode = identity(path)
            return [device + (path == self.data), inode]

        with patch.object(clean, 'directory_identity', side_effect=another_volume), self.assertRaisesRegex(ValueError, 'volume'):
            self.connect()
        self.assertIsNone(seed.previous(self.root))
        self.assertFalse((self.root/'python-migration.json').exists())
        self.assertEqual(clean.directory_identity(self.data), self.identity)

    def test_restore_cannot_discard_the_retained_directory_on_failed_rename(self):
        target = self.connect()
        value = startup.pending(self.root)
        with patch.object(os, 'rename', side_effect=OSError(errno.EXDEV, 'device boundary')), self.assertRaises(OSError):
            clean.restore(value)
        self.assertEqual(clean.directory_identity(target), self.identity)
        self.assertFalse(self.data.exists())
        clean.restore(value)
        self.assertEqual(clean.directory_identity(self.data), self.identity)
        self.assertEqual(seed.previous(self.root), self.old)

    def test_failed_rename_does_not_copy_then_delete_the_original(self):
        with patch.object(os, 'rename', side_effect=OSError(errno.EXDEV, 'device boundary')), self.assertRaises(OSError):
            self.connect()
        self.assertEqual(clean.directory_identity(self.data), self.identity)
        self.assertEqual((self.data/'memory/groups/history').read_bytes(), b'only copy')
        value = startup.pending(self.root)
        self.assertFalse(Path(value['note']['data_paths'][0]).exists())
        with startup.handoff(self.root) as admitted:
            self.assertTrue(admitted)
        self.confirm(Path(value['note']['data_paths'][0]))
