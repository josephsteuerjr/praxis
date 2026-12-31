"""The active local window sees progress before the heartbeat, never for another PID."""
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import owner_stop, python_desktop_commands as commands, session_host
from localharness.package_notice import read, write


class UpgradeWindow(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.agent = SimpleNamespace(id='second', tree=root/'data', config=root/'helene.json',
                                     enabled=True, conflict='')
        write(self.agent.config, {'mode': 'local'})
        self.note = self.agent.tree/'memory/.state/life-upgrade.json'
        self.state = {'roles': ['runner'], 'pids': {'runner': 42}, 'startup': {'state': 'starting'}}
        self.owner = SimpleNamespace(current=lambda: self.agent, error='', selection=lambda _: nullcontext(),
                                     status=lambda: {'agents': {'second': self.state}})
        self.owner.invoke = lambda command, args: commands.invoke(self.owner, command, args)
        self.stopped = self.enterContext(patch.object(owner_stop, 'stopped', return_value=False))

    def test_native_progress_is_scoped_and_never_promotes_startup(self):
        status = lambda: self.owner.invoke('owner_state', {})['startup']
        progress = {'state': 'running', 'percent': 38, 'stage': 'backup'}
        write(self.note, dict(progress, pid=41))
        self.assertEqual(status(), {'state': 'starting'})
        write(self.note, dict(progress, pid=42, detail='private'))
        self.assertEqual(status(), {'state': 'starting', 'memory_upgrade': progress})
        self.assertEqual(self.state['startup'], {'state': 'starting'})
        self.note.unlink()
        self.assertEqual(status(), {'state': 'starting'})

    def test_only_local_window_can_request_a_retry_for_its_selected_profile(self):
        host = object.__new__(session_host.Host)
        host.root, host.owner, host.stop = self.agent.config.parent, self.owner, threading.Event()
        host.observers = {'window': {'agent': 'second'}}
        self.enterContext(patch.object(session_host.agents, 'find', return_value=self.agent))
        def retry(**overrides):
            call = dict(agent='second', observer='window', command='memory_upgrade_retry',
                        arguments={'agent_id': 'second'})
            return host.dispatch('invoke', {**call, **overrides})['ok']
        self.state['startup']['state'] = 'ready'
        write(self.note, {'pid': 42, 'state': 'failed', 'percent': 0, 'stage': 'deferred'})
        self.assertEqual(self.owner.invoke('owner_state', {})['startup']['memory_upgrade']['state'], 'failed')
        self.assertFalse(retry(presentation='miniapp'))
        self.assertFalse(retry(observer='detached'))
        self.assertFalse(retry(arguments={'agent_id': 'other'}))
        self.stopped.return_value = True
        self.assertFalse(retry())
        self.stopped.return_value = False
        write(self.agent.config, {'mode': 'remote'})
        self.assertFalse(retry())
        write(self.agent.config, {'mode': 'local'})
        self.assertEqual(read(self.note)['state'], 'failed')
        self.assertTrue(retry())
        self.assertEqual(read(self.note)['state'], 'retry')
        self.assertFalse(retry())
        self.assertNotIn('memory_upgrade', self.owner.invoke('owner_state', {})['startup'])


if __name__ == '__main__':
    unittest.main()
