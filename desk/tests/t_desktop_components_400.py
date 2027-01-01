"""Portable extraction swaps, optional dependencies and 3.10 model migration."""
import hashlib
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
from localharness import component_downloads as downloads, component_install_job as jobs
from localharness import component_store as store, desktop_layout as layout, standalone_relay as relay
from localharness import python_updates, windows_mcp_component, xtts_install


class DesktopComponents(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / 'profile/Helene'
        self.desktop = self.home / 'desktop'
        self.tree = self.home / 'data'
        self.program = self.base / 'Downloads/Новая распаковка'
        self.program.mkdir(parents=True)
        self.metadata = {'delivery': 'portable', 'desktop_profile': layout.FORMAT,
                         'target': 'windows-x86_64'}
        self.write(self.program / 'python-app.json', self.metadata)
        self.legacy = self.base / 'former-store'
        self.enterContext(patch.object(store, 'legacy_root', return_value=self.legacy))
        self.enterContext(patch.object(layout, 'home', return_value=self.home))
        self.enterContext(patch.object(layout, '__file__', str(self.program / 'app/localharness/desktop_layout.py')))
        self.enterContext(patch.object(store, '__file__', str(self.program / 'app/localharness/component_store.py')))
        self.enterContext(patch.dict(os.environ, {'HELENE_COMPONENT_PROGRAM': '', 'HELENE_PINNED_RELAY': ''}))

    def write(self, file, value):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        return file

    def snapshot(self):
        return {p.relative_to(self.program): p.read_bytes() if p.is_file() else None
                for p in self.program.rglob('*')}

    @unittest.skipUnless(os.name == 'nt', 'native Windows delete-sharing semantics')
    def test_windows_mcp_progress_waits_for_reader_without_replaying_install(self):
        target = jobs.path(self.program, 'windows-mcp')
        initial = self.snapshot()
        replace = os.replace
        attempts = []

        def install(program, report):
            # A normal Python status reader omits FILE_SHARE_DELETE. Release
            # it only after observing the actual Windows refusal, not on a timer.
            with target.open('rb') as reader:
                previous = json.load(reader)
                def publish(source, destination):
                    self.assertEqual(destination, target)
                    attempts.append((source, source.stat().st_ino))
                    try:
                        return replace(source, destination)
                    except PermissionError as exc:
                        self.assertIn(exc.winerror, (5, 32, 33))
                        self.assertEqual(jobs.read(target), previous)
                        reader.close()
                        raise
                with patch.object(os, 'replace', side_effect=publish):
                    report({'stage': 'extracting', 'files_done': 17})
            progress = windows_mcp_component.status(program)['progress']
            self.assertEqual(progress['id'], previous['id'])
            self.assertEqual((progress['stage'], progress['files_done']), ('extracting', 17))

        with patch.object(windows_mcp_component, 'install', side_effect=install) as installer:
            jobs.inline(self.program, 'windows-mcp', self.tree)
        installer.assert_called_once()
        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual(len(set(attempts)), 1)
        self.assertEqual(jobs.status(self.program, 'windows-mcp')['state'], 'completed')
        self.assertFalse(list(target.parent.glob('.private-*')))
        self.assertEqual(self.snapshot(), initial)

    @unittest.skipUnless(os.name == 'nt', 'native Windows delete-sharing semantics')
    def test_windows_mcp_progress_persistent_reader_retains_previous_receipt(self):
        from localharness import package_notice, vision_policy
        operation = jobs.claim(self.program, 'windows-mcp', self.tree)['id']
        target = jobs.path(self.program, 'windows-mcp')
        previous = target.read_bytes()
        with target.open('rb'), patch.object(package_notice, 'time') as clock:
            clock.monotonic.side_effect = [0, 1, 3]  # 2.5 s deadline; the lock is real
            with self.assertRaisesRegex(vision_policy.MigrationError,
                    r'^private_file_refused: replace \(winerror=(5|32|33), errno=13\)$'):
                jobs.update(self.program, 'windows-mcp', operation, stage='extracting')
            clock.sleep.assert_called_once()
        self.assertEqual(target.read_bytes(), previous)
        self.assertFalse(list(target.parent.glob('.private-*')))

    def test_offline_install_jobs_and_rollback_never_touch_extraction(self):
        archive = self.base / 'offline/whisper.zip'
        archive.parent.mkdir()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('Helene/voice/site-packages/fixture.py', 'installed')
        artifact = {'name': archive.name, 'size': archive.stat().st_size, 'offline_only': True,
                    'sha256': hashlib.sha256(archive.read_bytes()).hexdigest()}
        self.write(self.program / 'app' / downloads.MANIFEST,
                   {'format': downloads.FORMAT, 'extensions': {'whisper': ['w'], 'xtts': []},
                    'unavailable': {'xtts': 'offline'}, 'artifacts': {'w': artifact}})
        initial = self.snapshot()
        self.assertEqual(store.root(), self.desktop / 'component-store-v1')
        self.assertTrue(store.work_area('voice', 'aaa').is_relative_to(self.desktop))
        downloads.prepare(self.program, ['whisper'], offline=archive.parent)
        self.assertEqual(store.pin_file(self.program), self.desktop / store.PINS)
        self.assertEqual(downloads.cache_dir(self.program), store.root() / 'archives')
        jobs.inline(self.program, 'whisper', self.tree)
        self.assertTrue(jobs.path(self.program, 'whisper').is_relative_to(self.desktop))
        self.assertEqual(jobs.status(self.program, 'whisper')['state'], 'completed')
        selected = store.path(self.program, 'voice')
        self.assertTrue(selected.is_relative_to(self.desktop))
        self.assertEqual((selected / 'site-packages/fixture.py').read_bytes(), b'installed')
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('Helene/components/xtts/fixture', 'new')
        def other_job(*args, **kwargs):
            store.pin(self.program, windows_mcp_component.RELATIVE, store.export_references(self.program)['pins']['voice'])
            raise OSError('model conflict')
        with patch.object(xtts_install, 'install', side_effect=other_job), self.assertRaisesRegex(OSError, 'model conflict'):
            downloads._overlay(self.program, [{'path': str(archive)}], xtts_tree=self.tree)
        self.assertEqual(set(store.export_references(self.program)['pins']), {'voice', 'components/windows-mcp'})
        self.assertEqual(windows_mcp_component.directory(self.program), selected)
        self.assertEqual(initial, self.snapshot())
        self.assertFalse(self.legacy.exists())
        replacement = self.base / 'replacement'
        self.write(replacement / 'python-app.json', self.metadata)
        shutil.rmtree(self.program)
        self.assertEqual(store.path(replacement, 'voice'), selected)
        self.assertEqual(jobs.status(replacement, 'whisper')['state'], 'completed')
        self.write(replacement / 'voice/site-packages/fixture.py', b'bundled')
        self.assertEqual(store.path(replacement, 'voice'), replacement / 'voice')

    def test_selected_relay_wins_over_downloaded_and_server_binaries(self):
        binary = 'praxis-relay-headless.exe' if os.name == 'nt' else 'praxis-relay-headless'
        archive = self.base / 'fixture.zip'
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr(binary, 'optional')
            z.writestr('LICENSE', 'fixture')
        row = dict(name=archive.name, size=archive.stat().st_size, url='unused',
                   sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
        def offline(url, target, sha, progress):
            self.assertTrue(target.is_relative_to(self.desktop))
            shutil.copyfile(archive, target)
            return {'bytes': target.stat().st_size}
        self.enterContext(patch.object(relay, 'runtime_target', return_value='windows-x86_64'))
        self.enterContext(patch.dict(relay.PIN['platforms'], {'windows-x86_64': row}))
        initial = self.snapshot()
        with patch.object(python_updates, '_download', side_effect=offline) as fetch:
            relay.install(self.desktop)
            selected = relay.executable(self.program)
            self.assertEqual(selected.read_bytes(), b'optional')
            self.assertTrue(selected.is_relative_to(self.desktop))
            self.assertEqual(initial, self.snapshot())
            packaged = self.write(self.program / 'relay-product' / binary, b'bundled')
            with patch.dict(os.environ, {'HELENE_PINNED_RELAY': str(selected)}):
                self.assertEqual(relay.executable(self.desktop), packaged)
                self.assertEqual(Path(relay.install(self.program)['path']), packaged)
            fetch.assert_called_once()
        self.assertEqual(packaged.read_bytes(), b'bundled')

    def test_idle_bind_moves_active_pins_and_selected_samples_once_for_all_agents(self):
        peer = self.home / 'agents/second/data'
        source = self.write(self.base / 'payload/voice.wav', b'personal')
        before, _ = store.import_directory(source.parent, store=self.legacy)
        original = store._reference(before) / source.name
        for tree, config in [(self.tree, self.desktop / 'helene.json'),
                             (peer, self.desktop / 'agents/second/helene.json')]:
            self.write(config, {'tree': str(tree), 'voice': {'tts_reference': str(original)}})
            store.pin(tree, 'models/xtts', before)
        store.pin(self.program, 'voice-xtts', before)
        initial = self.snapshot()
        with patch.object(store.shutil, 'copy2', side_effect=OSError('full disk')):
            with self.assertRaisesRegex(OSError, 'full disk'):
                store.migrate_pins(self.program)
        self.assertEqual(store.path(self.program, 'voice-xtts'), original.parent)
        store.migrate_pins(self.program)
        selected = store.path(self.program, 'voice-xtts')
        self.assertTrue(selected.is_relative_to(store.root(self.program)))
        self.assertFalse((selected / 'voice.wav').samefile(original))
        original.write_bytes(b'old store changed')
        for tree, config in [(self.tree, self.desktop / 'helene.json'), (peer, self.desktop / 'agents/second/helene.json')]:
            self.assertEqual(store.model_path(tree, 'xtts'), selected)
            self.assertEqual((selected / 'voice.wav').read_bytes(), b'personal')
            sample = Path(json.loads(config.read_bytes())['voice']['tts_reference'])
            self.assertTrue(sample.is_relative_to(tree))
            self.assertEqual(sample.read_bytes(), b'personal')
        with patch.object(store, '_inventory', side_effect=AssertionError('migration repeated')):
            store.migrate_pins(self.program)
        self.assertEqual(initial, self.snapshot())
        interpreter = 'python.exe' if os.name == 'nt' else 'bin/python3'
        self.write(self.program / 'components/xtts/runtime' / interpreter, b'bundled')
        self.assertEqual(xtts_install.runtime_for(self.desktop), self.program / 'components/xtts/runtime')

    def test_missing_optional_cache_keeps_original_receipt_for_recovery(self):
        self.write(self.desktop / 'helene.json', {'tree': str(self.tree)})
        source = self.write(self.base / 'payload/model.bin', b'model')
        old, _ = store.import_directory(source.parent, store=self.legacy)
        store.pin(self.tree, 'models/whisper', old)
        shutil.rmtree(self.legacy)
        store.migrate_pins(self.program)
        self.assertFalse(store.model_path(self.tree, 'whisper').exists())
        self.assertEqual(store.export_references(self.tree)['retained'][0]['reference'], old)

    def test_real_bind_and_bundle_install_keep_model_independent_of_reextraction(self):
        from localharness import portable_profile, session_host
        self.tree.mkdir(parents=True)
        self.write(self.desktop / 'helene.json', {'tree': str(self.tree), 'mode': 'local'})
        runtime = 'runtime/python.exe' if os.name == 'nt' else 'runtime/bin/python3'
        bundle = self.program / 'components/xtts'
        files = {}
        for name in (runtime, 'model/model.pth'):
            data = name.encode()
            self.write(bundle / name, data)
            files[name] = hashlib.sha256(data).hexdigest()
        self.write(bundle / 'xtts-bundle.json', {'format': 'helene-xtts.v1', 'files': files})
        initial = self.snapshot()
        source = self.write(self.base / 'payload/fixture', b'previous')
        ref, _ = store.import_directory(source.parent, store=self.legacy)
        store.pin(self.tree, 'models/whisper', ref)
        with patch.object(session_host, 'ensure_available', return_value=False):
            portable_profile.bind_program(self.program)
        self.assertTrue(store.model_path(self.tree, 'whisper').is_relative_to(self.desktop))
        installed = xtts_install.install(self.tree, program=self.program)
        self.assertEqual(Path(installed['python']), bundle / runtime)
        self.assertEqual(initial, self.snapshot())
        model = store.model_path(self.tree, 'xtts') / 'model.pth'
        self.assertTrue(model.is_relative_to(self.desktop))
        (bundle / 'model/model.pth').write_bytes(b'changed extraction')
        self.assertEqual(model.read_bytes(), b'model/model.pth')

    def test_server_and_prior_release_keep_original_layout(self):
        for name, metadata in [('server', dict(self.metadata, server=True)),
                               ('prior', {'delivery': 'portable', 'portable_seed': 'old'})]:
            base = self.base / name
            self.write(base / 'python-app.json', metadata)
            self.assertEqual(store.root(base), self.legacy)
            self.assertEqual(store.pin_file(base), base / store.PINS)
            self.assertTrue(jobs.path(base, 'xtts').is_relative_to(base))
            store.migrate_pins(base)
        self.assertFalse(self.home.exists())


if __name__ == '__main__':
    unittest.main()
