"""Host deadlines and root-level custody. No daemon, socket or user workspace."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

import forge
import frame_language


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux host subreaper')
class HostDeadline(unittest.TestCase):
    def setUp(self):
        from serverd import hostproc
        self.host = hostproc
        self.unit = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hostproc._write(self.unit / 'request.json', {
            'command': 'touch ran', 'cwd': str(self.unit), 'timeout': 1,
            'tree_contract': hostproc.TREE_CONTRACT})

    def observe(self, event):
        host, unit = self.host, self.unit
        elapsed = 0

        class Observed(host.CommandProcess):
            def __init__(self, *args, **kwargs):
                nonlocal elapsed
                super().__init__(*args, **kwargs)
                if event == 'setup':
                    elapsed = 1

            def poll(self):
                nonlocal elapsed
                code = super().poll()
                if code is not None:
                    if event == 'completion':
                        elapsed = 1
                    elif event == 'late-stop':
                        host._write(unit / 'stop-request.json', {})
                return code

        clock = mock.Mock(wraps=time)
        clock.monotonic.side_effect = lambda: elapsed
        with mock.patch.object(host, 'time', clock), mock.patch.object(host, 'CommandProcess', Observed):
            self.assertEqual(host._supervise(unit), 0 if event == 'late-stop' else 1)
        result = host.poll(unit)
        self.assertEqual(result['tree_exit'], host.tree_receipt(unit))
        # A supervisor lost after settlement but before publication must not
        # allow recovery to change a deadline miss to a pass or vice versa.
        (unit / 'result.json').unlink()
        with mock.patch.object(host, 'same_process', return_value=False):
            recovered = host.poll(unit)
        self.assertTrue(recovered['recovered_from_custodian'])
        for key in ('exit', 'status', 'tree_exit'):
            self.assertEqual(recovered[key], result[key])
        return result

    def test_deadline_before_admission_never_releases_the_gate(self):
        result = self.observe('setup')
        self.assertEqual(result['status'], 'timed_out')
        self.assertTrue(result['tree_exit']['receipt']['stopped'])
        self.assertFalse((self.unit / 'command-custody' / 'admitted').exists())
        self.assertFalse((self.unit / 'ran').exists())

    def test_zero_first_observed_at_deadline_is_not_a_pass(self):
        result = self.observe('completion')
        self.assertEqual((result['status'], result['exit']), ('timed_out', 0))
        self.assertFalse(result['tree_exit']['receipt']['stopped'])
        self.assertTrue((self.unit / 'ran').exists())

    def test_late_stop_does_not_overwrite_a_timely_natural_exit(self):
        result = self.observe('late-stop')
        self.assertEqual((result['status'], result['exit']), ('done', 0))
        self.assertFalse(result['tree_exit']['receipt']['stopped'])


class HostFinish(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.base / 'workspace'
        self.root.mkdir()
        for key, path in [('BASE', self.base), ('STATE_DIR', self.base / 'state'),
                          ('TASKS_DIR', self.base / 'state' / 'tasks')]:
            self.enterContext(mock.patch.object(forge, key, path))
        self.tid = 'hcode-11223344'
        forge._save_task({'id': self.tid, 'scope': 'host', 'status': 'active',
                          'root': str(self.root), 'source_git': str(self.root), 'goal': 'survey'})
        self.enterContext(mock.patch.object(forge.serverd_client, 'workspace_inspect', return_value='{}'))
        self.call = self.enterContext(mock.patch.object(forge.serverd_client, 'call'))
        self.enterContext(mock.patch.object(forge.forge_learning, 'record', return_value={'id': 'test', 'lesson': ''}))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux host broker')
    def test_other_callers_operation_blocks_until_the_broker_confirms_exit(self):
        with mock.patch.object(sys, 'path', [str(Path(__file__).parent / 'serverd'), *sys.path]):
            import brokerops
        self.enterContext(mock.patch.object(brokerops, 'OPERATIONS', self.base / 'ops'))
        unit = brokerops.OPERATIONS / 'op-11223344'
        write = brokerops.hostproc._write
        write(unit / 'meta.json', {'root': str(self.root)})

        def rpc(verb, args):
            self.assertEqual(verb, 'op.list')
            self.assertTrue(args['live_only'])
            return brokerops.op_list(**args)

        self.call.side_effect = rpc
        self.assertEqual(forge._units(self.tid, 'processes'), [])
        for status in ('lost', 'unknown', 'error'):
            with self.subTest(status=status):
                write(unit / 'result.json', {'status': status})
                reply = forge.finish(self.tid, submit=False)
                self.assertEqual(forge.get(self.tid)['status'], 'active')
                self.assertIn(frame_language.text('forge.finish.17', v1=0, v3=0, v5=0), reply)
                self.assertIn(frame_language.text('forge.finish.5'), reply)
                self.assertIn(unit.name, reply)
                self.assertIn(status, forge.get(self.tid)['finish_unknowns'][0])
        write(unit / 'state.json', {'command_identity': {'nonce': 'fixture'}})
        write(unit / 'command-custody' / 'settled.json', {'nonce': 'fixture', 'settled': True,
                                                        'stopped': True, 'exit_code': -9})
        forge.finish(self.tid, submit=False)
        self.assertEqual(forge.get(self.tid)['status'], 'done')

    def test_legacy_terminal_history_does_not_block_finish(self):
        self.call.return_value = {'ok': True, 'operations': [
            {'id': 'old-' + status, 'status': status}
            for status in ('stopped', 'done', 'failed', 'timed_out', 'finished')]}
        forge.finish(self.tid, submit=False)
        self.assertEqual(forge.get(self.tid)['status'], 'done')
