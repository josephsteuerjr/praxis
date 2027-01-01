"""Disposable Windows ZIP roots, actual release bindings and Win32 deletion."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import authored_baseline, code_transition, desktop_layout, desktop_retirement as retirement
from localharness import migration_lifecycle, program_state
from localharness.package_notice import read, write
from localharness.windows_paths import _tool_junction


@unittest.skipUnless(os.name == 'nt', 'Windows desktop handoff')
class Retirement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base/'Helene'
        self.home.mkdir()
        (self.home/'memory').write_bytes(b'owner memory')
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        self.quiet = self.enterContext(patch.object(migration_lifecycle, 'quiescent'))
        self.downloads = self.base/'Downloads'
        self.new = self.downloads/'Helene 4.0.4/Helene'
        self.package(self.new, '4.0.4')

    def tearDown(self):
        self.assertEqual((self.home/'memory').read_bytes(), b'owner memory')
        self.assertEqual((self.new/'helene.exe').read_bytes(), b'4.0.4')

    def package(self, root, version):
        write(root/'python-app.json', {'format':'helene-python-app.v1', 'version':version,
              'target':'windows-x86_64', 'delivery':'portable', 'desktop_profile':desktop_layout.FORMAT})
        for name in ('tree/agent.py', 'app/windows_start.py', 'app/python_app.py', 'helene.exe',
                     'runtime/pythonw.exe', 'runtime/Lib/models/example.py', 'ЛИЦЕНЗИЯ.md'):
            path = root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(version.encode())
        code_transition.seal(root)
        authored_baseline.seal(root)
        write(root/'python-package-files.json', {'format':'helene-python-program-files.v1', 'version':version,
              'source_admission':{'pristine_B_separate':False}, 'files':{
                  path.relative_to(root).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in root.rglob('*') if path.is_file()}})

        self.pin = hashlib.sha256((root/'python-package-files.json').read_bytes()).hexdigest()

    def retire(self, old, **options):
        options.setdefault('expected', retirement.identity(old))
        return retirement.retire(old, self.new, expected_manifest=self.pin, **options)

    def previous(self, name='Helene 4.0.3', *, bound=True):
        old = self.downloads/name
        self.package(old, '4.0.3')
        if bound:
            write(program_state.directory(self.new,'portable-stage')/'binding.json',
                  program_state._binding(old, self.new.parent, 'current'))
        return old

    def test_manual_zip_plain_and_versioned_and_explorer(self):
        for name in ('Helene', 'Helene 4.0.3', 'Portable-Helene-4.0.3/Helene 4.0.3'):
            with self.subTest(name=name):
                old = self.previous(name)
                Path(str(old/'helene.exe')+':Zone.Identifier').write_bytes(b'[ZoneTransfer]\nZoneId=3')
                result = self.retire(old)
                self.assertTrue(result['old_folder_removed'], result)
                self.assertFalse(old.exists())
                self.assertTrue(old.parent.is_dir())

    def test_only_own_empty_version_wrapper(self):
        for number, binding, extra in [(2, False, False), (3, True, True), (4, True, False)]:
            with self.subTest(number=number):
                old = self.previous(f'Helene 4.0.3 ({number})/Helene')
                if binding:
                    write(program_state.directory(old,'portable-stage')/'binding.json',
                          program_state._binding(self.downloads/'previous', old.parent, 'prior'))
                if extra:
                    (old.parent/'mine').write_bytes(b'user')
                self.assertTrue(self.retire(old)['old_folder_removed'])
                self.assertFalse(old.exists())
                self.assertEqual(old.parent.exists(), extra or not binding)
                if extra:
                    self.assertEqual((old.parent/'mine').read_bytes(), b'user')

    def test_unknown_changed_missing_or_locked_preserves_all(self):
        old = self.previous()
        def retained():
            result = self.retire(old)
            self.assertFalse(result['old_folder_removed'])
            self.assertEqual((old/'helene.exe').read_bytes(), b'4.0.3')
        for name in ('mine.txt','tree/author.py','runtime/__pycache__.pyc','app/python_app.py','tree/agent.py'):
            path = old/name
            original = path.read_bytes() if path.exists() else None
            path.write_bytes(b'edit')
            retained()
            self.assertEqual(path.read_bytes(), b'edit')
            path.unlink()
            if original is not None:
                retained()
                path.write_bytes(original)
        (old/'empty').mkdir()
        retained()
        (old/'empty').rmdir()
        with (old/'tree/agent.py').open('rb'):
            retained()
        stream = Path(str(old/'tree/agent.py')+':notes')
        stream.write_bytes(b'notes')
        retained()
        self.assertEqual(stream.read_bytes(), b'notes')

    def test_links_and_redirected_subdirectories(self):
        old = self.previous()
        outside = self.base/'outside'
        os.link(old/'tree/agent.py', outside)
        self.assertFalse(self.retire(old)['old_folder_removed'])
        outside.unlink()
        (old/'tree').rename(outside)
        _tool_junction(old/'tree',outside)
        try:
            self.assertFalse(self.retire(old)['old_folder_removed'])
            self.assertEqual((outside/'agent.py').read_bytes(), b'4.0.3')
            self.assertTrue((old/'helene.exe').exists())
        finally:
            (old/'tree').rmdir()

    def test_rewritten_passport_cannot_reclassify_source_or_profile(self):
        old = self.previous()
        inventory = old/'python-package-files.json'
        for name in ('app/python_app.py', 'tree/agent.py', 'helene.json'):
            original = (old/name).read_bytes() if (old/name).exists() else None
            value = read(inventory)
            stored = inventory.read_bytes()
            (old/name).write_bytes(b'custom')
            value['files'][name] = hashlib.sha256(b'custom').hexdigest()
            write(inventory,value)
            self.assertFalse(self.retire(old)['old_folder_removed'])
            self.assertEqual((old/name).read_bytes(), b'custom')
            if original is not None:
                (old/name).write_bytes(original)
            inventory.write_bytes(stored)

    def test_binding_generation_and_stop(self):
        old = self.previous(bound=False)
        self.assertFalse(self.retire(old)['old_folder_removed'])
        write(program_state.directory(self.new,'portable-stage')/'binding.json',
              program_state._binding(old, self.new.parent, 'current'))
        before = retirement.identity(old)
        self.assertFalse(retirement.retire(old, self.new, expected=before)['old_folder_removed'])
        self.assertFalse(retirement.retire(old, self.new, expected_manifest=self.pin)['old_folder_removed'])
        old.rename(self.downloads/'relocated')
        self.package(old, '4.0.3')
        self.assertFalse(self.retire(old, expected=before)['old_folder_removed'])
        self.assertEqual(self.retire(old, stopped=lambda: True)['reason'], 'stopped')
        self.quiet.side_effect = RuntimeError('busy')
        self.assertFalse(self.retire(old)['old_folder_removed'])
        self.assertEqual((old/'helene.exe').read_bytes(), b'4.0.3')

    def test_directories_pinned_until_commit(self):
        old = self.previous()
        def move():
            for path in (old, old/'tree'):
                with self.assertRaises(PermissionError):
                    path.rename(self.base/'elsewhere')
            return True
        self.assertEqual(self.retire(old, stopped=move)['reason'], 'stopped')
        old.rename(self.base/'elsewhere')  # No pins remain on cancellation.

    def test_late_arrival_and_replaced_member_survive(self):
        old = self.previous()
        def arrival():
            (old/'mine').write_bytes(b'late')
            (old/'tree/agent.py').write_bytes(b'late change')
            return False
        self.assertEqual(self.retire(old, stopped=arrival),
                         {'old_folder_removed': False, 'reason': 'cleanup_incomplete'})
        self.assertEqual((old/'mine').read_bytes(), b'late')
        self.assertEqual((old/'tree/agent.py').read_bytes(), b'late change')


if __name__ == '__main__':
    unittest.main()
