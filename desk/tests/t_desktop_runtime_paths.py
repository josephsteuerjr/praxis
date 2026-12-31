"""Exercise the two roots without launching a service or touching a live profile."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK))
from deskd import readers, phone_settings, usage
from localharness import (boot, desktop_layout, doctor, fence, operation_diagnostics,
                          program_state, runner, runner_startup, session_host, voice)


class DesktopRuntime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.home = base / 'Helene'
        self.state = self.home / 'desktop'
        self.program = base / 'new extraction'
        self.data = self.home / 'data'
        self.config = self.state / 'helene.json'
        self.peer = self.state / 'agents/second/helene.json'
        self.other = self.home / 'agents/second-unique/data'
        for path in (self.program / 'tree', self.peer.parent, self.data, self.other):
            path.mkdir(parents=True)
        self.write(self.program / 'python-app.json', delivery='portable', desktop_profile=desktop_layout.FORMAT)
        self.write(self.config, tree=str(self.data), code=str(base / 'obsolete/tree'),
                   update={'url': 'https://api.github.com/repos/example/test-package/releases'})
        self.write(self.peer, tree=str(self.other))
        self.enterContext(patch.dict(os.environ, {'HELENE_TREE':'', 'HELENE_CONFIG':'',
            'PRAXIS_DESK_TREE':'', 'HELENE_VOICE_PACK_URL':'', 'HOME':str(base), 'USERPROFILE':str(base)}))
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        for module, name in ((desktop_layout, 'localharness/desktop_layout.py'),
                             (readers, 'deskd/readers.py'), (usage, 'deskd/usage.py')):
            self.enterContext(patch.object(module, '__file__', str(self.program / 'app' / name)))
        self.enterContext(patch.object(boot, '_RESOURCES', self.program / 'app/resources'))

    @staticmethod
    def write(path, **value):
        path.write_text(json.dumps(value), encoding='utf-8')

    def test_channel_defaults_but_does_not_guess_a_missing_tree(self):
        self.assertEqual(readers.config_path(), self.config)
        self.assertEqual(readers.tree(), self.data)
        with patch.dict(os.environ, HELENE_CONFIG=str(self.peer)):
            self.assertEqual(readers.tree(), self.other)
        self.config.unlink()
        with self.assertRaises(RuntimeError):
            readers.tree()
        self.assertFalse((self.program / 'live').exists())

    def test_manual_helpers_map_config_by_tree_and_reject_ambiguity(self):
        self.assertEqual(boot.config_for_tree(self.data), self.config)
        self.assertEqual(boot.config_for_tree(self.other), self.peer)
        self.write(self.peer, tree=str(self.data))
        with self.assertRaises(boot.LayoutError):
            boot.config_for_tree(self.data)
        with self.assertRaises(boot.LayoutError):
            boot.config_for_tree(self.other)
        self.write(self.program / 'python-app.json', server=True)
        self.assertEqual(boot.config_for_tree(self.data), self.data.parent / 'helene.json')

    def test_code_and_clock_use_the_selected_extraction(self):
        config = json.loads(self.config.read_text())
        self.assertEqual(runner._agent_code(self.program, self.config, config), self.program / 'tree')
        (self.data / 'praxis_time.py').write_text('raise AssertionError("data is not code")')
        (self.program / 'tree/praxis_time.py').write_text('def today(): return "selected"')
        self.assertEqual(usage._clock(self.data), ('selected', 'agent'))
        self.assertIn('/example/test-package/releases/', voice._pack_url(self.program, {'version':'4.0.0', 'name':'voice.zip'}))
        self.write(self.program / 'python-app.json', server=True)
        self.assertEqual(runner._agent_code(self.program, self.config, config), Path(config['code']))

    def test_phone_binds_main_and_peer_to_program_not_config_folder(self):
        descriptor = {'program':str(self.program)}
        with patch.object(session_host, 'control_path', return_value=self.state / 'session.json') as control, \
             patch.object(session_host, 'read', return_value=descriptor), \
             patch.object(session_host, 'process_state', return_value='alive'):
            self.assertEqual(phone_settings._owner(self.config, self.data), (descriptor, 'main'))
            self.assertEqual(phone_settings._owner(self.peer, self.other), (descriptor, 'second'))
            control.assert_called_with(self.program)
            with self.assertRaises(phone_settings.SettingsError):
                phone_settings._owner(self.peer, self.data)

    def test_voice_job_resolves_its_own_package_without_pythonpath(self):
        # Exercise the actual direct-script entry without fetching anything.
        self.write(self.config, voice={'recognition': 'codex', 'voice': 'fish'})
        out = subprocess.check_output([sys.executable, '-I', '-B', '-X', 'utf8',
                                      str(DESK / 'localharness/voice.py'), '--tree', str(self.data),
                                      '--config', str(self.config)], cwd=self.data, timeout=30)
        value = json.loads(out)
        self.assertEqual(value['recognition'], 'codex')
        self.assertEqual(value['speech']['voice'], 'fish')

    def test_profile_logs_and_diagnostics_do_not_use_the_extraction(self):
        (self.state / 'helene.log').write_text('owner shell')
        self.assertIn('owner shell', doctor.tail_log(self.program, 'shell'))
        target = operation_diagnostics.record(self.program, 'load', ValueError('test'))
        self.assertEqual(target, operation_diagnostics.location(self.data))
        self.assertEqual(json.loads(target.read_text())['errors'][0]['program'], str(self.program))
        self.assertEqual({p.name for p in self.program.iterdir()}, {'tree', 'python-app.json'})

    def test_uncommitted_receipts_defer_only_their_own_extraction(self):
        receipts = program_state.operation_root(self.program, create=True)
        self.assertTrue(receipts.is_relative_to(self.state))
        self.write(receipts / 'python-migration.json', state='prepared')
        self.assertFalse(runner_startup.committed_program(self.program))
        second = self.program.with_name('another extraction')
        second.mkdir()
        self.write(second / 'python-app.json', delivery='portable', desktop_profile=desktop_layout.FORMAT)
        self.assertTrue(runner_startup.committed_program(second))

    def test_legacy_git_rules_before_first_snapshot_and_on_existing_homes(self):
        ignore = self.home / '.gitignore'
        for initial in (None, 'authored/\n'):
            if initial is not None:
                ignore.write_text(initial)
            with patch.object(boot, 'git_ready', return_value=None):
                boot.seed_git(self.home, {})
            self.assertTrue(boot.protect_profile_git(self.home, self.program))
            rules = ignore.read_text(encoding='utf-8').splitlines()
            for entry in ('/desktop/', '/agents/', '/.desktop-download.json', '/data/owner-stop.json'):
                self.assertEqual(rules.count(entry), 1)
            if initial:
                self.assertIn('authored/', rules)
        self.assertIn('/owner-stop.json', boot.protect_profile_git(self.data))
        self.assertNotIn('/agents/', (self.data / '.gitignore').read_text(encoding='utf-8'))
        self.assertFalse(boot.protect_profile_git(self.other))
        self.assertFalse((self.other / '.gitignore').exists())
        (self.home / '.git').mkdir()
        exposed = subprocess.CompletedProcess([], 0, stdout='desktop/helene.json\n')
        with patch.object(boot, 'git_ready', return_value=True), patch.object(subprocess, 'run', return_value=exposed) as run:
            with self.assertRaises(boot.LayoutError):
                boot.seed_git(self.home, {})
            self.assertEqual(run.call_count, 1)
            self.assertIn('ls-files', run.call_args.args[0])

    def test_git_snapshots_never_index_the_desktop_or_other_agents(self):
        exe = boot.git_ready()
        if not exe:
            self.skipTest('no Git on this host')
        def git(*args):
            return subprocess.check_output([str(exe), '-C', str(self.home), *args], timeout=30)
        self.write(self.home / '.desktop-download.json', marker='fixture')
        self.write(self.data / 'owner-stop.json', marker='fixture')
        self.write(self.data / 'owner-stop.json.resume-1234', marker='fixture')
        self.write(self.other / 'settings.json', fixture=True)
        project = self.home / 'workspace/agents'
        project.mkdir(parents=True)
        (project / 'authored.txt').write_text('ordinary workspace')
        self.assertTrue(boot.seed_git(self.home, {}))
        expected = {b'.gitignore', b'workspace/agents/authored.txt'}
        self.assertEqual(set(git('ls-tree', '-r', '--name-only', 'HEAD').splitlines()), expected)
        (self.home / '.gitignore').write_text('memory/\n')
        self.assertFalse(boot.seed_git(self.home, {}))
        git('add', '-A')
        self.assertEqual(set(git('ls-files').splitlines()), expected)
        git('add', '-f', '--', 'desktop/helene.json')
        with self.assertRaises(boot.LayoutError):
            boot.protect_profile_git(self.home, self.program)
        self.assertIn(b'desktop/helene.json', git('ls-files').splitlines())

    def test_private_nested_roots_in_file_policy_and_mounts(self):
        self.assertIn(self.peer, fence.secret_paths(self.program, self.other, self.peer))
        private = (self.state, self.home / 'agents', self.home / '.desktop-download.json', self.data / 'owner-stop.json')
        fresh = fence.secret_paths(self.program, self.data, self.config)
        self.assertIn(self.data / 'owner-stop.json', fresh)
        self.assertIn(self.config, fresh)
        for path in private:
            self.assertIn(path, fence.secret_paths(self.program, self.home, self.config))
            self.assertTrue(fence.mount_refusal(path, self.program, self.home))
        commands = SimpleNamespace()
        agent = SimpleNamespace(subprocess=subprocess, TOOL_IMPL={}, BASE_TOOLS=[])
        with patch.dict(sys.modules, command_execution=commands), patch.dict(fence.STATE), \
             patch.object(fence, '_shim_workshop'), patch.object(fence, '_open_everything'):
            fence.install(agent, self.home, {'sandbox':{'enabled':False}}, self.config, program_root=self.program)
            self.assertEqual(commands.home_file_policy()['private'], list(map(str, private)))


if __name__ == '__main__':
    unittest.main()
