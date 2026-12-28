"""Explicit desktop gate. All publication and verification use disposable repositories."""
import json
import shutil
import unittest
from unittest import mock

import forge
import forge_finish
import frame_language
import selfdev as sd
import selfdev_gate as gate
import test_selfdev as fixtures
import test_selfdev_2612 as receipts


class Explicit(unittest.TestCase):
    setUp = receipts.ProposalReceipt.setUp
    call = receipts.ProposalReceipt.call
    settled = receipts.ProposalReceipt.settled

    def _coordinated(self):
        state = sd.LEDGER.parent / 'forge'
        self.enterContext(mock.patch.multiple(forge, REPO=self.repo, BASE=state.parent,
                                              STATE_DIR=state, TASKS_DIR=state/'tasks'))
        with mock.patch.object(forge, '_arm_upstreams'), mock.patch.object(forge, '_orientation_text', return_value=''):
            tid = forge.start('offline', target='self').task_id
        self.pid = forge.get(tid)['proposal_id']
        self.wt = sd.worktree_path(self.pid)
        (self.wt/'core.py').write_text('VALUE = 2\n', encoding='utf8')
        return tid

    def test_gatefix_stop_and_pause_fence_direct_actions_but_not_settled_cleanup(self):
        tid = self._coordinated()
        head = gate.git(self.wt, 'rev-parse', 'HEAD')
        sd._update(self.pid, status='proposed')
        with mock.patch.object(gate, 'subject', side_effect=AssertionError), \
             mock.patch.object(sd, '_apply_current', side_effect=AssertionError):
            for action in ('pause', 'stop'):
                self.assertEqual(forge.control(tid, action)['status'], 'settled')
                self.assertEqual(sd.run_tests(self.pid)['status'], 'error')
                self.assertFalse(sd.apply(self.pid)['ok'])
                self.assertEqual(self.call(action, skip_tests=True).receipt['state'], 'blocked')
                if action == 'pause':
                    self.assertFalse(sd.reject(self.pid)['ok'])
                    self.assertEqual(forge.control(tid, 'resume')['status'], 'resumed')
        self.assertEqual(gate.git(self.wt, 'rev-parse', 'HEAD'), head)
        self.assertFalse(sd.get(self.pid)['test_attempts'])
        self.assertFalse(sd.restart_requested())
        self.assertTrue(sd.reject(self.pid)['ok'])
        self.assertFalse(self.wt.exists())

    def test_gatefix_stop_retains_root_until_units_settle(self):
        tid = self._coordinated()
        gate.git(self.wt, 'restore', 'core.py')
        forge.control(tid, 'stop')
        unit = forge._task_dir(tid)/'processes'/'proc-test'
        gate.runtime.atomic_json(unit/'request.json', {'id': unit.name})
        gate.runtime.atomic_json(unit/'stop.json', {'state': 'unresolved'})
        self.assertFalse(sd.reject(self.pid)['ok'])
        sd.reconcile()
        self.assertTrue(self.wt.exists())
        gate.runtime.atomic_json(unit/'result.json', {'status': 'stopped'})
        gate.runtime.atomic_json(unit/'stop.json', {'state': 'settled'})
        sd.reconcile()
        self.assertFalse(self.wt.exists())

    def test_gatefix_finish_without_submission_keeps_separate_decision(self):
        tid = self._coordinated()
        forge.finish(tid, submit=False)
        self.assertEqual(forge.get(tid)['status'], 'done')
        self.assertEqual(self.call(skip_tests=True).receipt['state'], 'merged')

    def test_gatefix_upgrade_preserves_prior_red_after_intervening_test_and_submit(self):
        first = gate.subject(self.repo, self.wt, self.pid, sd.TEST_TIMEOUT, checkpoint='A')
        first['schema'] = 1
        key = forge_finish.digest(first)
        old = sd.get(self.pid)
        old.pop('test_attempts')
        old.update(status='proposed', verification_id=key, tests=dict(status='failed', verification_id=key,
                   tree_sha=first['tree_sha'], subject=first))
        sd._save([old])
        (self.wt/'core.py').write_text('VALUE = 99\n', encoding='utf8')
        self.assertEqual(sd.run_tests(self.pid, background=False)['status'], 'failed')
        self.assertEqual(self.call('B').receipt['test_status'], 'failed')
        (self.wt/'core.py').write_text('VALUE = 2\n', encoding='utf8')
        refused = self.call('A', skip_tests=True)
        self.assertEqual(refused.receipt['tree_sha'], first['tree_sha'])
        self.assertEqual(refused.receipt['test_status'], 'unknown')
        self.assertEqual(sd.get(self.pid)['test_attempts'][first['tree_sha']], [key])
        self.assertFalse(sd.restart_requested())

    def test_gatefix_upgrade_sealed_receipt_and_interrupted_admission(self):
        a = dict(proposal_id=self.pid, schema=1, tree_sha='a'*40, commit='d'*40, inputs_sha256='e'*64)
        b = dict(a, tree_sha='b'*40)
        op = forge_finish.identity('proposal', None)
        receipt = forge_finish.seal(op, 'blocked', proposal_id=self.pid, tree_sha=a['tree_sha'],
                                    test_status='unknown', verification_id=forge_finish.digest(a))
        row = dict(id=self.pid, submit_operations={op['operation_id']: receipt}, tests=None,
                   verification_id=forge_finish.digest(b))
        self.assertEqual(sd._submitted_tests(row, dict(b, schema=2), True)['status'], 'unknown')
        gate.runtime.atomic_json(sd._store()/row['verification_id']/'request.json', dict(subject=b))
        for subject in (a, b):
            self.assertEqual(sd._submitted_tests(row, dict(subject, schema=2), True)['status'], 'unknown')
        self.assertEqual(sd._submitted_tests(row, dict(b, tree_sha='c'*40, schema=2), True)['status'], 'skipped')
        receipt['tree_sha'] = 'f'*40
        with self.assertRaisesRegex(ValueError, 'verification_receipt_changed'):
            sd._attempt_history(row)

    def test_submit_never_launches_and_explicit_skip_cannot_be_mistaken_for_pass(self):
        with mock.patch.object(gate, '_execute', side_effect=AssertionError), \
             mock.patch.object(sd, 'run_tests', side_effect=AssertionError):
            refused = self.call()
            self.assertEqual(refused.receipt['state'], 'blocked', refused)
            self.assertEqual(refused.receipt['test_status'], 'not_run')
            self.assertIn(f'proposal(action="test", id="{self.pid}")', refused)
            self.assertIn('skip_tests=true', refused)
            self.assertEqual((self.repo / 'core.py').read_text(), 'VALUE = 1\n')
            self.assertFalse(sd.apply(self.pid)['ok'])
            self.assertEqual(self.call('invalid', skip_tests=1).receipt['state'], 'blocked')
            merged = self.call('skip', skip_tests=True, reviewer='VERDICT: BLOCKED')
        self.assertEqual(merged.receipt['state'], 'merged', merged)
        self.assertEqual(merged.receipt['test_status'], 'skipped')
        self.assertTrue(merged.receipt['skip_tests'])
        self.assertIn('explicitly skipped', merged)
        self.assertIn('BLOCKED', merged)
        self.assertFalse(sd.get(self.pid)['tests']['ok'])
        self.assertEqual((self.repo / 'core.py').read_text(), 'VALUE = 2\n')
        self.assertEqual(self.call().receipt, refused.receipt)

    def test_test_reuse_without_index_or_head_changes_and_stale_display(self):
        git = lambda *args: gate.git(self.wt, *args)
        before = git('rev-parse', 'HEAD'), git('diff', '--cached')
        with fixtures.running_check(self.pid) as running:
            with mock.patch.object(gate, '_execute', side_effect=AssertionError):
                self.assertEqual(sd.run_tests(self.pid)['verification_id'], running['verification_id'])
            self.assertEqual(before, (git('rev-parse', 'HEAD'), git('diff', '--cached')))
        passed = self.settled()
        self.assertEqual(passed['status'], 'passed', passed)
        folder = sd._store() / passed['verification_id']
        report = json.loads((folder / 'battery.json').read_text(encoding='utf8'))
        self.assertEqual(forge_finish.digest(report), passed['battery_sha256'])
        self.assertEqual(len(report['executed']), 1)
        with mock.patch.object(gate, '_execute', side_effect=AssertionError):
            self.assertEqual(sd.run_tests(self.pid)['status'], 'passed')
            (self.wt / 'core.py').write_text('VALUE = 3\n', encoding='utf8')
            refused = self.call('edited')
        self.assertEqual(refused.receipt['test_status'], 'not_run')
        before = sd.get(self.pid)['tests']
        self.assertEqual(before['status'], 'passed')
        with mock.patch.object(gate, 'git', side_effect=AssertionError):
            observed, = sd.all_items()
            self.assertEqual(observed['tests_basis'], 'last_observation')
            self.assertEqual(observed['tests']['status'], 'not_run')
            self.assertIn(refused.receipt['tree_sha'][:12], sd.list_text())
        self.assertEqual(sd.get(self.pid)['tests'], before)

    def test_skip_resolves_unpolled_red_and_cannot_erase_lost_evidence(self):
        (self.wt / 'core.py').write_text('VALUE = 99\n', encoding='utf8')
        with fixtures.running_check(self.pid) as first:
            self.assertEqual(self.call('busy', skip_tests=True).receipt['state'], 'running')
        self.assertEqual(self.settled()['status'], 'failed')
        refused = self.call('red', skip_tests=True)
        self.assertEqual(refused.receipt['test_status'], 'failed')
        self.assertIn('override_reason', refused)
        shutil.rmtree(sd._store() / first['verification_id'])
        lost = self.call('lost', skip_tests=True, override_reason='not evidence')
        self.assertEqual(lost.receipt['test_status'], 'unknown')
        self.assertFalse(sd.restart_requested())
        self.assertEqual((self.repo / 'core.py').read_text(), 'VALUE = 1\n')

    def test_interrupted_forge_finish_only_fenced_for_own_branch(self):
        op = forge_finish.identity('coding_session', None)
        self.assertIsNone(sd.recover_submission(self.pid, op, finish_branch='proposal/deadbeef'))
        row = sd.recover_submission(self.pid, op, finish_branch=f'proposal/{self.pid}')
        self.assertEqual(row['state'], 'blocked')
        self.assertFalse(row['target_publication_started'])
        self.assertEqual(row['draft_outcome'], 'unknown')
        self.assertEqual(sd.submit(self.pid, 'never retry', _operation=op).receipt, row)
        self.assertFalse(sd.restart_requested())

    def test_automatic_cleanup_preserves_ignored_inputs_besides_the_decoy(self):
        gate.git(self.wt, 'restore', 'core.py')
        self.assertFalse(sd.worktree_has_work(self.pid))
        (self.repo / '.git/info/exclude').write_text('notes.txt\n', encoding='utf8')
        (self.wt / 'notes.txt').write_text('draft', encoding='utf8')
        self.assertFalse(sd._cleanup(self.pid, drop_branch=True, spare_live_work=True))
        self.assertEqual((self.wt / 'notes.txt').read_text(), 'draft')


class Decisions(unittest.TestCase):
    def test_worker_cannot_supply_a_skip(self):
        subject = {'schema': 2}
        claim = dict(owner={'pid': 1}, subject=subject)
        result = dict(claim, status='skipped')
        with mock.patch.object(gate.runtime, '_read', side_effect=[claim, dict(result, sha256=forge_finish.digest(result))]):
            with self.assertRaisesRegex(ValueError, 'verification_status'):
                gate._read(sd._store(), subject)

    def test_unattempted_is_not_unconfirmed_or_a_different_build_of_the_same_tree(self):
        candidate = dict(tree_sha='a'*40, commit='f'*40, inputs_sha256='e'*64)
        identity = forge_finish.digest(candidate)
        absent = dict(status='not_run', verification_id=identity)
        with mock.patch.object(gate, 'verify', side_effect=lambda *a: dict(absent)):
            for key in ('tests', 'test_observation'):
                for status in ('running', 'unknown', 'failed', 'error', 'incomplete', 'timed_out'):
                    row = {key: dict(status=status, verification_id='b'*64, tree_sha=candidate['tree_sha'])}
                    self.assertEqual(sd._submitted_tests(row, candidate, True)['status'], 'unknown')
            self.assertEqual(sd._submitted_tests({}, candidate, True)['status'], 'skipped')
            self.assertEqual(sd._submitted_tests({}, candidate, False)['status'], 'not_run')

    def test_observation_follows_frame_not_ui_and_keeps_raw_values(self):
        for lang in frame_language.LANGUAGES:
            with mock.patch.object(frame_language, 'settings', return_value={
                    'lang': 'en' if lang != 'en' else 'zh', 'agent': {'frame_language': lang}}):
                item = sd.current_item(dict(status='building', tests=dict(tree_sha='a'*40, summary='raw {中文}')))
                self.assertEqual(item['tests']['summary'],
                                 frame_language.text('selfdev.list.observation', tree='a'*12) + ': raw {中文}')
