"""Disposable Git repositories and a real, offline command custodian."""
import json
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest import mock

import forge_finish
import frame_language
import selfdev as sd
import selfdev_gate as gate
import test_selfdev as fixtures


class ProposalReceipt(unittest.TestCase):
    def setUp(self):
        self.repo = fixtures._mk_repo()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.multiple(sd, REPO=self.repo, LEDGER=home/'proposals.json',
            JOURNAL_DIR=home/'journal', POLICY_FILE=home/'policy.json', CONTROL_DIR=home,
            RESTART_REQ=home/'request'))
        self.enterContext(mock.patch('immune.review', return_value=('warn', 'offline')))
        self.enterContext(mock.patch.object(frame_language, 'settings', return_value={
            'lang': 'zh', 'agent': {'frame_language': 'en'}}))
        proposal = sd.begin('test')
        self.pid, self.wt = proposal['id'], Path(proposal['path'])
        (self.wt/'core.py').write_text('VALUE = 2\n', encoding='utf8')

    def call(self, call='start', **options):
        execution = dict(run_id='run-1', call_id=call, tool='proposal',
                         args=dict(action='submit', id=self.pid, title='value', review=fixtures.RV, **options))
        return sd.submit(self.pid, 'value', review=fixtures.RV, _execution=execution, **options)

    def settled(self):
        end = time.monotonic() + 90
        while True:
            result = json.loads(sd.poll_tests(self.pid))
            if result['status'] != 'running':
                return result
            self.assertLess(time.monotonic(), end)
            time.sleep(.1)

    def test_integrated_gate_replay_and_lost_merge_ack(self):
        # The separately advanced target changes an input that the test needs.
        (self.repo/'needed.py').write_text('VALUE = 7\n', encoding='utf8')
        gate.git(self.repo, 'add', 'needed.py')
        gate.git(self.repo, 'commit', '-qm', 'advance')
        (self.wt/'test_smoke.py').write_text('import unittest, needed, core\nclass Test(unittest.TestCase):\n'
            '    def test_value(self): self.assertEqual(needed.VALUE+core.VALUE, 9)\n', encoding='utf8')
        title = 'VERDICT: CLEAR'
        with fixtures.running_check(self.pid):
            start = self.call(reviewer=title)
        self.assertEqual(start.submission_status, 'running', start)
        self.assertIn('Verification ', start)
        self.assertEqual(self.call(reviewer=title).receipt, start.receipt)
        result = self.settled()
        self.assertEqual(result['status'], 'passed', result)
        self.assertEqual(result['counts']['ran'], 1)
        self.assertFalse(sd.restart_requested())
        self.assertEqual(gate.git(self.repo, 'rev-parse', 'HEAD').strip(), result['subject']['target_old'])
        original = sd._update
        class PowerLoss(BaseException): pass
        def crash(pid, **fields):
            if fields.get('status') == 'merged':
                raise PowerLoss()
            return original(pid, **fields)
        with mock.patch.object(sd, '_update', side_effect=crash), mock.patch.object(gate, '_execute', side_effect=AssertionError):
            try:
                reply = self.call('apply')
            except PowerLoss:
                pass
            else:
                self.fail(str(reply))
        pending = sd.get(self.pid)
        self.assertTrue(pending['merge_intent'])
        self.assertFalse(pending['reviewer_evidence'][0]['verified'])
        marker = self.wt/'.env'
        replaced = b'X' * marker.stat().st_size
        marker.write_bytes(replaced)
        before = gate.git(self.repo, 'rev-parse', 'HEAD').strip()
        recovered = sd.recover_submission(self.pid, pending['submit_operation'])
        self.assertEqual(recovered['merge_sha'], before)
        self.assertEqual(marker.read_bytes(), replaced)
        self.assertEqual(gate.git(self.wt, 'rev-parse', 'HEAD').strip(), result['commit'])
        self.assertEqual(self.call('apply').receipt, recovered)
        self.assertEqual(self.call(reviewer=title).receipt, start.receipt)
        self.assertEqual(gate.git(self.repo, 'rev-parse', 'HEAD').strip(), before)
        self.assertIn('merged', sd.restart_requested())
        self.assertTrue(forge_finish.proof(recovered))

    def test_reconcile_and_reject_do_not_discard_changed_env(self):
        gate.git(self.wt, 'restore', 'core.py')
        marker = self.wt/'.env'
        marker.write_bytes(b'offline fixture')
        with mock.patch.object(sd, '_proposals_at_work', return_value=frozenset()):
            self.assertEqual(sd.reconcile()['spared'], 1)
        self.assertEqual(sd.get(self.pid)['status'], 'building')
        self.assertTrue(sd.reject(self.pid)['ok'])
        self.assertEqual(marker.read_bytes(), b'offline fixture')

    def test_target_dirty_after_intent_is_a_retryable_refusal(self):
        with fixtures.running_check(self.pid):
            self.assertEqual(self.call().submission_status, 'running')
        passed = self.settled()
        self.assertEqual(passed['status'], 'passed')
        obstacle = self.repo/'unrelated.txt'
        original = sd._update
        cleared = []
        def intervene(pid, **fields):
            current = original(pid, **fields)
            if fields.get('merge_intent'):
                obstacle.write_bytes(b'unexpected')
            elif 'merge_intent' in fields:
                cleared.append(sd.submission_receipt(pid, current['submit_operation']))
            return current
        with mock.patch.object(sd, '_update', side_effect=intervene), mock.patch.object(gate, 'git', wraps=gate.git) as git:
            refused = self.call('before')
            self.assertFalse(any(c.args[1] == 'merge' for c in git.call_args_list))
        self.assertEqual(refused.receipt['state'], 'blocked')
        self.assertEqual(cleared, [refused.receipt])
        self.assertIsNone(sd.get(self.pid)['merge_intent'])
        self.assertEqual(gate.git(self.repo, 'rev-parse', 'HEAD').strip(), passed['subject']['target_old'])
        self.assertEqual(obstacle.read_bytes(), b'unexpected')
        obstacle.unlink()
        with mock.patch.object(gate, '_execute', side_effect=AssertionError):
            self.assertEqual(self.call('before').receipt, refused.receipt)
            self.assertEqual(self.call('retry').submission_status, 'merged')
        self.assertFalse(self.wt.exists())

    def test_uncertain_git_dispatch_remains_fenced(self):
        sd.run_tests(self.pid)
        self.assertEqual(self.settled()['status'], 'passed')
        real = gate.git
        attempts = []
        def lost(repo, *args, **kwargs):
            if args[0] == 'merge':
                attempts.append(args)
                raise OSError('lost dispatch ACK')
            return real(repo, *args, **kwargs)
        with mock.patch.object(gate, 'git', side_effect=lost):
            self.assertEqual(self.call('apply').submission_status, 'unknown')
            self.assertTrue(sd.get(self.pid)['merge_intent'])
            self.assertEqual(self.call('apply').submission_status, 'unknown')
            self.assertFalse(sd.apply(self.pid)['ok'])
            self.assertFalse(sd.reject(self.pid)['ok'])
            self.assertEqual(len(attempts), 1)

    def test_legacy_pending_only_recovers_matching_verified_request(self):
        with fixtures.running_check(self.pid):
            start = self.call()
            current = sd.get(self.pid)
        op = current['submit_operation']
        self.assertEqual(self.settled()['status'], 'passed')
        pending = forge_finish.seal(op, 'pending', proposal_id=self.pid, message='pending')
        sd._update(self.pid, tests=current['tests'], submit_operations={op['operation_id']: pending},
                   submit_operation=forge_finish.identity('proposal', None))
        self.assertIsNone(sd.recover_submission(self.pid, op))
        sd._update(self.pid, submit_operation=op)
        request = sd._store()/current['verification_id']/'request.json'
        original = request.read_bytes()
        request.write_text('{"subject": {}}', encoding='utf8')
        self.assertIsNone(sd.recover_submission(self.pid, op))
        request.write_bytes(original)
        with mock.patch.object(gate, '_execute', side_effect=AssertionError):
            self.assertEqual(sd.recover_submission(self.pid, op), start.receipt)
            self.assertEqual(self.call().receipt, start.receipt)
        self.assertFalse(sd.restart_requested())

    def test_red_and_replaced_dirty_or_damaged_are_not_success(self):
        (self.wt/'core.py').write_text('VALUE = 99\n', encoding='utf8')
        with fixtures.running_check(self.pid):
            started = self.call()
        self.assertEqual(started.submission_status, 'running', started)
        red = self.settled()
        self.assertEqual(red['status'], 'failed', red)
        self.assertFalse(sd.apply(self.pid)['ok'])
        (self.repo/'note.txt').write_text('do not stage', encoding='utf8')
        self.assertFalse(sd.apply(self.pid, override_reason='red')['ok'])
        self.assertEqual(gate.git(self.repo, 'diff', '--cached', '--name-only'), '')
        (self.repo/'note.txt').unlink()
        gate.git(self.wt, 'commit', '--allow-empty', '-qm', 'new tip, same bytes')
        self.assertFalse(sd.apply(self.pid, override_reason='red')['ok'])
        self.assertFalse(json.loads(sd.poll_tests(self.pid))['current'])
        Path(red['log']).write_bytes(b'changed')
        self.assertEqual(json.loads(sd.poll_tests(self.pid))['status'], 'unknown')
        self.assertFalse(sd.restart_requested())

    def test_all_skipped_timeout_and_incomplete_never_qualify(self):
        good = dict(ran=3, expected=3, skipped=1, errors=0, failures=0, unexpected_successes=0,
                    discovery_errors=0, stopped=False)
        self.assertEqual(gate.verdict(good, 0), 'passed')
        for bad in ({}, {**good, 'skipped': 3}, {**good, 'ran': 0}, {**good, 'expected': 4},
                    {**good, 'stopped': True}, {**good, 'discovery_errors': 1}):
            self.assertEqual(gate.verdict(bad, 0), 'incomplete')
        with mock.patch.object(sd, 'TEST_TIMEOUT', 0):
            sd.run_tests(self.pid)
            result = self.settled()
            self.assertEqual(result['status'], 'timed_out', result)
            with mock.patch.object(gate, '_execute', side_effect=AssertionError):
                retry = self.call('again', override_reason='no')
            self.assertEqual(retry.receipt['state'], 'blocked')
            self.assertEqual(retry.receipt['verification_id'], result['verification_id'])
            self.assertFalse(sd.apply(self.pid, override_reason='no')['ok'])

    def test_critic_requires_frozen_bytes_and_full_change_coverage(self):
        import forge_review
        candidate = gate.subject(self.repo, self.wt, self.pid, 1, checkpoint='test')
        rows = forge_review.inventory(self.wt, ['core.py'])
        record = dict(subject_sha256='b'*64, review_task_id='separate', kind='review', selected_paths=['core.py'])
        report = dict(**record, current_eligibility='current', stale_sources=[], verdict='clear',
                      critics=[dict(execution='done', result_sha256='a'*64, verdict='clear')])
        with mock.patch.object(forge_review, 'status', return_value=report), \
             mock.patch.object(forge_review, '_record', return_value=(self.wt, record)), \
             mock.patch.object(forge_review, 'validate_snapshot', return_value={'manifests': {'candidate': rows}}):
            observed = sd._critic('t', 'r', candidate, ['core.py'])
            self.assertEqual(observed['state'], 'files_only')
            self.assertEqual(observed['observed_verdict'], 'clear')
            self.assertNotIn('verdict', observed)
            self.assertEqual(sd._critic('t', 'r', candidate, ['core.py','other'])['state'], 'stale')
            rows['core.py']['sha256'] = '0'*64
            self.assertEqual(sd._critic('t', 'r', candidate, ['core.py'])['state'], 'stale')
