"""A Stop that proves its unit extinct answers its own receipt.

On Windows a bound unit is stopped through its exact Job. The proof that the tree is extinct
was written and the control answer said `settled`, while the Stop's own receipt stayed
`pending` (or an earlier `unresolved`) for as long as the unit existed: on 06.12.2026 the
owner's live tree held four such receipts. The receipt is one of the subjects a proof is
bound to, so it is answered before they are taken; a write after the proof invalidates it.

Real Forge journals and the custody module. The Job is a fixture, so the module runs on any
platform: Forge sees the Windows `os.name`, the host identity and the Job census are fixed.
"""
import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import forge
import forge_recovery
import forge_windows_custody as custody

OUTCOME = 'Windows process tree extinct; historical outcome retained'


class _WindowsOS:
    """`os` as Forge's module sees it on Windows: only the name differs."""
    name = 'nt'

    def __getattr__(self, key):
        return getattr(os, key)


def files(directory):
    return {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file() and p.name != 'liveness.json'}


class StopReceipt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'workspace'; self.root.mkdir()
        for name, value in [('BASE', self.base), ('STATE_DIR', self.base / 'memory/.forge'),
                            ('TASKS_DIR', self.base / 'memory/.forge/tasks'), ('REPO', self.base)]:
            patch = mock.patch.object(forge, name, value); patch.start(); self.addCleanup(patch.stop)
        for patch in (mock.patch.object(forge, 'os', _WindowsOS()),
                      mock.patch.object(forge_recovery, 'windows_custody', return_value=custody),
                      mock.patch.object(custody, 'host_identity', return_value='fixture-host'),
                      mock.patch.object(custody, 'stop_job', return_value='job_absent'),
                      mock.patch.object(forge, '_proc_started_at', return_value='fixture-birth')):
            patch.start(); self.addCleanup(patch.stop)
        self.tid = 'code-stop-receipt'
        forge._save_task({'id': self.tid, 'root': str(self.root), 'scope': 'self',
                          'status': 'active', 'goal': 'the Stop answers its own receipt'})

    def bound(self, name='agent-bound', kind='agents', *, stop=None, result=None):
        """A unit launched under a Job whose process has not been seen since."""
        d = forge._unit_dir(self.tid, kind, name)
        d.mkdir(parents=True)
        forge._atomic_json(d / 'request.json', {
            'id': name, 'task_id': self.tid, 'root': str(self.root), 'scope': 'self',
            'created': forge._now(), 'status': 'running', 'role': 'worker',
            'supervisor_pid': 2147483000, 'supervisor_started_at': 'fixture-birth'})
        if result is not None:
            forge._atomic_json(d / 'result.json', result)
        if stop is not None:
            forge._atomic_json(d / 'stop.json', stop)
        process = SimpleNamespace(pid=2147483000, custody_identity=lambda: {
            'kind': 'windows-job', 'job_name': custody.new_job_name()})
        custody.bind(forge, d, process)
        return d

    def test_agent_stop_answers_its_own_receipt_inside_the_proof(self):
        d = self.bound()
        result = forge.control(self.tid, 'stop', d.name)
        self.assertEqual(result['status'], 'settled', result)
        receipt = forge._read_json(d / 'stop.json')
        self.assertEqual((receipt['state'], receipt['requested_by'], receipt['target']),
                         ('settled', 'root', d.name))
        self.assertEqual((receipt['note'], receipt['result_sha256']), (OUTCOME, ''))
        row = forge._unit_state(d)
        self.assertEqual((row['status'], row['custody_recovered']), ('lost', True))
        # The settled receipt is what the proof is bound to, not something written over it.
        proof = forge._read_json(d / custody.FILE)
        self.assertEqual(proof['subjects']['stop.json'],
                         hashlib.sha256((d / 'stop.json').read_bytes()).hexdigest())
        self.assertEqual(proof['actor'], 'coding_control.stop')
        self.assertIsNotNone(forge_recovery.read_recovery(d))
        self.assertTrue(forge._writer_ended(d))
        self.assertEqual(forge._shared_writer_reason(self.tid, ''), '')

    def test_result_present_at_the_stop_stays_and_names_itself_in_the_receipt(self):
        d = self.bound(result={'status': 'done', 'finished': forge._now()})
        raw = (d / 'result.json').read_bytes()
        self.assertEqual(forge.control(self.tid, 'stop', d.name)['status'], 'settled')
        receipt = forge._read_json(d / 'stop.json')
        self.assertEqual(receipt['state'], 'settled')
        self.assertEqual(receipt['result_sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual((d / 'result.json').read_bytes(), raw)
        row = forge._unit_state(d)
        self.assertEqual((row['status'], row['custody_recovered']), ('done', True))

    def test_earlier_unresolved_stop_keeps_its_request_and_gets_its_answer(self):
        asked = {'state': 'unresolved', 'requested_at': '2026-11-01T00:00:00+00:00',
                 'requested_by': 'root', 'target': 'agent-old', 'note': 'tree exit unproven'}
        d = self.bound('agent-old', stop=dict(asked))
        self.assertEqual(forge._unit_state(d)['status'], 'unknown', 'an unproven Stop is not buried by a later request')
        self.assertEqual(forge.control(self.tid, 'stop', d.name)['status'], 'settled')
        receipt = forge._read_json(d / 'stop.json')
        self.assertEqual({k: receipt[k] for k in ('requested_at', 'requested_by', 'target')},
                         {k: asked[k] for k in ('requested_at', 'requested_by', 'target')})
        self.assertEqual((receipt['state'], receipt['note']), ('settled', OUTCOME))
        self.assertTrue(forge._unit_state(d)['custody_recovered'])

    def test_recovered_unit_is_never_written_again(self):
        d = self.bound()
        forge.control(self.tid, 'stop', d.name)
        before = files(d)
        again = forge.control(self.tid, 'stop', d.name)
        self.assertEqual(again['status'], 'settled')
        self.assertEqual(files(d), before, 'a later Stop returns the proof and touches nothing')

    def test_command_and_check_stops_answer_their_receipts_too(self):
        command = self.bound('proc-old', 'processes', stop={'state': 'unresolved', 'note': 'command tree unproven'})
        check = self.bound('verify-old', 'verifications', stop={'state': 'pending', 'requested_by': 'root'})
        self.assertIn(OUTCOME, forge.process(self.tid, 'stop', process_id=command.name))
        self.assertIn(OUTCOME, forge.verify(self.tid, 'stop', verification_id=check.name))
        for d in (command, check):
            self.assertEqual(forge._read_json(d / 'stop.json')['state'], 'settled', d.name)
            self.assertTrue(forge._unit_state(d)['custody_recovered'], d.name)

    def test_a_proof_asked_outside_a_stop_leaves_the_receipt_as_history(self):
        d = self.bound(stop={'state': 'pending', 'requested_by': 'root'})
        self.assertIn(OUTCOME, forge._windows_stop(d))
        self.assertEqual(forge._read_json(d / 'stop.json')['state'], 'pending')
        self.assertTrue(forge._unit_state(d)['custody_recovered'])
        # Only a Stop answers it; the proof then binds the answer.
        forge.control(self.tid, 'stop', d.name)
        self.assertEqual(forge._read_json(d / 'stop.json')['state'], 'pending',
                         'an already recovered unit is history, receipt included')

    def test_damaged_receipt_neither_blocks_the_proof_nor_is_rewritten(self):
        d = self.bound()
        (d / 'stop.json').write_text('{not json', encoding='utf-8')
        self.assertEqual(forge.control(self.tid, 'stop', d.name)['status'], 'settled')
        self.assertEqual((d / 'stop.json').read_text(encoding='utf-8'), '{not json')
        self.assertTrue(forge._unit_state(d)['custody_recovered'])

    def test_a_receipt_written_after_the_proof_would_invalidate_it(self):
        d = self.bound(stop={'state': 'pending', 'requested_by': 'root'})
        forge._windows_stop(d)
        self.assertTrue(forge._unit_state(d)['custody_recovered'])
        forge._atomic_json(d / 'stop.json', {'state': 'settled', 'requested_by': 'root', 'note': 'written late'})
        self.assertFalse(forge._unit_state(d).get('custody_recovered'),
                         'the receipt is a subject: answering it after the proof breaks the proof')


if __name__ == '__main__':
    unittest.main()
