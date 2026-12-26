"""Exact publication and matrix recovery, with no model or live service."""
import os
from pathlib import Path
import subprocess
import threading
import unittest
from unittest import mock

import forge
import forge_verify
import frame_language as fl
import test_pass23 as cases


class Integration(unittest.TestCase):
    tearDown = cases.ForgeCase.tearDown

    def setUp(self):
        cases.ForgeCase.setUp(self)
        self.enterContext(mock.patch.object(forge, '_UPSTREAMS', self.base / 'upstreams.json'))
        self.enterContext(mock.patch('rails.sync_md', return_value=False))
        self.enterContext(mock.patch.object(fl, 'settings', return_value={
            'lang': 'zh', 'agent': {'frame_language': 'fr'}}))

    def start(self, isolation='direct'):
        return forge.start('fixture', target=str(self.project), isolation=isolation).task_id

    def test_generic_worktree_lost_merge_reply_is_recovered_without_a_second_git_merge(self):
        import forge_roots
        task_id = self.start(isolation='worktree')
        forge.edit(task_id, 'replace', path='app.py', old='41', new='42')
        args = dict(action='finish', task_id=task_id, title='answer 42')
        execution = dict(run_id='run-git', call_id='finish', tool='coding_session', args=args)
        with mock.patch.object(forge.forge_finish, 'merged', side_effect=OSError('lost reply')):
            with self.assertRaisesRegex(OSError, 'lost reply'):
                forge.finish(task_id, title=args['title'], _execution=execution)
        head = forge._git_text(self.project, 'rev-parse', 'HEAD')
        self.assertTrue(forge.get(task_id)['finish_pending'])
        self.assertIn(fl.text('forge.integration.unconfirmed'), forge.abandon(task_id, 'not settled'))
        self.assertIn(fl.text('forge.integration.unconfirmed'), forge._admission_reason(task_id))
        with forge_roots.transaction(self.project, forge.STATE_DIR):
            self.assertIsNone(forge.operation_receipt(**execution))
        # A second ordinary integration can win the race with recovery.
        second = self.start(isolation='worktree')
        forge.edit(second, 'replace', path='README.md', old='demo', new='later')
        later = forge.finish(second, title='advance').receipt['merge_sha']
        self.assertNotEqual(head, later)
        with mock.patch.object(forge, '_run', wraps=forge._run) as runs:
            verdict, proof = forge.operation_receipt(**execution)
            self.assertEqual((verdict, proof['state'], proof['merge_sha']), ('completed', 'merged', head))
            self.assertEqual((proof['historical'], proof['observed_head']), (True, later))
            forge.finish(task_id, title=args['title'], _execution=execution)
            self.assertFalse(any('merge' in call.args[0] or 'commit' in call.args[0] for call in runs.call_args_list))
        self.assertEqual(forge.get(task_id)['status'], 'done')
        self.assertIn('return 42', (self.project / 'app.py').read_text(encoding='utf-8'))

    def test_generic_finish_preserves_ignored_destination(self):
        (self.project / '.git' / 'info' / 'exclude').write_text('local.txt\n', encoding='utf8')
        (self.project / 'local.txt').write_text('local')
        tid = self.start(isolation='worktree')
        wt = Path(forge.get(tid)['worktree_root'])
        (wt / 'local.txt').write_text('proposed')
        subprocess.run(['git', '-C', str(wt), 'add', '-f', 'local.txt'], check=True)
        self.assertEqual(forge.finish(tid).receipt['state'], 'blocked')
        self.assertEqual((self.project / 'local.txt').read_text(), 'local')
        self.assertTrue(wt.exists())

    def test_generic_finish_checkpoint_without_reply_does_not_publish_or_replay(self):
        tid = self.start(isolation='worktree')
        wt = Path(forge.get(tid)['worktree_root'])
        forge.edit(tid, 'replace', path='app.py', old='41', new='42')
        head = forge._git_text(self.project, 'rev-parse', 'HEAD')
        args = dict(action='finish', task_id=tid, title='answer 42')
        call = dict(run_id='run-checkpoint', call_id='finish', tool='coding_session', args=args)
        real_checkpoint = forge.forge_finish.checkpoint

        def lose_reply(*args):
            self.assertEqual(real_checkpoint(*args)[0], 'created')
            raise OSError('checkpoint reply lost')

        with mock.patch.object(forge.forge_finish, 'checkpoint', side_effect=lose_reply):
            with self.assertRaisesRegex(OSError, 'checkpoint reply lost'):
                forge.finish(tid, title=args['title'], _execution=call)
        self.assertIn(fl.text('forge.integration.unconfirmed'), forge._admission_reason(tid))
        with mock.patch.object(forge.forge_finish, 'git', side_effect=AssertionError('unexpected Git activity')):
            verdict, proof = forge.operation_receipt(**call)
        self.assertEqual((verdict, proof['state'], proof['checkpoint_outcome'], proof['publication_started']),
                         ('failed', 'blocked', 'unknown', False))
        self.assertFalse(forge.get(tid).get('finish_pending'))
        self.assertEqual(forge._git_text(self.project, 'rev-parse', 'HEAD'), head)
        self.assertIn('return 42', (wt / 'app.py').read_text(encoding='utf-8'))


    @unittest.skipUnless(os.name == 'posix', 'POSIX descriptor custody')
    def test_checkout_and_worktree_custody_is_passed_to_git(self):
        import forge_roots
        tid = self.start(isolation='worktree')
        task = forge.get(tid)
        forge.edit(tid, 'replace', path='app.py', old='41', new='42')
        execution = dict(run_id='busy', call_id='finish', tool='coding_session',
                         args=dict(action='finish', task_id=tid))
        with forge_roots.transaction(self.project, forge.STATE_DIR):
            self.assertEqual(forge.finish(tid, _execution=execution).receipt['state'], 'refused')
            self.assertEqual(forge.operation_receipt(**execution)[0], 'failed')
        run = subprocess.run
        inherited = []
        self.addCleanup(lambda: [os.close(fd) for fd in inherited])
        def capture(argv, **kwargs):
            if 'merge' in argv:
                inherited.extend(os.dup(fd) for fd in kwargs['pass_fds'])
            return run(argv, **kwargs)
        with mock.patch.object(subprocess, 'run', side_effect=capture):
            self.assertEqual(forge.finish(tid).receipt['state'], 'merged')
        self.assertTrue(inherited)
        # Duplicates model a surviving Git process after Python releases its own copies.
        for root in (self.project, task['worktree_root']):
            with self.assertRaises(TimeoutError), forge_roots.transaction(root, forge.STATE_DIR, .1):
                self.fail('publication custody released early')



    def test_fresh_supervisors_cannot_race_duplicate_or_mismatched_owner(self):
        tid = self.start()
        with mock.patch.object(forge, '_spawn_runner', side_effect=forge._RunnerStartedBeforeError(
                os.getpid(), OSError('log close'))):
            forge.verify(tid, 'start', commands='echo fixture')
        path, = (forge._task_dir(tid) / 'verifications').glob('*/request.json')
        d = path.parent
        req = forge._read_json(path)
        self.assertEqual((req['verification_custody'], req['supervisor_pid']), ('check-tree-v1', os.getpid()))
        self.assertFalse((d / 'result.json').exists())
        for fields in [{'root_binding': {'root_id': 'wrong'}}, {'id': 'wrong'}, {'task_id': 'wrong'},
                       {'root': 'wrong'}, {'scope': 'host'}, {'verification_custody': None}]:
            with self.subTest(fields=fields), mock.patch.object(forge_verify, '_run_one') as launch:
                forge._atomic_json(path, {**req, **fields})
                self.assertEqual(forge_verify.run(path), 2)
                launch.assert_not_called()
                self.assertFalse((d / 'result.json').exists())
        (d / 'stop.json').unlink()
        forge._atomic_json(path, req)
        running = threading.Event()
        release = threading.Event()
        def hold(*args):
            running.set()
            self.assertTrue(release.wait(5))
            return {'status': 'passed', 'exit': 0}
        with mock.patch.object(forge_verify, '_run_one', side_effect=hold) as launch:
            result = []
            thread = threading.Thread(target=lambda: result.append(forge_verify.run(path)))
            thread.start()
            try:
                self.assertTrue(running.wait(5))
                self.assertEqual(forge_verify.run(path), 2)
            finally:
                release.set()
                thread.join(5)
            self.assertEqual(result, [0])
            raw = (d / 'result.json').read_bytes()
            self.assertEqual(forge_verify.run(path), 0)
            self.assertEqual((d / 'result.json').read_bytes(), raw)
            launch.assert_called_once()
            self.assertEqual(forge._unit_state(d)['status'], 'passed')

    def test_interrupted_claim_never_restarts_a_command(self):
        tid = self.start()
        with mock.patch.object(forge, '_spawn_runner', return_value=os.getpid()):
            forge.verify(tid, 'start', commands='echo fixture')
        path, = (forge._task_dir(tid) / 'verifications').glob('*/request.json')
        with mock.patch.object(forge_verify, '_write', side_effect=OSError('lost state publication')):
            with self.assertRaises(OSError):
                forge_verify.run(path)
        with mock.patch.object(forge_verify, '_run_one') as launch:
            self.assertEqual(forge_verify.run(path), 2)
            launch.assert_not_called()

    def test_process_stays_running_after_log_close_failure(self):
        tid = self.start()
        with mock.patch.object(forge, '_spawn_runner', side_effect=forge._RunnerStartedBeforeError(
                os.getpid(), OSError('log close'))):
            forge.process(tid, 'start', command='echo fixture')
        path, = (forge._task_dir(tid) / 'processes').glob('*/request.json')
        req = forge._read_json(path)
        self.assertEqual((req['status'], req['supervisor_pid']), ('running', os.getpid()))
        self.assertFalse((path.parent / 'result.json').exists())

    def test_forged_request_or_dirty_checkout_cannot_justify_a_merge(self):
        tid = self.start('worktree')
        root = Path(forge.get(tid)['root'])
        (root / 'new.txt').write_text('new')
        call = dict(run_id='run', call_id='finish', tool='coding_session', args=dict(action='finish', task_id=tid))
        with mock.patch.object(forge.forge_finish, 'merged', side_effect=OSError('reply lost')):
            with self.assertRaises(OSError):
                forge.finish(tid, _execution=call)
        current = forge.get(tid)
        row = current['finish_operations'][current['finish_pending']['operation_id']]
        self.assertEqual(row['state'], 'merging')
        for key in ['operation_id', 'source', 'target_old', 'tree_sha']:
            with self.subTest(key=key):
                self.assertIsNone(forge.forge_finish.merged(forge._run, self.project, {**row, key: '0'*40}, historical=True))
        (self.project / 'other.txt').write_text('other')
        self.assertIsNone(forge.operation_receipt(**call))
        self.assertEqual(forge.reconcile_submitted_tasks(), 0)
        (self.project / 'other.txt').unlink()
        self.assertEqual(forge.reconcile_submitted_tasks(), 1)
        self.assertTrue(root.exists())
        self.assertIn(forge.operation_receipt(**call)[1]['merge_sha'], forge.inspect(tid, 'status'))
