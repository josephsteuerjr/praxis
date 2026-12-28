"""Self-submit receipts, gates and Forge state survive arbitrary display wording."""
from pathlib import Path
import json
import time
import unittest
from unittest.mock import patch

import forge
import frame_language as fl
import selfdev
import test_selfdev as fixtures

RAW = 'literal Русский 中文 {v1} <script>inert</script>'


class SubmitOutcome(unittest.TestCase):
    def setUp(self):
        fixtures.SelfdevFlow.setUp(self)
        self.addCleanup(fixtures.SelfdevFlow.tearDown, self)
        for name, value in [('BASE', self.repo.parent), ('REPO', self.repo),
                            ('TASKS_DIR', self.repo.parent/'forge-tasks'),
                            ('STATE_DIR', self.repo.parent/'forge-state')]:
            self.enterContext(patch.object(forge, name, value))
        self.enterContext(patch.object(forge.forge_learning, 'record',
            return_value={'id':'fixture-lesson', 'lesson':'raw fixture lesson'}))

    _begin_and_edit = fixtures.SelfdevFlow._begin_and_edit

    def task(self, pid, index=0):
        row = {'id':'code-'+f'{index+300:08x}', 'goal':RAW, 'status':'active',
               'root':str(selfdev.worktree_path(pid).resolve()), 'proposal_id':pid, 'cleanup':'selfdev',
               'worktree_root':str(selfdev.worktree_path(pid).resolve()), 'branch':'proposal/'+pid}
        forge._save_task(row)
        return row['id']

    def finish(self, tid):
        return forge._finish_unlocked(tid, title='change fixture value', review=fixtures.RV,
                                       checked=RAW, survey={})

    def wait_for_tests(self, tid, pid, expected):
        self.assertEqual(forge.get(tid)['status'], 'submitted')
        end = time.monotonic() + 120
        while True:
            result = json.loads(selfdev.poll_tests(pid))
            if result['status'] != 'running':
                self.assertEqual(result['status'], expected, result)
                return
            self.assertLess(time.monotonic(), end)
            time.sleep(.1)

    def test_real_red_gate_then_successful_retry_changes_forge_state_from_receipt(self):
        pid = self._begin_and_edit('core.py', 'VALUE = 99\n')
        tid = self.task(pid); original = selfdev.submit; outcomes = []
        def display_only(*args, **kwargs):
            result = original(*args, **kwargs)
            self.assertIsInstance(result, selfdev.SubmitReply)
            outcomes.append(result.submission_status)
            return selfdev.SubmitReply(RAW, status=result.submission_status, receipt=result.receipt)
        with fl.use('zh'), patch.object(selfdev, 'submit', side_effect=display_only):
            with fixtures.running_check(pid):
                self.finish(tid)
            self.wait_for_tests(tid, pid, 'failed')
            self.finish(tid)
            self.assertEqual(forge.get(tid)['status'], 'active')
            self.assertEqual(selfdev.get(pid)['status'], 'proposed')
            self.assertFalse(selfdev.get(pid)['tests']['ok'])
            self.assertEqual((self.repo/'core.py').read_text(), 'VALUE = 1\n')
            self.assertFalse(selfdev.restart_requested())
            (selfdev.worktree_path(pid)/'core.py').write_text('VALUE = 2\n', encoding='utf8')
            with fixtures.running_check(pid):
                self.finish(tid)
            self.wait_for_tests(tid, pid, 'passed')
            self.finish(tid)
        self.assertEqual(outcomes, ['running', 'refused', 'running', 'merged'])
        self.assertEqual(forge.get(tid)['status'], 'done')
        self.assertEqual(selfdev.get(pid)['status'], 'merged')
        self.assertTrue(selfdev.get(pid)['tests']['ok'])
        self.assertEqual((self.repo/'core.py').read_text(), 'VALUE = 2\n')
        self.assertIn('merged', selfdev.restart_requested())
        self.assertFalse(selfdev.worktree_path(pid).exists())
        with patch.object(selfdev, 'run_tests') as tests:
            result = selfdev.submit(pid, 'already merged')
        self.assertEqual(result.submission_status, 'merged')
        tests.assert_not_called()

    def test_running_receipt_and_tests_survive_lost_ack_together(self):
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        tid = self.task(pid)
        args = dict(action='finish', task_id=tid, title='change fixture value', review=fixtures.RV, checked=RAW)
        op = forge.forge_finish.identity('coding_session', dict(run_id='run-1', call_id='start',
                                                                tool='coding_session', args=args))
        class PowerLoss(BaseException): pass
        original = selfdev._update
        def lost_ack(pid, **fields):
            result = original(pid, **fields)
            if (fields.get('tests') or {}).get('status') == 'running':
                raise PowerLoss()
            return result
        with fixtures.running_check(pid), patch.object(selfdev, '_update', side_effect=lost_ack), self.assertRaises(PowerLoss):
            forge._finish_unlocked(tid, title=args['title'], review=fixtures.RV, checked=RAW, survey={}, _operation=op)
        self.assertEqual(forge.get(tid)['finish_pending'], op)
        self.assertEqual(selfdev.submission_receipt(pid, op)['state'], 'running')
        self.wait_for_tests(tid, pid, 'passed')
        with patch.object(selfdev.gate, '_execute', side_effect=AssertionError):
            proof = forge.operation_receipt('run-1', 'start', 'coding_session', args)
            self.assertEqual(proof[0], 'completed')
            self.assertEqual(proof[1]['state'], 'running')
            self.assertNotIn('finish_pending', forge.get(tid))
            self.assertEqual(selfdev.get(pid)['status'], 'proposed')
            self.assertFalse(selfdev.restart_requested())
            self.finish(tid)
        self.assertEqual(forge.get(tid)['status'], 'done')
        self.assertEqual(selfdev.get(pid)['status'], 'merged')

    def test_real_merge_conflict_preflight_preserves_both_source_and_proposal(self):
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        tid = self.task(pid)
        (self.repo/'core.py').write_text('VALUE = 3\n', encoding='utf8')
        for args in [('add','core.py'), ('commit','-qm','concurrent source edit')]:
            result = fixtures._sh(self.repo, 'git', *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        original = selfdev.submit; outcomes = []
        def observed(*args, **kwargs):
            result = original(*args, **kwargs); outcomes.append(result.submission_status)
            return selfdev.SubmitReply(RAW, status=result.submission_status, receipt=result.receipt)
        with fl.use('en'), patch.object(selfdev, 'submit', side_effect=observed):
            self.finish(tid)
        # merge-tree now detects a conflict before the first test or merge.
        self.assertEqual(outcomes, ['refused'])
        self.assertEqual(forge.get(tid)['status'], 'active')
        self.assertEqual(selfdev.get(pid)['status'], 'building')
        self.assertIsNone(selfdev.get(pid).get('merge_intent'))
        self.assertEqual((self.repo/'core.py').read_text(), 'VALUE = 3\n')
        self.assertEqual((selfdev.worktree_path(pid)/'core.py').read_text(), 'VALUE = 2\n')
        self.assertFalse(selfdev.restart_requested())

    def test_untyped_success_words_cannot_turn_a_proposal_into_done_in_any_language(self):
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        ledger = selfdev.LEDGER.read_bytes()
        for index, (language, caption) in enumerate(zip(fl.LANGUAGES,
                ['смёржено самостоятельно', 'merged', 'fusionné', '已合并'])):
            tid = self.task(pid, index)
            with self.subTest(frame=language), fl.use(language), patch.object(selfdev, 'submit', return_value=caption):
                self.finish(tid)
            self.assertEqual(forge.get(tid)['status'], 'submitted')
            self.assertEqual(selfdev.LEDGER.read_bytes(), ledger)
            self.assertEqual((self.repo/'core.py').read_text(), 'VALUE = 1\n')
            self.assertTrue(selfdev.worktree_path(pid).is_dir())
            self.assertFalse(selfdev.restart_requested())

    def test_actual_review_refusal_has_no_git_or_restart_effect(self):
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        before = selfdev.LEDGER.read_bytes()
        with patch.object(selfdev, '_git') as git:
            result = selfdev.submit(pid, 'change fixture value', review='')
        self.assertEqual(result.submission_status, 'refused')
        git.assert_not_called()
        self.assertEqual(selfdev.LEDGER.read_bytes(), before)
        self.assertEqual((self.repo/'core.py').read_text(), 'VALUE = 1\n')
        self.assertTrue(selfdev.worktree_path(pid).exists())
        self.assertFalse(selfdev.restart_requested())
