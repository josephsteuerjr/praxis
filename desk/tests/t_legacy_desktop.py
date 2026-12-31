"""Exercise the transition on disposable installation and profile trees only."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import legacy_desktop as migration
from localharness.phone_tunnel.platform_support import acquire_file_lock, release_file_lock


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())


def snapshot(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


def package(root, version, target='windows-x86_64'):
    meta = {'format': 'helene-python-app.v1', 'delivery': 'portable', 'version': version, 'target': target}
    if version == '3.10.0':
        meta['portable_seed'] = 'helene-desktop-seed.v1'
    else:
        meta['desktop_profile'] = 'helene-desktop-profile.v1'
    put(root/'python-app.json', meta)
    for name in ('app/python_app.py', 'tree/agent.py', 'tree/llm.py', 'runtime/pythonw.exe',
                 'runtime/bin/python3', 'helene.exe', 'helene', 'Helene.app/Contents/MacOS/Helene'):
        put(root/name, (version + ' ' + name).encode())
    put(root/migration.INVENTORY, {'format':'helene-python-program-files.v1', 'version':version,
                                  'files':snapshot(root)})


class Import(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base/'user/Helene'
        self.data = self.home/'data' if os.name == 'nt' else self.home
        self.data.mkdir(parents=True)
        self.desktop = self.home/'desktop'
        self.legacy = self.home.parent/'.praxis-desktop'
        self.new = self.base/'fresh/Helene'
        self.slot = self.legacy/'windows-x86_64'
        self.old = self.slot/'program'
        self.record = self.desktop/migration.RECORD
        self.marker = {'format':migration.SEED, 'id':'a' * 32}
        tmpdir = patch('tempfile.gettempdir', return_value=str(self.base))
        tmpdir.start()
        self.addCleanup(tmpdir.stop)
        package(self.new, '4.0.0')

    def install(self, config=True):
        package(self.old, '3.10.0')
        put(self.old/migration.MARKER, self.marker)
        put(self.slot/'active.json', dict(self.marker, program='program'))
        put(self.slot/'seed.lock', b'\0' if os.name == 'nt' else b'')
        if config:
            put(self.old/'helene.json', {'tree':str(self.data), 'setup_complete':True, 'code':'tree'})

    def run_import(self):
        return migration.migrate(self.new, self.home)

    def test_import_only_state_and_deltas_preserves_original_data_and_drafts(self):
        self.assertFalse(self.run_import())
        self.assertFalse(self.desktop.exists())
        self.install()
        put(self.data/'memory/groups/1/archive.jsonl', b'private history')
        peer = self.home/'agents/peer-123/data'
        peer.mkdir(parents=True)
        live = {'agent-default.json':{'id':'peer'}, 'owner-stop.json':{'stop':True},
                'agents/peer/helene.json':{'tree':str(peer)},
                'agents/peer/kit-birth.json':{'tree':str(peer), 'state':'prepared'},
                'agents/peer/soul-seed.md':b'custom seed', 'agents/peer/skills-seed/note.md':b'skill',
                'window-preferences.json':{'draft.room':'unsent'}, '.helene/first-start.json':{'data':str(self.data)},
                '.helene-component-pins.json':{'pins':{}}, 'server-install.json':{'pending':True},
                'portable-program.json':{'program':str(self.old), 'format':'helene-portable-program.v1', 'profiles':{}},
                '.helene/settings-backups/1.json':{'previous':'settings'}}
        for name, value in live.items():
            put(self.old/name, value)
        changes = {'tree/agent.py':b'authored', 'tree/new.py':b'more', 'unknown.txt':b'not cache',
                   '.helene/recovery/save':b'keep', 'app/python_app.py':b'modified first line'}
        for name, value in changes.items():
            put(self.old/name, value)
        (self.old/'tree/llm.py').unlink()
        before = snapshot(self.old)
        fresh = snapshot(self.new)
        memory = snapshot(self.data/'memory')
        self.assertTrue(self.run_import())
        self.assertFalse(self.legacy.exists())
        self.assertEqual(snapshot(self.new), fresh)
        self.assertEqual(snapshot(self.data/'memory'), memory)
        for name in (*live, 'helene.json'):
            self.assertEqual(hashlib.sha256((self.desktop/name).read_bytes()).hexdigest(), before[name], name)
        for name, value in changes.items():
            self.assertEqual((self.record/'files'/name).read_bytes(), value)
        self.assertEqual(migration.load(self.record/'receipt.json')['deleted'], ['tree/llm.py'])
        self.assertFalse(any(p.name in ('pythonw.exe', 'helene.exe', 'python3') for p in self.desktop.rglob('*')))
        self.assertFalse(self.run_import())

    def test_prepared_only_and_interrupted_pointer_publication(self):
        self.install(config=False)
        (self.slot/'active.json').unlink()
        self.assertTrue(self.run_import())
        self.assertFalse(self.legacy.exists())
        self.assertFalse((self.desktop/'helene.json').exists())

    def test_in_place_active_40_is_imported_only_from_external_launch(self):
        package(self.old, '4.0.0')
        put(self.old/migration.MARKER, self.marker)
        put(self.slot/'active.json', dict(self.marker, program='program'))
        put(self.old/'helene.json', {'tree':str(self.data)})
        with self.assertRaises(ValueError):
            migration.migrate(self.old, self.home)
        self.assertIn(self.old, migration._identify(self.slot)[1])
        self.assertTrue(self.run_import())
        self.assertFalse(self.legacy.exists())
        self.assertEqual(migration.load(self.desktop/'helene.json')['tree'], str(self.data))

    def test_real_bootstrap_retries_from_visible_folder_after_interruption(self):
        from localharness import desktop_layout, portable_seed
        self.install()
        before = snapshot(self.new)
        with patch.object(desktop_layout, 'home', return_value=self.home), \
                patch.dict(os.environ, {'HELENE_BOOTSTRAP_EVENT':''}):
            with self.assertRaises(InterruptedError):
                desktop_layout.prepare(self.new, stopped=lambda: True)
            self.assertFalse(self.desktop.exists())
            self.assertTrue((self.old/'helene.json').exists())
            with patch.object(migration, '_retire', side_effect=InterruptedError()):
                with self.assertRaises(InterruptedError):
                    portable_seed.bootstrap(self.new, ['--prepare-only'])
            self.assertTrue((self.desktop/migration.PENDING).is_file())
            self.assertEqual(portable_seed.bootstrap(self.new, ['--prepare-only']), 0)
        self.assertFalse(self.legacy.exists())
        self.assertEqual(snapshot(self.new), before)
        self.assertEqual(migration.load(self.desktop/'helene.json')['code'], str(self.new/'tree'))

    def test_active_switched_to_40_with_known_previous_generation(self):
        self.install()
        active = self.slot/'Helene 4.0.0/Helene'
        package(active, '4.0.0')
        marker = dict(self.marker, id='b'*32)
        put(active/migration.MARKER, marker)
        put(self.slot/'active.json', dict(marker, program='Helene 4.0.0/Helene'))
        put(active/'.helene/portable-stage/binding.json', {'format':'helene-release-stage.v1', 'old':str(self.old),
            'stage':str(active.parent), 'wrapper_id':migration._id(active.parent), 'program_id':migration._id(active)})
        put(self.old/'tree/agent.py', b'previous work')
        with self.assertRaises(ValueError):
            self.run_import()  # a switched pointer does not prove the old roster was transferred
        self.assertTrue((self.old/'helene.json').exists())
        put(active/'helene.json', {'tree':str(self.data), 'name':'current'})
        self.assertTrue(self.run_import())
        self.assertEqual(migration.load(self.desktop/'helene.json')['name'], 'current')
        self.assertEqual((self.record/'other/program/tree/agent.py').read_bytes(), b'previous work')
        self.assertFalse(self.legacy.exists())

    def test_legacy_server_fence_is_not_lost_when_config_moves(self):
        self.install()
        key = hashlib.sha256(str(self.old/'helene.json').encode()).hexdigest()[:20]
        put(self.old/('.server-transfer-'+key+'.json'), {'phase':'remote'})
        self.assertTrue(self.run_import())
        self.assertEqual(migration.load(self.desktop/'helene.json.server-transfer.json')['phase'], 'remote')

    def test_missing_or_changed_receipts_and_unknown_files_never_get_swept(self):
        self.install()
        for path, bad in ((self.slot/'active.json', dict(self.marker, program='../outside')),
                          (self.old/migration.MARKER, dict(self.marker, id='e'*32)),
                          (self.old/migration.INVENTORY, {}),
                          (self.old/'python-app.json', {'version':'3.10.0'}),
                          (self.old/'helene.json', {'tree':'data'})):
            with self.subTest(path=path):
                saved = path.read_bytes()
                put(path, bad)
                with self.assertRaises((ValueError, OSError)):
                    self.run_import()
                self.assertTrue((self.old/'tree/agent.py').is_file())
                self.assertFalse(self.desktop.exists())
                path.write_bytes(saved)
        put(self.legacy/'notes', b'unknown')
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertEqual((self.legacy/'notes').read_bytes(), b'unknown')

    def test_conflicting_new_state_is_never_overlaid(self):
        self.install()
        put(self.desktop/'helene.json', b'other')
        old = snapshot(self.legacy)
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertEqual((self.desktop/'helene.json').read_bytes(), b'other')
        self.assertEqual(snapshot(self.legacy), old)

    def test_unknown_lock_contents_refuse_before_retirement(self):
        self.install()
        for path in (self.slot/'seed.lock', self.old/'.agent-default.lock'):
            put(path, b'x')
            with self.assertRaises(ValueError):
                self.run_import()
            self.assertEqual(path.read_bytes(), b'x')
            self.assertFalse(self.desktop.exists())
            self.assertTrue((self.old/migration.MARKER).exists())
            path.unlink()

    def test_stop_after_publication_or_restart_before_retirement(self):
        self.install()
        for _ in range(2):
            with self.assertRaises(InterruptedError):
                migration.migrate(self.new, self.home, stopped=lambda: (self.desktop/migration.PENDING).is_file())
            self.assertTrue((self.old/migration.MARKER).is_file())
            self.assertTrue((self.desktop/migration.PENDING).is_file())
        self.assertTrue(self.run_import())
        self.assertFalse(self.legacy.exists())

    def test_finalize_after_removal_of_the_last_directory(self):
        self.install()
        write = migration.write_private
        def interrupt(path, data):
            if path.name == 'receipt.json':
                raise InterruptedError()
            write(path, data)
        with patch.object(migration, 'write_private', side_effect=interrupt), self.assertRaises(InterruptedError):
            self.run_import()
        self.assertFalse(self.legacy.exists())
        self.assertTrue((self.desktop/migration.PENDING).exists())
        self.assertTrue(self.run_import())
        self.assertFalse((self.desktop/migration.PENDING).exists())
        self.assertTrue((self.record/'receipt.json').is_file())

    def test_live_lock_and_session_refusal(self):
        self.install()
        control = self.data/'memory/.control'
        control.mkdir(parents=True)
        for path in (self.slot/'seed.lock', self.old/'.agent-default.lock', control/'desktop-session.lock',
                     self.data/'.desktop-owner.lock'):
            with self.subTest(path=path):
                fd = acquire_file_lock(path, timeout_sec=0)
                try:
                    with self.assertRaises(ValueError):
                        self.run_import()
                finally:
                    release_file_lock(fd)
                self.assertFalse(self.desktop.exists())
                self.assertTrue((self.old/'helene.json').is_file())
        import psutil
        heartbeat = self.data/'memory/.state/harness.lock'
        put(heartbeat, {'pid':os.getpid(), 'token':'owner'})
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertFalse(self.desktop.exists())
        heartbeat.unlink()
        put(control/'desktop-session.json', {'pid':os.getpid(), 'birth':psutil.Process().create_time()})
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertFalse(self.desktop.exists())

    def test_missing_space_or_corrupted_staging_keeps_source(self):
        self.install()
        copy = migration._copy
        def corrupt(source, target):
            copy(source, target)
            if target.name == 'helene.json':
                target.write_bytes(b'damaged')
        for failure in (OSError('full'), corrupt):
            with patch.object(migration, '_copy', side_effect=failure):
                with self.assertRaises((ValueError, OSError)):
                    self.run_import()
            self.assertFalse(self.desktop.exists())
            self.assertTrue((self.old/'helene.json').is_file())
            self.assertTrue((self.old/migration.MARKER).is_file())
        self.assertTrue(self.run_import())

    def test_partial_retirement_rechecks_both_sides_before_retry(self):
        self.install()
        def interrupt(slot, old, files, receipt):
            (old/migration.MARKER).unlink()
            (old/'tree/agent.py').unlink()
            raise InterruptedError()
        with patch.object(migration, '_retire', side_effect=interrupt):
            with self.assertRaises(InterruptedError):
                self.run_import()
        target = self.desktop/'helene.json'
        original = target.read_bytes()
        target.write_bytes(b'new owner')
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertEqual(target.read_bytes(), b'new owner')
        self.assertTrue((self.old/'helene.json').exists())
        target.write_bytes(original)
        put(self.old/'unknown', b'late')
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertEqual((self.old/'unknown').read_bytes(), b'late')
        (self.old/'unknown').unlink()
        self.assertTrue(self.run_import())
        self.assertFalse(self.legacy.exists())

    def test_unselected_update_stage_does_not_replace_active_config(self):
        self.install()
        other = self.slot/'Helene 4.0.0/Helene'
        package(other, '4.0.0')
        put(other/'.helene/portable-stage/binding.json', {'format':'helene-release-stage.v1', 'old':str(self.old),
            'stage':str(other.parent), 'wrapper_id':migration._id(other.parent), 'program_id':migration._id(other)})
        put(other/'helene.json', b'stale copy')
        saved = (self.old/'helene.json').read_bytes()
        self.assertTrue(self.run_import())
        self.assertEqual((self.desktop/'helene.json').read_bytes(), saved)
        self.assertEqual((self.record/'other/Helene 4.0.0/Helene/helene.json').read_bytes(), b'stale copy')
        self.assertFalse(self.legacy.exists())

    def test_relative_assets_follow_preserved_bytes(self):
        self.install()
        put(self.old/'helene.json', {'tree':str(self.data), 'voice':{'tts_reference':'wav/me.wav'},
                                    'backup':{'dir':str(self.old/'backups')}})
        original = (self.old/'helene.json').read_bytes()
        put(self.old/'wav/me.wav', b'voice')
        put(self.old/'backups/me.zip', b'snapshot')
        self.assertTrue(self.run_import())
        cfg = migration.load(self.desktop/'helene.json')
        self.assertEqual(Path(cfg['voice']['tts_reference']).read_bytes(), b'voice')
        self.assertEqual((Path(cfg['backup']['dir'])/'me.zip').read_bytes(), b'snapshot')
        self.assertEqual((self.record/'originals/helene.json').read_bytes(), original)

    def test_both_preserve_stages_are_only_deltas_not_full_runtime_copies(self):
        self.install()
        for folder in (self.slot/'Helene-update-job', self.old/'.helene/updates/.helene-update-job'):
            stage = folder/'Helene'
            package(stage, '4.0.0')
            put(folder/'update.log', b'operation')
            put(stage/'.helene/portable-stage/binding.json', {'format':'helene-release-stage.v1', 'old':str(self.old),
                 'stage':str(folder), 'wrapper_id':migration._id(folder), 'program_id':migration._id(stage)})
            put(stage/'tree/agent.py', b'authored')
        self.assertTrue(self.run_import())
        self.assertFalse(self.legacy.exists())
        self.assertEqual(len(list(self.record.rglob('agent.py'))), 2)
        self.assertEqual(len(list(self.record.rglob('update.log'))), 2)
        self.assertFalse(list(self.record.rglob('pythonw.exe')))

    def test_external_tree_refuses_and_does_not_change_identity(self):
        self.install()
        external = self.base/'external'
        put(external/'memory/.control/profile-identity.json', {'id':'not this one'})
        put(self.old/'helene.json', {'tree':str(external)})
        before = snapshot(external)
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertEqual(snapshot(external), before)
        self.assertFalse(self.desktop.exists())
        self.assertTrue((self.old/'helene.json').is_file())

    def test_link_does_not_admit_other_folder(self):
        self.install()
        external = self.base/'owner/keep'
        put(external, b'owner')
        try:
            (self.old/'alias').symlink_to(external.parent, target_is_directory=True)
        except OSError:
            if os.name != 'nt':
                raise
            from localharness.windows_paths import _tool_junction
            _tool_junction(self.old/'alias', external.parent)
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertFalse(self.desktop.exists())
        self.assertEqual(external.read_bytes(), b'owner')


if __name__ == '__main__':
    unittest.main()
