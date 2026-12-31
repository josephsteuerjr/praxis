"""Exercise the two real entry gates without touching an OS profile or opening UI."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import portable_seed as seed, session_exit, session_host, first_start
import python_app
import windows_start


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(value, bytes):
        value = json.dumps(value).encode()
    path.write_bytes(value)


def snapshot(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


def release(root, target='windows-x86_64', version='3.10.0'):
    put(root/'python-app.json', {'format':'helene-python-app.v1', 'delivery':'portable',
        'portable_seed':seed.FORMAT, 'version':version, 'target':target})
    for name in ('app/python_app.py', 'app/windows_start.py', 'runtime/pythonw.exe',
                 'runtime/bin/python3', 'tree/agent.py', 'helene.exe', 'helene',
                 'Helene.app/Contents/MacOS/Helene'):
        put(root/name, name.encode())
    (root/'helene').chmod(0o755)
    put(root/seed.INVENTORY, {'format':'helene-python-program-files.v1', 'version':version,
                             'files':snapshot(root)})
    return root


class Seed(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base/'user'
        self.home.mkdir()
        self.data = self.home/('Helene/data' if os.name == 'nt' else 'Helene')
        self.root = release(self.base/'Downloads'/'Helene 3.10.0'/'Helene')
        for mock in (patch.object(seed, '_profile', return_value=self.home),
                     patch.object(seed, '__file__', str(self.root/'app/localharness/portable_seed.py')),
                     patch.object(first_start.Places, 'current', side_effect=AssertionError('OS folder lookup'))):
            mock.start()
            self.addCleanup(mock.stop)

    def test_new_and_same_zip_reopen_only_the_live_generation(self):
        put(self.root/'unknown.txt', b'not part of this archive')
        packed = snapshot(self.root)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(seed.prepare, (self.root, self.root))
        self.assertEqual(first, second)
        self.assertEqual(first, seed.current())
        self.assertFalse((first/'unknown.txt').exists())
        self.assertFalse((first/'tree/agent.py').samefile(self.root/'tree/agent.py'))
        if os.name != 'nt':
            self.assertTrue(os.access(first/'helene', os.X_OK))
        for name in ('helene.json', 'agent-default.json', 'window-preferences.json',
                     'agents/peer/helene.json', 'agents/peer/kit-birth.json',
                     'agents/peer/skills-seed/note.md', 'agents/peer/soul-seed.md',
                     'tree/agent.py', 'app/python_app.py'):
            put(first/name, b'authored: ' + name.encode())
        put(self.data/'owner-stop.json', {'id':'still-stopped'})
        before = snapshot(self.home)
        self.assertEqual(seed.prepare(self.root), first)
        self.assertEqual(seed.prepare(first), first)
        self.assertEqual(snapshot(self.root), packed)
        shutil.rmtree(self.root)
        for version in ('3.10.0', '3.10.1'):
            fresh = release(self.base/version/'Helene', version=version)
            self.assertEqual(seed.prepare(fresh), first)
            self.assertNotIn('helene.json', snapshot(fresh))
        self.assertEqual(snapshot(self.home), before)

    def test_seed_publication_crash_does_not_replace_the_program(self):
        with patch.object(seed, '_publish', side_effect=OSError('power loss')):
            with self.assertRaises(OSError):seed.prepare(self.root)
        self.assertIsNone(seed.current())
        with patch.object(seed, '_copy', side_effect=AssertionError('do not copy again')):
            program = seed.prepare(self.root)
        self.assertEqual(seed.current(), program)
        (program/seed.MARKER).unlink()
        with self.assertRaises(ValueError):seed.prepare(self.root)
        self.assertTrue(program.exists())

    def test_bad_extraction_is_never_bound(self):
        put(self.root/'tree/agent.py', b'truncated')
        with self.assertRaises(ValueError):seed.prepare(self.root)
        self.assertIsNone(seed.current())
        self.assertFalse((seed._home(self.root)/'program').exists())
        self.assertFalse(list(self.home.rglob('.copy-*')))
        put(self.root/'tree/agent.py', b'tree/agent.py')
        self.assertTrue(seed.managed(seed.prepare(self.root)))

    def test_extracting_over_the_default_data_home_is_not_disposable(self):
        unsafe = release(self.home/'Helene')
        before = snapshot(unsafe)
        with self.assertRaises(ValueError):seed.prepare(unsafe)
        self.assertEqual(snapshot(unsafe), before)
        self.assertIsNone(seed.current())

    def test_long_payload_paths_survive_in_both_homes(self):
        name = 'verification/repository/' + 'long path ю/' * 24 + 'fixture.txt'
        body = b'deep fixture'
        put(seed.Path(self.root)/name, body)
        inventory = json.loads((self.root/seed.INVENTORY).read_bytes())
        inventory['files'][name] = hashlib.sha256(body).hexdigest()
        put(self.root/seed.INVENTORY, inventory)
        self.addCleanup(shutil.rmtree, seed.wide(self.base))
        self.assertEqual((seed.prepare(self.root)/name).read_bytes(), body)

    def test_only_confirmed_private_switch_updates_pointer(self):
        old = seed.prepare(self.root)
        new = release(old.parent/'Helene 3.10.1'/'Helene', version='3.10.1')
        put(new/'python-migration.json', {'state':'prepared'})
        self.assertEqual(seed.prepare(new), new)
        self.assertEqual(seed.prepare(self.root), old)
        self.assertFalse(seed.activate(self.root, previous=old))
        with self.assertRaises(ValueError):seed.activate(new, previous=self.root)
        self.assertEqual(seed.current(), old)
        self.assertTrue(seed.activate(new, previous=old))
        shutil.rmtree(old)
        self.assertTrue(seed.activate(new, previous=old))
        self.assertEqual(seed.prepare(self.root), new)
        self.assertEqual(seed.current(), new)
        self.assertIsNone(seed.previous(new))
        self.assertEqual(json.loads((new.parent.parent/'active.json').read_bytes())['program'],
                         'Helene 3.10.1/Helene')

    def test_prior_session_survives_partial_setup_and_discarded_zip(self):
        old = release(self.base/'old', version='3.9.0')
        put(old/'helene.json', {'tree':str(self.data)})
        put(self.data/'memory/.control/desktop-session.json', {'format':session_host.FORMAT,
            'program':str(old), 'tree':str(self.data), 'state':'exited'})
        active = seed.prepare(self.root)
        put(active/'helene.json', {'tree':str(self.data)})
        shutil.rmtree(self.root)
        self.assertEqual(seed.previous(active), old)
        self.assertTrue((old/'helene.json').is_file())

    def test_distinct_exit_receipts_do_not_choose_a_winner(self):
        for number in (1, 2):
            old = release(self.base/str(number), version='3.9.0')
            put(old/'helene.json', {'tree':str(self.data)})
            put(session_exit.profile_path(old, self.data), {'format':session_exit.FORMAT, 'program':str(old)})
        with self.assertRaises(ValueError):seed.prepare(self.root)
        self.assertIsNone(seed.current())

    def test_explicit_posix_connect_selects_roster_and_catches_profile_switch(self):
        program = seed.prepare(self.root)
        old = release(self.base/'legacy', version='3.9.0')
        selected = self.base/'external profile'
        put(old/'helene.json', {'tree':str(selected)})
        put(selected/'memory/.control/desktop-session.json', {'format':session_host.FORMAT,
            'program':str(old), 'tree':str(selected), 'state':'exited'})
        put(program/'helene.json', {'setup_complete':False, 'tree':str(self.data)})
        self.assertIsNone(seed.previous(program))
        self.assertIsNone(seed.connect_previous(program, self.data))
        self.assertEqual(seed.connect_previous(program, selected), old)
        self.assertTrue(seed.connected(program))
        self.assertEqual(seed.previous(program), old)
        moved = self.base/'retained'
        selected.rename(moved)
        selected.mkdir()
        with self.assertRaises(ValueError):seed.previous(program)
        self.assertTrue((moved/'memory/.control/desktop-session.json').is_file())

    def test_cold_sibling_requires_exact_receipt_and_an_existing_agent(self):
        old = release(self.base/'Downloads'/'Helene 3.9.0'/'Helene', version='3.9.0')
        put(old/'helene.json', {'tree':str(self.data), 'setup_complete':False})
        put(first_start.receipt(old), {'format':first_start.FORMAT, 'state':'completed',
            'data':str(self.data), 'completed_at':'2026-03-16T00:00:00+00:00'})
        self.data.mkdir(parents=True)
        self.assertIsNone(seed._prior(self.root))
        put(old/'helene.json', {'tree':str(self.data), 'setup_complete':True})
        self.assertEqual(seed._prior(self.root), old)

    def test_returned_profile_keeps_exact_owner_binding(self):
        old = release(self.base/'legacy', version='3.9.0')
        returned = self.base/'retained'/'roots'/'data'
        put(old/'helene.json', {'tree':str(returned)})
        put(self.data/'memory/.control/desktop-session.json', {'format':session_host.FORMAT,
            'program':str(old), 'tree':str(self.data), 'state':'exited'})
        with self.assertRaises(ValueError):seed.prepare(self.root)
        put(self.data/'memory/.state/server-transfer.json', {'id':'move', 'phase':'returned-retired'})
        put(returned/'memory/.state/server-transfer.json', {'id':'move',
            'returned':{'previous_data':str(self.data)}})
        self.assertEqual(seed.previous(seed.prepare(self.root)), old)

    def test_existing_installations_and_admitted_operations_are_not_seeded(self):
        for name in ('helene.json','python-migration.json','bootstrap-seed.json',
                     'portable-program.json','.helene/portable-stage/binding.json'):
            root = release(self.base/'test'/name.replace('/', '_'))
            put(root/name, {})
            self.assertEqual(seed.prepare(root), root)
        with patch.object(seed, 'prepare', side_effect=AssertionError('no installation')):
            for args in (['--panic'], ['--migration','trial'], ['--session-job','control']):
                self.assertIsNone(python_app.seed_before_imports(['--root', str(self.root), *args]))
            with patch.object(windows_start, 'ordinary', return_value=0):
                self.assertEqual(windows_start.main(['--root', str(self.root), '--panic']), 0)
        self.assertFalse((self.home/seed.BASE).exists())

    def test_native_entries_preserve_arguments_and_reach_private_process(self):
        for platform, target in [('win32','windows-x86_64'), ('darwin','macos-arm64'),
                                 ('darwin','macos-x86_64'), ('linux','linux-x86_64')]:
            root = release(self.base/target/'Helene', target)
            args = ['--root', str(root), '--prepare-only']
            with patch.object(seed, 'launch', return_value=77) as launch:
                main = windows_start.main if platform == 'win32' else python_app.seed_before_imports
                self.assertEqual(main(args), 77)
                active = seed.prepare(root)
                launch.assert_called_once_with(active, ['--prepare-only'])
                args[1] = str(active)
                with patch('localharness.bootstrap_ready.signal') as signal:
                    self.assertEqual(main(args), 0)
                    signal.assert_called_once_with()

    def test_reentry_uses_the_native_launcher_and_propagates_readiness(self):
        active = seed.prepare(self.root)
        flags = ['--agent', 'peer', '--launch-intent', 'manual']
        with patch.object(sys, 'platform', 'win32'), patch('localharness.bootstrap_ready.attach') as attach, \
             patch('localharness.bootstrap_ready.signal') as ready, patch.object(seed.subprocess, 'run') as run:
            run.return_value.returncode = 1
            self.assertEqual(seed.launch(active, flags), 1)
            attach.assert_called_once_with()
            run.assert_called_once_with([str(active/'helene.exe'), *flags], cwd=active)
            ready.assert_called_once_with(failed=True)
        for platform, name in [('darwin','Helene.app/Contents/MacOS/Helene'), ('linux','helene')]:
            path = str(active/name)
            with patch.object(sys, 'platform', platform), patch.object(os, 'chdir') as cd, \
                 patch.dict(os.environ, {'LD_LIBRARY_PATH':'/usr/lib:/other'}), patch.object(os,'execv') as start:
                seed.launch(active, flags)
                cd.assert_called_once_with(active)
                start.assert_called_once_with(path, [path, *flags])


if __name__ == '__main__':
    unittest.main()
