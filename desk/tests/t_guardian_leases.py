"""A neighbour's long-lived role must not retain an offline profile's flock."""
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
from threading import Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import desktop_supervisor as supervisor, posix_process


class GuardianLeases(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root)))
        self.a, self.b = self.root / 'a', self.root / 'b'
        self.a.mkdir()
        self.b.mkdir()

    def test_explicit_tree_overrides_ambient_without_changing_worker_environment(self):
        from localharness import darwin_process
        for platform, child in (('linux', posix_process.PosixChild), ('darwin', darwin_process.DarwinChild)):
            with self.subTest(platform=platform), patch.object(sys, 'platform', platform), \
                    patch.dict(posix_process._LEASES, {str(self.a): 40, str(self.b): 41}, clear=True), \
                    patch('subprocess.Popen') as launch, patch.object(child, '_send') as send, \
                    patch.object(child, '_message') as message:
                ambient = {'HELENE_TREE': str(self.a)}
                for env, scope, expected in (
                    ({}, {'lease_tree': self.b}, (41,)),
                    (ambient, {'lease_tree': self.b}, (41,)),
                    (ambient, {'helper_tree': self.b}, (41,)),
                    (ambient, {'helper_tree': self.root}, ()),  # offline
                    (ambient, {}, (40,)),
                    ({}, {}, (40, 41)),  # whole-owner callers
                ):
                    replies = [{'state': 'ready'}, {'state': 'started', 'pid': 12}]
                    if platform == 'darwin':
                        replies.insert(1, {'state': 'prepared', 'pid': 12})
                    message.side_effect = replies
                    send.reset_mock()
                    child.spawn(['fixture'], cwd=self.b, env=dict(env), log='unused',
                                stopped=lambda: False, **scope)
                    self.assertEqual(launch.call_args.kwargs['pass_fds'], expected)
                    self.assertEqual(send.call_args_list[0].args[0]['env'], env)
                launch.reset_mock()
                with self.assertRaisesRegex(RuntimeError, 'no held tree lease'):
                    child.spawn(['fixture'], cwd=self.root, env={}, log='unused',
                                stopped=lambda: False, lease_tree=self.root)
                launch.assert_not_called()

    def test_profile_commands_scope_their_helpers(self):
        from localharness import python_desktop_commands as commands
        agent = SimpleNamespace(tree=self.b, config=self.b / 'helene.json')
        agent.config.write_text('{}')
        owner = SimpleNamespace(root=self.root, current=lambda: agent, background=Mock(), helper=Mock())
        commands.invoke(owner, 'telegram_account', {'step': 'fixture'})
        self.assertEqual(owner.helper.call_args.kwargs['helper_tree'], self.b)
        commands.invoke(owner, 'voice_fetch', {'kind': 'speak', 'model': 'xtts'})
        self.assertEqual(owner.background.call_args.kwargs['helper_tree'], self.b)

    @unittest.skipUnless(sys.platform.startswith('linux') or sys.platform == 'darwin', 'POSIX guardians')
    def test_maintenance_releases_and_readmits_only_the_selected_agent(self):
        from localharness.python_controller import Controller
        controller = Controller.__new__(Controller)
        controller.root, controller.lock, controller.stop = self.root, RLock(), Event()
        controller.exiting, controller.helpers = False, []
        config = self.root / 'helene.json'
        config.write_text('{}')
        stop, commands = Event(), Queue()
        maintenance = SimpleNamespace(offline=None)
        peer_roles = ('channel', 'runner', 'relay', 'codex_voice', 'xtts')
        argv = (sys.executable, '-I', '-B', '-c', 'import time; time.sleep(120)')

        def group(agent, tree, roles):
            specs = {}
            for role in roles:
                env = {'HELENE_TREE': str(tree)} if role in ('channel', 'runner') else {}
                specs[f'{agent}:{role}'] = supervisor.Spec(role, argv, tree, env, tree / (role+'.log'), 0)
            return tree, specs

        roster = {'main': group('main', self.a, ('channel', 'runner')),
                  'peer': group('peer', self.b, peer_roles)}
        commands.put('start')
        snapshots = []

        def observe(status):
            agents = status['agents']
            self.assertEqual(status['ack'], ('start', 'offline', 'resume')[len(snapshots)])
            self.assertCountEqual(agents['peer']['pids'], peer_roles)
            if snapshots:
                self.assertEqual(agents['peer']['pids'], snapshots[0]['peer']['pids'])
            snapshots.append(agents)
            if status['ack'] == 'offline':
                self.assertNotIn('main', agents)
                with supervisor._tree_hold(self.a) as clean:
                    clean()  # the helper must be able to acquire the retired tree
                maintenance.offline = None
                commands.put('resume')
            else:
                self.assertCountEqual(agents['main']['pids'], ('channel', 'runner'))
                if status['ack'] == 'start':
                    download = controller.background(argv, self.b / 'download.log',
                                                     {'HELENE_TREE': str(self.a)}, helper_tree=self.b)
                    self.addCleanup(download.stop)
                    maintenance.offline = 'main'
                    commands.put('offline')
                else:
                    self.assertIsNone(controller.helpers[0].poll())
                    controller.helpers[0].stop()
                    self.assertNotEqual(agents['main']['pids'], snapshots[0]['main']['pids'])
                    stop.set()

        with patch.object(supervisor.owner_stop, 'stopped', return_value=False), \
                patch.object(supervisor, '_plans', side_effect=lambda *a, **k: dict(roster)), \
                patch.object(supervisor, '_port_busy', return_value=False):
            supervisor.run(config, stop=stop, commands=commands, desktop_roster=True,
                           status_nonce='a'*32, maintenance=maintenance, status_observer=observe)
        self.assertEqual(len(snapshots), 3)
        for tree in (self.a, self.b):
            with supervisor._tree_hold(tree) as clean:
                clean()


if __name__ == '__main__':
    unittest.main(verbosity=2)
