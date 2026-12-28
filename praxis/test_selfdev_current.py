"""A check describes its own snapshot, not an editable proposal forever."""
import json
import os
import shutil
import sys
import unittest
from unittest import mock

import catalog_families
import selfdev


class Display(unittest.TestCase):
    def test_lists_project_latest_observation_without_rewriting_apply_or_staging_git(self):
        previous = dict(status='passed', verification_id='A', tree_sha='aa', summary='old green')
        current = dict(status='not_run', verification_id='B', tree_sha='bb', summary='no run')
        row = dict(id='12345678', status='proposed', title='B', verification_id='A',
                   tests=previous, test_observation=current)
        with mock.patch.object(selfdev, '_load', return_value=[row]), \
                mock.patch.object(selfdev, '_proposal_stage', side_effect=AssertionError('staged on list')):
            for view in (selfdev.all_items, selfdev.pending_review, selfdev.unnotified):
                item, = view()
                self.assertEqual(item['tests_basis'], 'last_observation')
                self.assertEqual(item['verification_id'], 'B')
                self.assertEqual(item['tests']['status'], 'not_run')
                self.assertNotIn('old green', item['tests']['summary'])
            self.assertNotIn('тесты прошли', selfdev.list_text())
            self.assertIn('снимок bb', selfdev.list_text())
        self.assertEqual(row['verification_id'], 'A')
        self.assertEqual(previous['summary'], 'old green')
        self.assertEqual(current['summary'], 'no run')
        merged = selfdev.current_item(dict(row, status='merged'))
        self.assertEqual(merged['tests_basis'], 'decision')
        self.assertEqual(merged['tests'], previous)

    def test_panel_and_message_use_observation_without_relabeling_skip(self):
        import notification_text
        import panel
        row = dict(id='12345678', status='building', tests=dict(status='passed', summary='old'),
                   test_observation=dict(status='not_run', summary='new', tree_sha='bb'))
        with mock.patch.object(selfdev, '_load', return_value=[row]), mock.patch.object(selfdev, 'diff_text', return_value=''):
            item = panel.proposals_list()['items'][0]
            self.assertFalse(item['tests_ok'])
            self.assertEqual(item['tests_status'], 'not_run')
            self.assertEqual(panel.proposal_view(row['id'])['tests']['status'], 'not_run')
        self.assertIn('явно пропущены', notification_text.proposal_card({'tests': {'status': 'skipped'}}))

    def test_missing_proof_cannot_erase_a_recorded_failed_run(self):
        identity = 'verify-' + '1' * 32
        skip = dict(status='skipped', verification_id=identity)
        red = dict(status='failed', verification_id=identity)
        with mock.patch.object(selfdev, '_read_recovery_record', return_value=None):
            for key in ('tests', 'test_observation'):
                self.assertEqual(selfdev._skip_or_verdict({'id': '12345678', key: red}, skip)['status'],
                                 'unknown')
            other = dict(red, verification_id='verify-' + '2' * 32)
            self.assertEqual(selfdev._skip_or_verdict(dict(id='12345678', tests=other), skip), skip)


@unittest.skipUnless(sys.platform.startswith('linux'), 'isolated Linux snapshot fixture')
class ObservedBuild(unittest.TestCase):
    def setUp(self):
        import test_selfdev as fixtures
        self.enterContext(mock.patch.dict(os.environ))  # lazy import of agent adds pyhands to PYTHONPATH
        self.flow = fixtures.DurableVerificationGate()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.addCleanup(self.flow.tearDown)
        self.pid = self.flow._begin_and_edit('core.py', 'VALUE = 2\n')
        self.review = dict(review=fixtures.RV, reviewer=fixtures.GN)
        self.launch = self.enterContext(fixtures._mock_supervisor())
        self.launch.return_value.pid = os.getpid()
        self.enterContext(mock.patch.object(selfdev, '_emit_merge_notice'))
        self.enterContext(mock.patch('immune.review', return_value=('ok', 'fixture')))

    def start_run(self):
        run = json.loads(catalog_families.proposal('test', id=self.pid))
        self.assertEqual(run['status'], 'running', run)
        directory = self.flow._directory(run)
        self.addCleanup(shutil.rmtree, selfdev._read_receipt(directory / 'request.json')['runtime'], True)
        return directory

    def complete(self, directory, failed):
        import test_selfdev as fixtures
        summary = dict(fixtures._green(), ok=not failed, failures=int(failed))
        self.flow._complete_supervisor_fixture(directory, 'failed' if failed else 'done', int(failed), summary)

    def settle(self, *, failed=False):
        directory = self.start_run()
        self.complete(directory, failed)
        return directory.name

    def submit_skip(self, reason=''):
        return catalog_families.proposal('submit', id=self.pid, title='before run', skip_tests=True,
                                         override_reason=reason, **self.review)

    def test_poll_own_completed_run_while_another_proposal_runs(self):
        first = self.settle()
        other = self.flow._begin_and_edit('core.py', 'VALUE = 3\n')
        run = selfdev.run_tests(other)
        self.assertEqual(run['status'], 'running', run)
        directory = self.flow._directory(run)
        self.addCleanup(shutil.rmtree, selfdev._read_receipt(directory / 'request.json')['runtime'], True)
        observed = json.loads(catalog_families.proposal('test', id=self.pid))
        self.assertEqual(observed['verification_id'], first)
        self.assertEqual(observed['status'], 'passed', observed)
        self.assertEqual(self.launch.call_count, 2)

    def test_public_poll_cannot_rewrite_an_outstanding_merge_intent(self):
        with mock.patch.object(selfdev, 'should_automerge', return_value=False):
            self.submit_skip()
        before = selfdev._update(self.pid, merge_intent={'schema': 2, 'commit': 'unresolved'})
        directory = self.start_run()
        self.assertEqual(directory.name, before['verification_id'])
        self.complete(directory, failed=True)
        result = json.loads(catalog_families.proposal('test', id=self.pid))
        self.assertEqual(result['status'], 'failed', result)
        self.assertEqual(selfdev.get(self.pid), before)
        self.assertEqual(self.launch.call_count, 1)

    def submit_as_run_finishes(self, *, failed, check=1, reason=''):
        directory = self.start_run()
        read = selfdev._application_tests
        calls = 0

        def finish_then_read(proposal):
            nonlocal calls
            calls += 1
            if calls == check:
                self.assertEqual(proposal['tests']['status'], 'skipped')
                self.complete(directory, failed)
            return read(proposal)

        with mock.patch.object(selfdev, '_application_tests', side_effect=finish_then_read):
            reply = self.submit_skip(reason)
        self.assertGreaterEqual(calls, check)
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(reply.receipt['verification_id'], directory.name)
        self.assertTrue(reply.receipt['skip_tests'])
        self.assertEqual(reply.receipt['test_status'], 'failed' if failed else 'passed')
        row = selfdev.get(self.pid)
        self.assertEqual(reply.receipt, selfdev.submission_receipt(self.pid, row['submit_operation']))
        self.assertEqual(selfdev.current_item(row)['tests']['status'], reply.receipt['test_status'])
        self.assertNotIn('пропущен', reply)
        return reply

    def test_submit_receipt_follows_apply_refusal_not_the_requested_skip(self):
        reply = self.submit_as_run_finishes(failed=True)
        self.assertEqual(reply.receipt['state'], 'blocked', reply)
        self.assertIn('override_reason', reply)
        self.assertEqual((self.flow.repo / 'core.py').read_text(), 'VALUE = 1\n')

    def test_submit_reply_follows_apply_override_not_the_requested_skip(self):
        reply = self.submit_as_run_finishes(failed=True, reason='unrelated failure')
        self.assertEqual(reply.receipt['state'], 'merged', reply)
        self.assertIn('красные тесты', reply)
        self.assertIn('unrelated failure', reply)

    def test_submit_reply_follows_apply_pass_not_the_requested_skip(self):
        reply = self.submit_as_run_finishes(failed=False)
        self.assertEqual(reply.receipt['state'], 'merged', reply)
        self.assertIn('успешно', reply)

    def test_last_check_observes_red_before_intent_without_merging(self):
        reply = self.submit_as_run_finishes(failed=True, check=3)
        self.assertEqual(reply.receipt['state'], 'blocked', reply)
        self.assertIn('failed', reply)
        self.assertFalse(selfdev.get(self.pid).get('merge_intent'))
        self.assertEqual((self.flow.repo / 'core.py').read_text(), 'VALUE = 1\n')

    def test_red_during_final_review_precedes_intent(self):
        directory = self.start_run()
        original = selfdev._submitted_review
        calls = []
        def finish(*args, **kwargs):
            result = original(*args, **kwargs)
            calls.append(result)
            if len(calls) == 3:
                self.complete(directory, failed=True)
            return result
        with mock.patch.object(selfdev, '_submitted_review', side_effect=finish):
            reply = self.submit_skip()
        self.assertEqual(len(calls), 3)
        self.assertEqual(reply.receipt['state'], 'blocked')
        self.assertEqual(reply.receipt['test_status'], 'failed')
        self.assertFalse(selfdev.get(self.pid).get('merge_intent'))
        self.assertEqual((self.flow.repo / 'core.py').read_text(), 'VALUE = 1\n')

    def test_free_lock_before_supervisor_exit_is_not_a_skip(self):
        directory = self.start_run()
        self.complete(directory, failed=True)
        with mock.patch.object(selfdev, '_process_identity', return_value=selfdev.process_liveness.SAME):
            self.assertEqual(self.submit_skip().receipt['state'], 'blocked')
        self.assertFalse(selfdev.get(self.pid).get('merge_intent'))
        self.assertEqual(self.submit_skip().receipt['test_status'], 'failed')
        self.assertEqual((self.flow.repo / 'core.py').read_text(), 'VALUE = 1\n')

    def test_skip_does_not_race_a_writer(self):
        directory = self.start_run()
        with selfdev._file_lock(directory / 'run.lock'):
            self.assertEqual(self.submit_skip().receipt['state'], 'blocked')
        self.assertEqual(selfdev.current_item(selfdev.get(self.pid))['tests']['status'], 'running')
        self.assertFalse(selfdev.get(self.pid).get('merge_intent'))

    def test_failed_spawn_is_not_a_running_test(self):
        self.launch.side_effect = BlockingIOError('no processes')
        reply = json.loads(selfdev.poll_tests(self.pid))
        directory = self.flow._directory(reply)
        self.addCleanup(shutil.rmtree, selfdev._read_receipt(directory / 'request.json')['runtime'], True)
        self.assertEqual(reply['status'], 'unknown')
        self.assertFalse((directory / 'launch.json').exists())

    def test_refused_new_build_never_displays_the_previous_pass(self):
        first = self.settle()
        receipt = selfdev.run_tests(self.pid)
        self.assertEqual(receipt['status'], 'passed', receipt)
        (selfdev.worktree_path(self.pid) / 'core.py').write_text('VALUE = 3\n')
        reply = selfdev.submit(self.pid, 'B after A', **self.review)
        self.assertIn('skip_tests', reply)
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual((self.flow.repo / 'core.py').read_text(), 'VALUE = 1\n')
        self.assertIn('B after A', selfdev.list_text())
        self.assertNotIn('тесты прошли', selfdev.list_text())
        item, = selfdev.all_items()
        self.assertEqual(item['tests']['status'], 'not_run')
        self.assertNotEqual(item['verification_id'], first)
        self.assertEqual(item['tests']['tree_sha'], selfdev._test_tree(self.pid)['tree_sha'])
        self.assertEqual(selfdev.get(self.pid)['tests'], receipt)
        self.assertEqual(selfdev._read_test_verification(self.pid, first, published_only=True), receipt)

    def test_skip_resolves_even_an_unpolled_red_and_keeps_explanation_and_clear(self):
        first = self.settle(failed=True)
        reply = selfdev.submit(self.pid, 'red', skip_tests=True, **self.review)
        self.assertIn('override_reason', reply)
        self.assertEqual(reply.receipt['test_status'], 'failed')
        self.assertEqual((self.flow.repo / 'core.py').read_text(), 'VALUE = 1\n')
        reason = 'known unrelated failure'
        with mock.patch.object(selfdev, 'reviewer_gate', return_value={'status': 'blocked', 'note': 'blocked'}):
            denied = selfdev.submit(self.pid, 'red', skip_tests=True, override_reason=reason, **self.review)
            self.assertIn('CLEAR', denied)
            self.assertFalse(selfdev.apply(self.pid, override_reason=reason)['ok'])
        merged = selfdev.submit(self.pid, 'red', skip_tests=True, override_reason=reason, **self.review)
        self.assertEqual(merged.receipt['state'], 'merged', merged)
        self.assertTrue(merged.receipt['skip_tests'])
        self.assertEqual(merged.receipt['test_status'], 'failed')
        self.assertEqual(merged.receipt['verification_id'], first)
        self.assertEqual(selfdev.get(self.pid)['override_reason'], reason)
        self.assertEqual(self.launch.call_count, 1)

    def test_delayed_apply_rechecks_skip_if_a_run_finished_since_submit(self):
        with mock.patch.object(selfdev, 'should_automerge', return_value=False):
            self.submit_skip()
        self.launch.assert_not_called()
        self.assertEqual(selfdev.get(self.pid)['tests']['status'], 'skipped')
        first = self.settle(failed=True)
        self.assertEqual(selfdev.get(self.pid)['tests']['status'], 'skipped')
        self.assertEqual(selfdev.pending_review()[0]['tests']['status'], 'running')
        for by in ('auto', 'egor'):
            refusal = selfdev.apply(self.pid, by=by)
            self.assertFalse(refusal['ok'])
            self.assertIn('override_reason', refusal['msg'])
            self.assertEqual(selfdev.pending_review()[0]['tests']['status'], 'failed')
        self.assertEqual((self.flow.repo / 'core.py').read_text(), 'VALUE = 1\n')
        result = selfdev.apply(self.pid, override_reason='known unrelated failure')
        self.assertTrue(result['ok'], result)
        item, = selfdev.all_items()
        self.assertEqual(item['tests']['status'], 'failed')
        self.assertEqual(item['verification_id'], first)
        self.assertEqual(self.launch.call_count, 1)
