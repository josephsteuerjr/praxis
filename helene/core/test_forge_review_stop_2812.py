"""Stop between a review note and publication. Offline SDK; no OS signals."""
import hashlib
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import forge
import forge_outcome
import forge_review as review
import forge_review_windows as windows
import forge_review_worker
import forge_runtime as rt
import forge_worker
import test_forge_review_packing as packing
import work_receipts


class WriterGone(BaseException):
    """Leave the journal without going through the worker's error publisher."""


class ReviewStop(unittest.TestCase):
    def setUp(self):
        self.worker = packing.Packing()
        self.worker.setUp()
        self.addCleanup(self.worker.doCleanups)
        self.enterContext(patch.object(forge, '_kill_tree', side_effect=AssertionError('no signals')))
        self.worker.start()
        self.unit = self.worker.directory
        self.request = rt._read(self.worker.request)
        self.checkpoint = self.unit / 'checkpoint.json'
        self.result = self.unit / 'result.json'

    def interrupt(self, error=WriterGone, boundary='model_ready'):
        save = rt.Journal.save

        def intercept(journal, next_boundary, phase, **fields):
            save(journal, next_boundary, phase, **fields)
            if next_boundary == boundary and journal.state['iteration'] >= 2:
                raise error('interrupted after checkpoint')

        with patch.object(rt.Journal, 'save', intercept):
            if error is WriterGone:
                with self.assertRaises(WriterGone):
                    forge_review_worker.run(self.worker.request)
                self.assertFalse(self.result.exists())
            else:
                self.assertEqual(forge_review_worker.run(self.worker.request), 2)
        return rt._read(self.checkpoint)

    def stop(self, *, windows_exit=False):
        host = SimpleNamespace(**vars(os))
        host.name = 'nt' if windows_exit else 'posix'
        # Desktop POSIX requires a typed process-group receipt, not just a missing PID.
        with patch.object(forge, 'os', host), patch.object(forge, '_pid_alive', return_value=False), \
                patch.object(forge, '_kill_tree', return_value=forge.KillTreeReply('fixture', status='stopped')) as kill, \
                patch.object(forge, '_writer_ended', return_value=True):
            receipt = forge.control(self.request['task_id'], 'stop', self.unit.name)
            if windows_exit:
                kill.assert_not_called()
        self.assertEqual(receipt['status'], 'settled', receipt)
        stop = rt._read(self.unit / 'stop.json')
        self.assertEqual(stop['state'], 'settled')
        self.assertEqual(stop['result_sha256'], hashlib.sha256(self.result.read_bytes()).hexdigest())

    def check_notes(self, state, execution='stopped', reason='control_stopped'):
        data = rt._read(self.result)
        self.assertFalse(data['complete'])
        self.assertNotIn('review_chain_sha256', data)
        self.assertNotIn('result', data)
        current = review.status(self.worker.tid, self.worker.rid)
        self.assertEqual(current['verdict'], 'insufficient')
        row, = current['critics']
        self.assertEqual((row['execution'], row['stop_reason']), (execution, reason))
        self.assertNotIn('report', row)
        self.assertNotIn('reads', row['unverified_notes'])
        self.assertNotIn('assessed_pages', row['unverified_notes'])
        self.assertNotIn('review_leads', current)
        self.assertTrue(state['review_book']['assessed_pages'])
        self.assertTrue(state['review_book']['memo'])
        self.assertEqual(row['unverified_notes']['memo'], state['review_book']['memo'])
        _, record = review._record(self.worker.tid, self.worker.rid)
        outcome = forge_outcome.review_result(record, [row])
        self.assertTrue(work_receipts.publishable_review(self.worker.fixture.base, record, outcome))
        self.assertFalse(forge_outcome.Outcome.review([row], 'insufficient', verified=True).can_prove_criterion)

    def test_lost_without_result_keeps_only_bound_notes_outside_the_verdict(self):
        state = self.interrupt()
        with patch.object(forge, '_unit_state', return_value={'status': 'lost'}):
            data = review.status(self.worker.tid, self.worker.rid)
            self.assertEqual(data['unverified_checkpoint_notes'][self.unit.name]['memo'],
                             state['review_book']['memo'])
            self.assertEqual(data['verdict'], 'insufficient')
            self.assertEqual(data['critics'][0]['result_sha256'], '')
            self.assertNotIn('report', data['critics'][0])
            self.assertFalse(self.result.exists())
            rt.atomic_json(self.checkpoint, dict(state, request_sha256='wrong'))
            self.assertNotIn('unverified_checkpoint_notes', review.status(self.worker.tid, self.worker.rid))

    def test_restart_error_without_partial_keeps_prior_memo_separate(self):
        state = self.interrupt()
        rt.atomic_json(self.result, dict(status='error', complete=False, error='spawn failed'))
        data = review.status(self.worker.tid, self.worker.rid)
        self.assertEqual(data['unverified_checkpoint_notes'][self.unit.name]['memo'],
                         state['review_book']['memo'])
        self.assertEqual(data['verdict'], 'insufficient')
        self.assertNotIn('report', data['critics'][0])

    def test_synthetic_stop_preserves_notes_once(self):
        state = self.interrupt()
        self.stop()
        self.check_notes(state)
        before = self.result.read_bytes()
        self.stop()
        self.assertEqual(self.result.read_bytes(), before)

    def test_snapshot_exit_after_final_answer_is_not_publication(self):
        state = self.interrupt(boundary='finalize')
        self.assertTrue(state['stopped_himself'])
        self.stop(windows_exit=True)
        self.check_notes(state)

    def test_worker_control_exception_wins_before_stop(self):
        state = self.interrupt(forge_worker.WorkerControlStopped)
        before = self.result.read_bytes()
        self.stop(windows_exit=True)
        self.assertEqual(self.result.read_bytes(), before)
        self.check_notes(state)

    def test_worker_error_does_not_inherit_last_tool_use_reason(self):
        state = self.interrupt(ValueError)
        self.check_notes(state, 'error', 'worker_error')

    def test_unbound_or_invalid_checkpoint_never_contributes_notes(self):
        state = self.interrupt()
        book = state['review_book']
        for change in (dict(task_id='other'), dict(unit_id='other'), dict(request_sha256='other'),
                       dict(review_book=dict(book, subject_sha256='other')),
                       dict(review_book=dict(book, protocol=windows.PACKED))):
            with self.subTest(change=list(change)):
                rt.atomic_json(self.checkpoint, dict(state, **change))
                result = forge._stopped_agent_result(self.unit, self.request, None, 'stopped')
                self.assertNotIn('partial_review', result)
        self.checkpoint.write_bytes(b'{')
        self.stop()
        self.assertNotIn('partial_review', rt._read(self.result))
