"""Synthetic 3.10 slots only. Never invoke a launcher, open a window or use real Downloads."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import localharness
from localharness import (bootstrap_ready, desktop_downloads as downloads, desktop_layout, first_start,
                          legacy_desktop, portable_seed, python_platform)


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    return path


def files(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


class DesktopDownloads(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.user = Path(temp.name).resolve()/'Семья'
        self.home = self.user/'Helene'
        self.downloads = self.user/'Другой диск'/'Загрузки'
        places = first_start.Places(self.user, (), (), self.downloads)
        for mock in (patch.object(desktop_layout, 'home', return_value=self.home),
                     patch.object(first_start.Places, 'current', return_value=places),
                     patch.dict(os.environ, HOME=str(self.user), USERPROFILE=str(self.user),
                                XDG_CONFIG_HOME=str(self.user/'.config'))):
            mock.start()
            self.addCleanup(mock.stop)
        self.location = patch.object(downloads, '_downloads', return_value=self.downloads)
        self.location.start()
        self.addCleanup(self.location.stop)
        self.target = python_platform.runtime_target()
        slot = self.target + ('-debian' if self.target == 'linux-x86_64' else '')
        self.slot = self.user/'.praxis-desktop'/slot
        self.program = self.slot/'Helene 4.0.0'/'Helene'
        self.visible = self.downloads/'Helene 4.0.0'/'Helene'
        self.entry = ('helene.exe' if os.name == 'nt' else
                      'Helene.app/Contents/MacOS/Helene' if sys.platform == 'darwin' else 'helene')
        self.runtime = 'runtime/pythonw.exe' if os.name == 'nt' else 'runtime/bin/python3'
        for name in ('app/windows_start.py', 'app/python_app.py', 'tree/agent.py', 'app/old.py',
                     self.entry, self.runtime):
            path = put(self.program/name, b'packaged bytes')
            if os.name != 'nt' and name in (self.entry, self.runtime):
                path.chmod(0o755)
        put(self.program/'python-app.json', {'format':'helene-python-app.v1', 'delivery':'portable',
             'desktop_profile':desktop_layout.FORMAT, 'version':'4.0.0', 'target':self.target})
        self.inventory = self.program/legacy_desktop.INVENTORY
        put(self.inventory, {'format':'helene-python-program-files.v1', 'version':'4.0.0',
                             'files':files(self.program)})
        self.stock = files(self.program)
        marker = {'format':legacy_desktop.SEED, 'id':'a'*32}
        put(self.program/legacy_desktop.MARKER, marker)
        put(self.slot/'active.json', dict(marker, program='Helene 4.0.0/Helene'))
        put(self.program/'window-preferences.json', {'draft':'keep'})
        put(self.program/'app/notes.txt', b'authored material')

    def test_redirected_downloads(self):
        self.location.stop()
        if sys.platform.startswith('linux'):
            put(self.user/'.config/user-dirs.dirs', 'XDG_DOWNLOAD_DIR="$HOME/Другой диск/Загрузки"\n'.encode())
        expected = self.user/'Downloads' if sys.platform == 'darwin' else self.downloads
        self.assertEqual(downloads._downloads(), expected)
        self.assertEqual(downloads.publish(self.program), expected/'Helene 4.0.0'/'Helene')

    def test_reserve_new_wrapper_never_use_existing_directory(self):
        personal = put(self.visible/'helene.exe', b'personal')
        before = files(self.slot)
        target = downloads.publish(self.program)
        self.assertEqual(target, self.downloads/'Helene 4.0.0 (2)'/'Helene')
        self.assertEqual(files(target), self.stock)
        self.assertEqual(files(self.slot), before)
        self.assertFalse((self.home/'desktop').exists())
        self.assertEqual(personal.read_bytes(), b'personal')
        self.assertIsNone(downloads.redirect(target, []))
        downloads.verify(self.program, target)
        with self.assertRaises(ValueError):
            downloads.verify(self.program, self.visible)
        self.assertEqual(downloads.publish(self.program), target)
        surprise = put(target/'app/extra.py', b'foreign')
        with self.assertRaises(ValueError):
            downloads.publish(self.program)
        self.assertEqual(surprise.read_bytes(), b'foreign')

    def test_receipt_from_400_still_resumes_without_a_version_field(self):
        target = downloads.publish(self.program)
        path = self.home/downloads.RECEIPT
        intent = json.loads(path.read_bytes())
        intent.pop('version')
        put(path, intent)
        self.assertEqual(downloads.publish(self.program), target)
        downloads.verify(self.program, target)

    def test_versioned_private_generation_binds_name_and_download_collision(self):
        version = json.loads((Path(__file__).resolve().parents[1]/'app/package.json').read_bytes())['version']
        self.assertIn(version, legacy_desktop.BRIDGE_VERSIONS,
                      'Qualify the new desktop release for the 3.10 handoff before publication')
        meta = self.program/'python-app.json'
        put(meta, dict(json.loads(meta.read_bytes()), version=version))
        inventory = json.loads(self.inventory.read_bytes())
        inventory['files']['python-app.json'] = hashlib.sha256(meta.read_bytes()).hexdigest()
        put(self.inventory, dict(inventory, version=version))
        with self.assertRaises(ValueError):
            downloads.publish(self.program)  # a 4.0.0 wrapper cannot claim another generation
        wrapper = 'Helene ' + version
        self.program.parent.rename(self.slot/wrapper)
        program = self.slot/wrapper/'Helene'
        put(self.slot/'active.json', dict(json.loads((self.slot/'active.json').read_bytes()), program=wrapper+'/Helene'))
        marker = put(self.downloads/wrapper/'keep', b'mine')
        destination = self.downloads/(wrapper+' (2)')/'Helene'
        with self.assertRaises(InterruptedError):
            downloads.publish(program, stopped=lambda: True)
        with self.assertRaises(ValueError):
            downloads.redirect(destination.parent/downloads.PARTIAL, [])
        self.assertEqual(downloads.publish(program), destination)
        downloads.verify(program, destination)
        self.assertEqual(marker.read_bytes(), b'mine')
        self.assertEqual(json.loads((destination/'python-app.json').read_bytes())['version'], version)

    def test_failed_or_interrupted_copy_retries_without_overwriting(self):
        copy = downloads._copy
        def interrupted(source, target, digest):
            if source.name == 'agent.py':
                target.write_bytes(source.read_bytes()[:3])
                raise OSError('disk full')
            copy(source, target, digest)
        with patch.object(downloads, '_copy', side_effect=interrupted), self.assertRaises(OSError):
            downloads.publish(self.program)
        self.assertFalse(self.visible.exists())
        partial = self.visible.parent/downloads.PARTIAL
        self.assertEqual((partial/'tree/agent.py').read_bytes(), b'pac')
        with self.assertRaises(ValueError):
            downloads.redirect(partial, [])
        with self.assertRaises(InterruptedError):
            downloads.publish(self.program, stopped=lambda: True)
        self.assertFalse(self.visible.exists())
        self.assertTrue(self.program.is_dir())
        self.assertEqual(downloads.publish(self.program), self.visible)
        self.assertEqual(files(self.visible), self.stock)
        self.assertFalse(partial.exists())
        self.assertEqual(len(list(self.downloads.iterdir())), 1)

    def test_parallel_reentry_and_retry_after_rename(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            targets = list(pool.map(downloads.publish, [self.program]*2))
        self.assertEqual(targets, [self.visible]*2)
        self.assertEqual(len(list(self.downloads.iterdir())), 1)
        self.visible.rename(self.visible.parent/'moved')
        put(self.visible/self.entry, b'not our launcher')
        self.assertNotEqual(downloads.publish(self.program), self.visible)
        self.assertEqual((self.visible/self.entry).read_bytes(), b'not our launcher')

    def test_reviewed_delta_only_and_original_package_inventory(self):
        source = put(self.home/'memory/updates/fixed.py', b'reviewed')
        row = source, hashlib.sha256(source.read_bytes()).hexdigest()
        delta = {'tree/agent.py':row, 'app/new.py':row, 'app/old.py':None}
        target = downloads.publish(self.program, overlay=delta)
        self.assertEqual((target/'tree/agent.py').read_bytes(), b'reviewed')
        self.assertEqual((target/'app/new.py').read_bytes(), b'reviewed')
        self.assertFalse((target/'app/old.py').exists())
        self.assertEqual((target/self.inventory.name).read_bytes(), self.inventory.read_bytes())
        downloads.verify(self.program, target, overlay=delta)
        with self.assertRaises(ValueError):
            downloads.verify(self.program, target)
        for path in ('runtime/loader', 'app/../data', 'helene.json'):
            with self.assertRaises(ValueError):
                downloads.publish(self.program, overlay={path:row})
        put(source, b'changed')
        with self.assertRaises(ValueError):
            downloads.verify(self.program, target, overlay=delta)

    def test_hidden_source_and_destination_hashes_and_profile_separation(self):
        with patch.object(downloads, '_downloads', return_value=self.home/'downloads'), self.assertRaises(ValueError):
            downloads.publish(self.program)
        with patch.object(downloads, '_downloads', return_value=self.slot), self.assertRaises(ValueError):
            downloads.publish(self.program)
        put(self.program/self.runtime, b'changed')
        with self.assertRaises(ValueError):
            downloads.publish(self.program)
        self.assertFalse(self.visible.exists())
        put(self.program/self.runtime, b'packaged bytes')
        self.assertEqual(downloads.publish(self.program), self.visible)
        put(self.visible/self.entry, b'changed')
        with self.assertRaises(ValueError):
            downloads.verify(self.program, self.visible)
        self.assertTrue(self.program.exists())

    def test_refuse_inventory_containing_state_even_if_hash_matches(self):
        record = json.loads(self.inventory.read_bytes())
        private = put(self.program/'agents/test/helene.json', b'private')
        record['files']['agents/test/helene.json'] = hashlib.sha256(private.read_bytes()).hexdigest()
        put(self.inventory, record)
        with self.assertRaises(ValueError):
            downloads.publish(self.program)
        self.assertFalse(self.downloads.exists())

    def test_ordinary_native_redirect_then_only_visible_prepares(self):
        observed = []
        @contextmanager
        def status(step):
            observed.append(step)
            yield
            observed.append('done')
        with (patch.object(localharness, 'desktop_status', create=True) as ui,
              patch.object(bootstrap_ready, 'signal') as signal,
              patch.object(bootstrap_ready, 'attach') as attach,
              patch.object(downloads.subprocess, 'Popen') as launch,
              patch.object(portable_seed, 'launch', return_value=0) as execute,
              patch.object(desktop_layout, 'prepare') as prepare):
            ui.show.side_effect = status
            os.environ['HELENE_SOURCE_UPDATE_RUNTIME'] = 'old'
            os.environ['LD_LIBRARY_PATH'] = f'{self.slot}/program/runtime/lib:/system/lib'
            self.assertEqual(portable_seed.bootstrap(self.program, []), 0)
            self.assertEqual(observed, ['downloads', 'done'])
            self.assertNotIn('HELENE_SOURCE_UPDATE_RUNTIME', os.environ)
            if os.name == 'nt':
                attach.assert_called_once_with()
                launch.assert_called_once_with([str(self.visible/'helene.exe')],
                                               executable=str(self.visible/'helene.exe'), cwd=self.visible)
                signal.assert_called_once_with()
                execute.assert_not_called()
            else:
                execute.assert_called_once_with(self.visible, [])
                launch.assert_not_called()
                self.assertEqual(os.environ['LD_LIBRARY_PATH'], '/system/lib')
            prepare.assert_not_called()
            self.assertTrue(self.slot.exists())
            self.assertFalse((self.home/'desktop').exists())
            self.assertEqual(portable_seed.bootstrap(self.program, ['--prepare-only']), 0)
            self.assertEqual(observed, ['downloads', 'done'])
            if os.name == 'nt':
                launch.assert_called_with([str(self.visible/'helene.exe'), '--prepare-only'],
                                          executable=str(self.visible/'helene.exe'), cwd=self.visible)
            else:
                execute.assert_called_with(self.visible, ['--prepare-only'])
        with patch.object(legacy_desktop, '_quiescent'):
            desktop_layout.prepare(self.visible)
        self.assertFalse(self.slot.parent.exists())
        self.assertEqual(files(self.visible), self.stock)
        self.assertEqual(json.loads((self.home/'desktop/window-preferences.json').read_bytes()), {'draft':'keep'})
        self.assertEqual((self.home/'desktop'/legacy_desktop.RECORD/'files/app/notes.txt').read_bytes(), b'authored material')

    @unittest.skipUnless(os.name == 'nt', 'Windows launcher path')
    def test_long_redirected_downloads_uses_short_child_cwd(self):
        target = self.downloads/('long name '*20)/('длинное имя '*10)/'Helene 4.0.0'/'Helene'
        with (patch.object(downloads, 'publish', return_value=downloads.Path(target)),
              patch.object(bootstrap_ready, 'signal') as signal,
              patch.object(bootstrap_ready, 'attach'),
              patch.object(downloads.subprocess, 'Popen') as launch):
            self.assertEqual(downloads.redirect(self.program, ['--prepare-only']), 0)
            command = launch.call_args.args[0]
            self.assertEqual(downloads.Path(command[0]), target/'helene.exe')
            self.assertEqual(launch.call_args.kwargs['executable'], command[0])
            self.assertTrue(command[0].startswith('\\\\?\\'))
            self.assertLess(len(str(launch.call_args.kwargs['cwd'])), 250)
            signal.assert_called_once_with()

    def test_stop_observer_and_pending_cleanup_never_relaunch(self):
        with patch.object(downloads, 'publish') as publish:
            for args in (['--panic'], ['--session-job', 'id']):
                self.assertIsNone(portable_seed.bootstrap(self.program, args))
            with self.assertRaises(ValueError):
                downloads.redirect(self.program, ['--migration', 'old'])
            put(self.home/'desktop'/legacy_desktop.PENDING, {'visible':str(self.visible)})
            with self.assertRaisesRegex(ValueError, 'Helene 4'):
                downloads.redirect(self.program, [])
            publish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
