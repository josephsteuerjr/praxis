"""Replacing an extraction must change code, not the roster or memory."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import (desktop_layout as layout, desktop_supervisor, first_start,
                          package_notice, portable_seed, program_state, python_platform)
from localharness.python_controller import Controller
import windows_start
import python_app


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())


def snapshot(folder):
    return {p.relative_to(folder): p.read_bytes() if p.is_file() else None for p in folder.rglob('*')}


class DesktopSwap(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.user = self.base/'user'
        self.home = self.user/'Helene'
        self.folder = self.home/'desktop'
        self.data = self.home/'data'
        self.peer = self.home/'agents'/'test-01'/'data'
        self.places = first_start.Places(self.user, (), (), self.base/'downloads')
        for mock in (patch.object(layout, 'home', return_value=self.home),
                     patch.object(first_start.Places, 'current', return_value=self.places),
                     patch.dict(os.environ, HOME=str(self.user), USERPROFILE=str(self.user)),
                     patch.object(portable_seed, 'launch', side_effect=AssertionError('unexpected redirect'))):
            mock.start()
            self.addCleanup(mock.stop)

    def extract(self, name, version):
        root = self.base/name/'Helene'
        put(root/'python-app.json', dict(format='helene-python-app.v1', delivery='portable',
            desktop_profile=layout.FORMAT, target=python_platform.runtime_target(), version=version))
        for path in ('app/python_app.py', 'app/windows_start.py', 'app/deskapp.py', 'app/localharness/runner.py',
                     'tree/agent.py', 'runtime/python.exe', 'runtime/pythonw.exe', 'runtime/bin/python3'):
            put(root/path, version.encode())
        return root

    def configure(self):
        for n, (folder, data) in enumerate(((self.folder, self.data), (self.folder/'agents/test', self.peer))):
            put(data/'memory/groups/sample.jsonl', b'user data '+bytes([48+n]))
            put(folder/'helene.json', dict(tree=str(data), mode='local', setup_complete=True,
                port=8100+n, model={'model':'fixture'}, agent={'name':['Main','Test'][n]},
                app='old/app', python='old/python', runner='old/runner', code='old/tree'))
        put(self.folder/'agent-default.json', {'id':'test'})
        put(self.folder/'window-preferences.json', {'draft':'keep me'})

    def open(self, root, version):
        before = snapshot(root)
        with patch.object(layout, '__file__', str(root/'app/localharness/desktop_layout.py')):
            args = ['--root', str(root), '--prepare-only']
            self.assertEqual(python_app.seed_before_imports(args), 0)
            self.assertEqual(windows_start.main(args, places=self.places), 0)
            self.assertEqual(layout.program_for(self.folder), root)
            owner = Controller(root, lambda *_: None)
            self.assertEqual(owner.selected, 'test')
            self.assertEqual(owner.current().tree, self.peer)
            plans = desktop_supervisor._plans(self.folder/'helene.json', session_host=True, desktop_roster=True)
            self.assertEqual(set(plans), {'main', 'test'})
            for agent, (tree, specs) in plans.items():
                self.assertEqual(tree, self.data if agent=='main' else self.peer)
                for role, filename in [('runner','app/localharness/runner.py'), ('channel','app/deskapp.py')]:
                    spec = specs[agent+':'+role]
                    self.assertTrue(Path(spec.argv[0]).is_relative_to(root/'runtime'))
                    self.assertIn(str(root/filename), spec.argv)
                    cfg = Path(spec.env['HELENE_CONFIG'])
                    self.assertTrue(cfg.is_relative_to(self.folder))
                    self.assertEqual(Path(package_notice.read(cfg)['code']), root/'tree')
                    self.assertEqual((root/filename).read_bytes(), version.encode())
                    self.assertTrue(spec.log.is_relative_to(tree))
            self.assertEqual(package_notice.read(self.folder/'window-preferences.json')['draft'], 'keep me')
            self.assertTrue(program_state.directory(root,'webview').is_relative_to(self.folder))
            self.assertTrue(python_app.startup_log(root).is_relative_to(self.folder))
            package_notice.observe(self.data,root,{})
            self.assertEqual(snapshot(root),before)
            self.assertFalse((self.user/'.praxis-desktop').exists())

    def test_change_both_directions_even_after_broken_copy(self):
        a = self.extract('А', '4.0.0')
        b = self.extract('Б', '4.1.0')
        self.configure()
        self.open(a,'4.0.0')
        original = package_notice.read(self.folder/'portable-program.json')['profiles']
        self.open(b,'4.1.0')
        self.assertEqual(package_notice.pending(self.data)['from_version'], '4.0.0')
        put(self.peer/'memory/groups/sample.jsonl',b'written on B')
        shutil.rmtree(b/'runtime')
        put(b/'app/python_app.py', b'raise RuntimeError()')
        self.open(a,'4.0.0')
        self.assertEqual(package_notice.pending(self.data)['from_version'], '4.1.0')
        self.assertEqual(package_notice.read(self.folder/'portable-program.json')['profiles'],original)
        self.assertEqual((self.peer/'memory/groups/sample.jsonl').read_bytes(),b'written on B')
        shutil.rmtree(a)
        shutil.rmtree(b)
        self.open(self.extract('fresh folder','4.0.0'),'4.0.0')
        self.assertEqual((self.data/'memory/groups/sample.jsonl').read_bytes(),b'user data 0')

    def test_package_notice_for_imported_tree_only(self):
        import hashlib
        from localharness import legacy_desktop
        root = self.extract('fresh', '4.0.0')
        old = self.user/'.praxis-desktop/windows-x86_64/program'
        put(self.folder/legacy_desktop.RECORD/'receipt.json', dict(format=legacy_desktop.FORMAT,
            slot='windows-x86_64', program='program', trees=[str(self.data)]))
        for data in (self.peer, self.data):
            put(data/'memory/.state/package-version.json', dict(version='3.10.0',
                scope=hashlib.sha256(str(old).encode()).hexdigest()))
            package_notice.observe(data, root, {})
        self.assertIsNone(package_notice.pending(self.peer))
        self.assertEqual(package_notice.pending(self.data)['from_version'], '3.10.0')

    def test_stop_and_observer_never_import(self):
        root = self.extract('A','4.0.0')
        for args in (['--panic'], ['--session-job','ignored']):
            self.assertIsNone(python_app.seed_before_imports(['--root',str(root),*args]))
        self.assertFalse(self.home.exists())

    def test_no_profile_inside_extraction_or_hidden_launch(self):
        for name in ('user', 'user/Helene/inside', 'user/.praxis-desktop/slot'):
            root = self.extract(name, '4.0.0')
            before = snapshot(root)
            with self.assertRaises(ValueError): layout.prepare(root)
            self.assertEqual(snapshot(root), before)

    def test_server_uses_its_own_layout(self):
        root = self.extract('server','4.0.0')
        put(root/'python-app.json',dict(package_notice.read(root/'python-app.json'),server=True))
        self.assertEqual(layout.state(root),root)
        self.assertFalse(self.home.exists())
