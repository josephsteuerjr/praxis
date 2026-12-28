"""Linux only: real controlled proposal stages and offline Forge critic replay."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

import forge
import forge_battery
import forge_review as review
import forge_review_diff
import forge_review_windows as windows
import selfdev
import test_forge_review_packing as packing
from test_forge_review_windows import read
from test_selfdev import _sh, _track, RV
import work_receipts


@unittest.skipUnless(sys.platform == 'linux', 'controlled Linux proposal worktree')
class ProposalDiff(unittest.TestCase):
    def setUp(self):
        self.worker = packing.Packing()
        self.worker.setUp()
        self.addCleanup(self.worker.doCleanups)
        self.tid = self.worker.tid
        self.repo = self.worker.root
        self.base = self.worker.fixture.base
        self.enterContext(patch.multiple(selfdev, REPO=self.repo, LEDGER=self.base / 'ledger.json',
                                         POLICY_FILE=self.base / 'policy.json', JOURNAL_DIR=self.base / 'notes'))
        for args in [('init', '-q', '-b', 'master'), ('config', 'user.name', 'test'),
                     ('config', 'user.email', 'test@example.org')]:
            result = _sh(self.repo, 'git', *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.tip = _track(self.repo, ('.gitignore', b'.env\n.proposals/\n'),
                          ('.gitattributes', b'code.py -diff\n'), ('bin/run', b'#!/bin/sh\n', 0o644),
                          ('old', b'old behavior'), ('dep.py', b'# other\n' * 2000 + b'API = 3\n'),
                          ('font.woff2', b'\x00\xfffont'))
        proposal = selfdev.begin('review diff')
        self.assertTrue(proposal['ok'], proposal)
        self.pid = proposal['id']
        self.root = Path(proposal['path']).resolve()
        forge._save_task(dict(self.worker.fixture.task, root=str(self.root), worktree_root=str(self.root),
                              cleanup='selfdev', isolation='proposal-worktree', proposal_id=self.pid,
                              branch='proposal/' + self.pid, base_commit=self.tip))

    def prepare(self, **args):
        state = json.loads(review.command(self.tid, action='prepare', **args))
        where, record = review._record(self.tid, state['id'])
        subject = review.validate_snapshot(where, record['subject_sha256'])
        self.assertEqual(state['scope'], 'proposal diff')
        self.assertEqual(state['current_eligibility'], 'current')
        return where, record, subject

    def test_start_from_catalog_has_one_coordinator_and_can_prepare(self):
        import agent
        import catalog_families
        with patch.object(forge, 'REPO', self.repo), patch.object(agent, 'tool_journal'), \
                patch.object(agent, '_active_chat', return_value=''), \
                patch.object(forge, '_arm_upstreams'), patch.object(forge, '_id', return_value='code-abcdef12'):
            before = len(selfdev.all_items())
            reply = catalog_families.proposal('start', reason='reviewable edit')
            self.assertEqual(len(selfdev.all_items()), before + 1, reply)
            task = forge.get('code-abcdef12')
            self.assertIn("review_task_id='code-abcdef12'", reply)
            self.assertIn(task['proposal_id'], reply)
            self.assertEqual(Path(task['root']), selfdev.worktree_path(task['proposal_id']).resolve())
            (Path(task['root']) / 'code.py').write_text('answer = 7\n')
            status = review.prepare(task['id'])
            self.assertEqual(status['proposal']['proposal_id'], task['proposal_id'])
            self.assertEqual(status['proposal']['changed_paths'], ['code.py'])

    def test_both_images_modes_rename_and_optional_context(self):
        (self.root / 'old').rename(self.root / 'new file')
        (self.root / 'code.py').write_bytes(b'answer = 2\r\n')
        (self.root / 'bin/run').chmod(0o755)
        paths = ['old', 'new file', 'bin/run', 'code.py']
        for wrong in (paths[:-1], paths + ['dep.py']):
            with self.assertRaisesRegex(ValueError, 'complete target_old'):
                review.prepare(self.tid, paths=wrong)
        folder, record, subject = self.prepare(paths=paths)
        self.assertEqual(subject['proposal']['target_old'], self.tip)
        self.assertEqual(subject['proposal']['changed_paths'], sorted(paths))
        self.assertEqual(set(subject['manifests']['base']), {'old', 'code.py', 'bin/run'})
        self.assertEqual(review.required_files(subject), {'diff/changes.patch'})
        self.assertNotIn('.env', subject['manifests']['candidate'])
        self.assertIn('font.woff2', subject['manifests']['candidate'])
        raw = (folder / 'diff/changes.patch').read_bytes()
        for fragment in (b'-answer = 1\n', b'+answer = 2\r\n', b'old mode 100644\nnew mode 100755',
                         b'deleted file mode', b'new file mode', b'-old behavior', b'+old behavior',
                         b'No newline at end of file'):
            self.assertIn(fragment, raw)
        self.assertNotIn(b'font.woff2', raw)
        source = windows.Source(folder, subject, record['subject_sha256'])
        hit = source.page(dict(action='read', side='candidate', path='dep.py', find='API'),
                          100, protocol=windows.CURRENT)
        self.assertIn('API = 3', hit['text'])
        prior = source.page(dict(action='read', side='base', path='old'), 50, protocol=windows.CURRENT)
        self.assertEqual(prior['text'], 'old behavior')
        with selfdev._proposal_stage(self.pid) as stage:
            selfdev._assert_review_tree(stage, subject, record)
            for side, name in [('diff', 'changes.patch'), ('candidate', 'dep.py'), ('base', 'old')]:
                forged = deepcopy(subject)
                forged['manifests'][side][name]['sha256'] = '0' * 64
                with self.assertRaises(RuntimeError):
                    selfdev._assert_review_tree(stage, forged, record)
            for wrong in (dict(task_id='code-99999999'), dict(id='review-' + '0' * 16)):
                with self.assertRaisesRegex(RuntimeError, 'не принадлежит'):
                    selfdev._assert_review_tree(stage, dict(subject, **wrong), record)
            with self.assertRaisesRegex(RuntimeError, 'не принадлежит'):
                selfdev._assert_review_tree(stage, subject, dict(record, sources={'candidate': str(self.repo)}))
        (self.root / 'dep.py').write_bytes(b'new ABI')
        self.assertEqual(review.status(self.tid, record['id'])['current_eligibility'], 'stale')
        (folder / 'candidate/dep.py').write_bytes(b'changed frozen bytes')
        with self.assertRaisesRegex(ValueError, 'frozen review source changed'):
            review.status(self.tid, record['id'])

    def _critic(self, *reads):
        sdk = self.worker.sdk
        sdk.first_reads = [read('changes.patch', side='diff'), *reads]
        create = sdk.create

        def respond(**kwargs):
            response = create(**kwargs)
            message = response.choices[0].message
            if message.content:
                report = json.loads(message.content)
                report['coverage'] = ['diff/changes.patch']
                message.content = json.dumps(report)
            return response

        self.enterContext(patch.object(sdk, 'create', side_effect=respond))
        self.worker.start()
        self.worker.run_critic()
        rid = self.worker.rid
        state = review.status(self.tid, rid)
        self.assertEqual(state['verdict'], 'clear', state['critics'])
        self.assertEqual(state['expected_files'], 1)
        return rid

    def test_real_critic_partial_context_publish_and_submit(self):
        (self.root / 'old').unlink()
        rid = self._critic(read('dep.py', limit=10), read('old', side='base'))
        state = review.status(self.tid, rid)
        folder, record = review._record(self.tid, rid)
        outcome = dict(review_id=rid, subject_sha256=record['subject_sha256'],
                       critics=state['critics'], verdict='clear')
        self.assertTrue(work_receipts.publishable_review(self.base, record, outcome))
        with patch.object(selfdev, 'should_automerge', return_value=False):
            message = selfdev.submit(self.pid, 'removed old', review=RV, review_task_id=self.tid,
                                     review_id=rid, skip_tests=True)
        self.assertEqual(selfdev.get(self.pid)['status'], 'proposed', message)
        (folder / 'base/old').write_bytes(b'not what the critic saw')
        self.assertFalse(work_receipts.publishable_review(self.base, record, outcome))
        with selfdev._proposal_stage(self.pid) as stage:
            self.assertNotEqual(selfdev.reviewer_gate('', self.tid, rid, stage=stage)['status'], 'ok')

    def _ordinary_clear(self, source, paths=None):
        # A normal Forge task, real admission and critic replay, offline SDK.
        tid = 'code-11223344'
        forge._save_task(dict(self.worker.fixture.task, id=tid, root=str(source), isolation='direct'))
        rid = review.prepare(tid, paths=paths)['id']
        state = review.start(tid, rid)
        self.worker.directory = forge._unit_dir(state['review_task_id'], 'agents', state['units'][0]['id'])
        self.worker.request = self.worker.directory / 'request.json'
        self.worker.run_critic()
        state = review.status(tid, rid)
        self.assertEqual((state['verdict'], state['current_eligibility']), ('clear', 'current'), state)
        with selfdev._proposal_stage(self.pid) as stage:
            self.assertNotEqual(selfdev.reviewer_gate('', tid, rid, stage=stage)['status'], 'ok')
        return tid, rid

    def test_ordinary_selected_clear_with_identical_after_bytes_cannot_submit(self):
        other = self.base / 'other'
        other.mkdir()
        for root in (self.root, other):
            (root / 'code.py').write_bytes(b'answer = 2\n')
        (other / 'dep.py').write_bytes(b'API = 999\n')
        tid, rid = self._ordinary_clear(other, ['code.py'])
        with patch.object(selfdev, 'should_automerge', return_value=False):
            reply = selfdev.submit(self.pid, 'update answer', review=RV, review_task_id=tid,
                                   review_id=rid, override_reason='not a substitute', skip_tests=True)
        self.assertEqual(selfdev.get(self.pid)['status'], 'building', reply)
        self.assertEqual(review.status(tid, rid)['verdict'], 'clear')
        self.assertEqual(_sh(self.repo, 'git', 'rev-parse', 'HEAD').stdout.strip(), self.tip)

    def test_ordinary_full_clear_on_identical_sources_cannot_cover_excluded_or_deleted_bytes(self):
        (self.root / 'font.woff2').unlink()
        (self.root / 'memory').mkdir()
        (self.root / 'memory/note').write_bytes(b'excluded fixture\n')
        # A normal source copy has no worktree .git pointer in the inventory.
        other = shutil.copytree(self.root, self.base / 'other', ignore=shutil.ignore_patterns('.git'))
        tid, rid = self._ordinary_clear(other)
        with self.assertRaisesRegex(review.PreflightRefusal, 'excluded path'):
            review.prepare(self.tid)
        with patch.object(selfdev, 'should_automerge', return_value=False):
            reply = selfdev.submit(self.pid, 'delete font', review=RV, review_task_id=tid,
                                   review_id=rid, skip_tests=True)
        self.assertEqual(selfdev.get(self.pid)['status'], 'building', reply)
        self.assertTrue((self.repo / 'font.woff2').exists())

    def test_clear_no_longer_authorizes_apply_after_coordinator_loses_ownership(self):
        (self.root / 'old').unlink()
        rid = self._critic()
        with patch.object(selfdev, 'should_automerge', return_value=False):
            reply = selfdev.submit(self.pid, 'delete old', review=RV, review_task_id=self.tid,
                                   review_id=rid, skip_tests=True)
        self.assertEqual(selfdev.get(self.pid)['status'], 'proposed', reply)
        original = forge.get(self.tid)
        for changes in (dict(proposal_id='other'), dict(isolation='direct'), dict(branch='unrelated')):
            forge._save_task(dict(original, **changes))
            self.assertEqual(review.status(self.tid, rid)['verdict'], 'clear')
            with selfdev._proposal_stage(self.pid) as stage:
                self.assertNotEqual(selfdev.reviewer_gate('', self.tid, rid, stage=stage)['status'], 'ok')
            self.assertFalse(selfdev.apply(self.pid)['ok'])
            self.assertFalse(selfdev.get(self.pid).get('merge_intent'))
            self.assertTrue((self.repo / 'old').exists())

    def test_opaque_deletion_and_nul_addition_never_clear(self):
        (self.root / 'font.woff2').unlink()
        (self.root / 'new.bin').write_bytes(b'a\0b')
        (self.root / 'code.py').write_bytes(b'visible = 2\n')
        self.worker.start()
        state = self.worker.run_critic()
        self.assertEqual(set(state['review_book']['opaque']), {'base/font.woff2', 'candidate/new.bin'})
        rid = self.worker.rid
        folder, record = review._record(self.tid, rid)
        subject = review.validate_snapshot(folder, record['subject_sha256'])
        self.assertEqual(review.required_files(subject), {'base/font.woff2', 'candidate/new.bin', 'diff/changes.patch'})
        self.assertIn('+visible = 2', (folder / 'diff/changes.patch').read_text())
        self.assertEqual(review.status(self.tid, rid)['verdict'], 'insufficient')

    def test_deleted_credential_is_never_frozen_or_dispatched(self):
        tip = _track(self.repo, ('sensitive', b'sk-' + b'x' * 40))
        self.assertEqual(_sh(self.root, 'git', 'merge', '--ff-only', tip).returncode, 0)
        (self.root / 'sensitive').unlink()
        with self.assertRaisesRegex(ValueError, 'possible credential'):
            review.prepare(self.tid)
        self.assertEqual(review.list_reviews(self.tid)['reviews'], [])

    def test_same_proposal_tree_different_target_tip_is_stale(self):
        (self.root / 'old').unlink()
        folder, record, subject = self.prepare()
        result = _sh(self.repo, 'git', 'commit', '--allow-empty', '-qm', 'next tip')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(review.status(self.tid, record['id'])['current_eligibility'], 'stale')
        with selfdev._proposal_stage(self.pid) as stage:
            tree = stage.observed['proposal_tree_sha']
            self.assertEqual(tree, subject['proposal']['proposal_tree_sha'])
            with self.assertRaises(RuntimeError):
                selfdev._assert_review_tree(stage, subject, record)

    def test_missing_approval_cannot_publish_the_draft(self):
        def refs():
            return [_sh(self.root, 'git', op, *args).stdout for op, args in
                    [('rev-parse', ['HEAD']), ('ls-files', ['--stage'])]]
        before = refs()
        (self.root / 'code.py').write_bytes(b'answer = 7\n')
        forge._atomic_json(forge._task_dir(self.tid) / 'control.json', {'action': 'pause'})
        reply = selfdev.submit(self.pid, 'change', review=RV, skip_tests=True)
        self.assertIn('CLEAR', reply)
        self.assertEqual(refs(), before)

    def test_direct_submission_and_deferred_apply_respect_the_owner(self):
        (self.root / 'code.py').write_bytes(b'answer = 7\n')
        rid = self._critic(read('dep.py'))
        args = dict(review=RV, skip_tests=True, review_task_id=self.tid, review_id=rid)
        with patch.object(forge, '_shared_writer_reason', return_value='writer busy'):
            self.assertIn('writer busy', selfdev.submit(self.pid, 'change', **args))
        with patch.object(selfdev, 'should_automerge', return_value=False):
            selfdev.submit(self.pid, 'change', **args)
        self.assertEqual(selfdev.get(self.pid)['status'], 'proposed')
        forge._atomic_json(forge._task_dir(self.tid) / 'control.json', {'action': 'pause'})
        self.assertIn('pause', selfdev.apply(self.pid)['msg'])
        self.assertEqual((self.repo / 'code.py').read_bytes(), b'answer = 1\n')
        self.assertTrue(self.root.is_dir())

    def test_direct_submit_and_apply_keep_the_checkout_for_unfinished_units(self):
        (self.root / 'code.py').write_bytes(b'answer = 7\n')
        args = dict(review=RV, skip_tests=True, review_task_id=self.tid, review_id=self._critic())
        with patch.object(selfdev, 'should_automerge', return_value=False):
            selfdev.submit(self.pid, 'change', **args)
        self.assertEqual(selfdev.get(self.pid)['status'], 'proposed')
        for role, status in (('scout', 'running'), ('worker', 'queued'), ('reviewer', 'unknown')):
            with self.subTest(role=role, status=status):
                unit, _ = self.worker.fixture.unit(role=role, status=status, root=str(self.root),
                                                  **({'supervisor_pid': 999999} if status == 'running' else {}))
                if status == 'unknown':
                    forge._atomic_json(unit / 'stop.json', {'state': 'unresolved'})
                before = (unit / 'request.json').read_bytes()
                with patch.object(forge, '_pid_alive', return_value=True):
                    self.assertEqual(forge._unit_state(unit)['status'], status)
                    self.assertIn('blocked', forge._finish_survey(self.tid))
                    with (patch.object(forge, '_finish_survey', side_effect=AssertionError('full survey')),
                          patch.object(selfdev, '_submit_once', side_effect=AssertionError('submit admitted')),
                          patch.object(selfdev, '_apply_current', side_effect=AssertionError('apply admitted'))):
                        reply = selfdev.submit(self.pid, 'change', **args)
                        self.assertEqual(reply.receipt['state'], 'blocked')
                        self.assertIn(unit.name, reply)
                        decision = selfdev.apply(self.pid)
                        self.assertFalse(decision['ok'])
                        self.assertIn(unit.name, decision['msg'])
                self.assertEqual((unit / 'request.json').read_bytes(), before)
                self.assertFalse((unit / 'result.json').exists())
                self.assertTrue(self.root.is_dir())
                self.assertEqual(_sh(self.repo, 'git', 'rev-parse', 'HEAD').stdout.strip(), self.tip)

    def test_recovered_publication_does_not_close_a_new_reader_queue(self):
        (self.root / 'code.py').write_bytes(b'answer = 7\n')
        args = dict(review=RV, skip_tests=True, review_task_id=self.tid, review_id=self._critic())
        with patch.object(selfdev, 'should_automerge', return_value=False):
            selfdev.submit(self.pid, 'change', **args)
        with patch.object(selfdev, '_finish_merge', return_value={'ok': False}):
            self.assertFalse(selfdev.apply(self.pid)['ok'])
        unit, _ = self.worker.fixture.unit(role='scout', status='queued', root=str(self.root))
        self.assertTrue(selfdev.apply(self.pid)['ok'])
        self.assertEqual(selfdev.get(self.pid)['status'], 'merged')
        self.assertTrue(self.root.is_dir())
        forge.reconcile_submitted_tasks()
        self.assertEqual(forge.get(self.tid)['status'], 'active')
        forge._atomic_json(unit / 'result.json', dict(status='done'))
        # A completed scout doesn't imply that the logical team is done.
        directory = forge._task_dir(self.tid)
        plan = forge.forge_swarm.create(directory, [dict(id='a', role='scout', brief='read'),
                                                dict(id='b', role='scout', brief='compare', deps=['a'])])
        plan['started'] = True
        plan['nodes'][0].update(agent_id=unit.name, status='done')
        forge.forge_swarm.save(directory, plan)
        forge.reconcile_submitted_tasks()
        self.assertEqual(forge.get(self.tid)['status'], 'active')
        plan['nodes'][1].update(status='cancelled', mesh_cancel={'state': 'settled'})
        forge.forge_swarm.save(directory, plan)
        forge.reconcile_submitted_tasks()
        self.assertEqual(forge.get(self.tid)['status'], 'done')

    def test_interrupted_finish_after_draft_recovers_without_replaying_submit(self):
        (self.root / 'code.py').write_bytes(b'answer = 7\n')
        args = dict(task_id=self.tid, review=RV, review_id=self._critic())
        call = dict(run_id='run-crash', call_id='draft', tool='coding_session', args=dict(action='finish', **args))
        with patch.object(selfdev, '_submitted_tests', side_effect=ValueError('interrupted read')):
            with self.assertRaisesRegex(ValueError, 'interrupted read'):
                forge.finish(**args, _execution=call)
        op = forge.get(self.tid)['finish_pending']
        self.assertEqual(selfdev.submission_receipt(self.pid, op)['state'], 'pending')
        self.assertIsNone(selfdev.recover_submission(self.pid, op))  # no Forge lock/owner evidence
        draft = _sh(self.root, 'git', 'rev-parse', 'HEAD').stdout.strip()
        self.assertNotEqual(draft, self.tip)  # the proposal branch already moved
        with (patch.object(selfdev, 'submit', side_effect=AssertionError('submit replay')),
              patch.object(selfdev, 'apply', side_effect=AssertionError('apply replay')),
              patch.object(selfdev, '_cleanup', side_effect=AssertionError('worktree cleanup'))):
            with selfdev._file_lock(selfdev.LEDGER.parent / '.state' / 'proposals.lock'):
                self.assertIsNone(forge.operation_receipt(**call))
            self.assertEqual(selfdev.submission_receipt(self.pid, op)['state'], 'pending')
            with patch.object(forge, '_save_task', side_effect=OSError('lost card write')):
                self.assertIsNone(forge.operation_receipt(**call))
            durable = selfdev.submission_receipt(self.pid, op)
            self.assertEqual(durable['state'], 'blocked')
            self.assertEqual(forge.get(self.tid)['finish_pending'], op)
            verdict, proof = forge.operation_receipt(**call)
            self.assertEqual((verdict, proof['state'], proof['draft_outcome']), ('failed', 'blocked', 'unknown'))
            self.assertIs(proof['target_publication_started'], False)
            self.assertEqual(proof['submit_receipt_sha256'], durable['receipt_sha256'])
            self.assertEqual(forge.finish(**args, _execution=call).receipt['state'], 'blocked')
        self.assertNotIn('finish_pending', forge.get(self.tid))
        self.assertEqual(_sh(self.root, 'git', 'rev-parse', 'HEAD').stdout.strip(), draft)
        self.assertEqual(_sh(self.repo, 'git', 'rev-parse', 'HEAD').stdout.strip(), self.tip)
        with patch.object(selfdev, 'should_automerge', return_value=False):
            reply = selfdev.submit(self.pid, 'new decision', review=RV, review_task_id=self.tid,
                                   review_id=args['review_id'], skip_tests=True)
        self.assertEqual(selfdev.get(self.pid)['status'], 'proposed', reply)
        self.assertEqual(forge.operation_receipt(**call)[1], proof)

    def test_finish_interrupted_before_ledger_admission_is_swept_only_for_its_owner(self):
        with patch.object(selfdev, 'submit', side_effect=OSError('before admission')):
            with self.assertRaisesRegex(OSError, 'before admission'):
                forge.finish(self.tid, review=RV)
        task = forge.get(self.tid)
        op = task['finish_pending']
        self.assertIsNone(selfdev.submission_receipt(self.pid, op))
        forge._save_task(dict(task, branch='unrelated'))
        forge.reconcile_submitted_tasks()
        self.assertEqual(forge.get(self.tid)['finish_pending'], op)
        self.assertIsNone(selfdev.submission_receipt(self.pid, op))
        forge._save_task(task)
        forge.reconcile_submitted_tasks()
        self.assertNotIn('finish_pending', forge.get(self.tid))
        self.assertEqual(selfdev.submission_receipt(self.pid, op)['state'], 'blocked')
        self.assertEqual(selfdev.get(self.pid)['status'], 'building')

    def test_finish_recovery_preserves_unknown_or_conflicting_evidence(self):
        call = dict(run_id='run-crash', call_id='unknown', tool='coding_session',
                    args=dict(action='finish', task_id=self.tid))
        op = forge.forge_finish.identity('coding_session', call)
        forge._record_finish(forge.get(self.tid), op, 'submitting', 'unfinished')
        proposal = selfdev.get(self.pid)
        for state, intent in (('pending', {}), ('pending', {'submit_operation': {'operation_id': 'other'}}),
                              ('unknown', None), ('missing', None), ('damaged', None)):
            with self.subTest(state=state, intent=intent):
                receipt = selfdev._submit_record(proposal, op, state, 'unfinished')
                if state == 'damaged':
                    receipt['state'] = 'pending'
                table = {} if state == 'missing' else {op['operation_id']: receipt}
                before = selfdev._update(self.pid, status='proposed', merge_intent=intent,
                                         submit_operation=op, submit_operations=table)
                self.assertIsNone(forge.operation_receipt(**call))
                self.assertEqual(forge.get(self.tid)['finish_pending'], op)
                self.assertEqual(selfdev.get(self.pid), before)

    def test_interrupted_finish_after_submission_does_not_repeat_apply(self):
        (self.root / 'code.py').write_bytes(b'answer = 7\n')
        args = dict(task_id=self.tid, review=RV, review_id=self._critic(), skip_tests=True)
        call = dict(run_id='run-crash', call_id='apply', tool='coding_session', args=dict(action='finish', **args))
        with patch.object(selfdev, 'apply', side_effect=OSError('before intent')) as apply:
            with self.assertRaisesRegex(OSError, 'before intent'):
                forge.finish(**args, _execution=call)
            before = selfdev.get(self.pid)
            self.assertEqual(before['status'], 'proposed')
            self.assertEqual(before['submit_operation'], forge.get(self.tid)['finish_pending'])
            self.assertFalse(before.get('merge_intent'))
            verdict, proof = forge.operation_receipt(**call)
            self.assertEqual((verdict, proof['state']), ('failed', 'blocked'))
            apply.assert_called_once()
        after = selfdev.get(self.pid)
        for key in ('status', 'submit_operation', 'review_id', 'tests', 'reviewed_commit'):
            self.assertEqual(after[key], before[key])
        self.assertNotIn('finish_pending', forge.get(self.tid))
        self.assertEqual(_sh(self.repo, 'git', 'rev-parse', 'HEAD').stdout.strip(), self.tip)

    def test_critic_and_verification_receive_the_actual_integration(self):
        (self.root / 'code.py').write_bytes(b'from dep import API\nanswer = API + 1\n')
        tip = _track(self.repo, ('dep.py', b'API = 4\n'), ('test_dep.py', b'from dep import API\n'))
        with self.assertRaisesRegex(review.PreflightRefusal, 'complete target_old'):
            review.prepare(self.tid, paths=['code.py', 'dep.py'])
        rid = self._critic(read('dep.py'))
        folder, record = review._record(self.tid, rid)
        subject = review.validate_snapshot(folder, record['subject_sha256'])
        proposal = subject['proposal']
        self.assertEqual(proposal['target_old'], tip)
        self.assertNotEqual(proposal['proposal_tree_sha'], proposal['tree_sha'])
        self.assertEqual(proposal['changed_paths'], ['code.py'])
        self.assertIn('test_dep.py', subject['manifests']['candidate'])
        pages = [json.loads(msg['content']) for request in self.worker.sdk.requests
                 for msg in request['messages'] if msg['role'] == 'tool']
        self.assertIn('API = 4\n', [p.get('text') for p in pages if p.get('path') == 'dep.py'])
        delta = next(p['text'] for p in pages if p.get('path') == 'changes.patch')
        self.assertNotIn('dep.py', delta)
        self.assertIn('+answer = API + 1', delta)
        plan = forge_battery.prepare(self.tid, rid)
        self.assertEqual(plan['manifest'], subject['manifests']['candidate'])
        self.assertEqual((Path(plan['root']) / 'dep.py').read_bytes(), b'API = 4\n')
        self.assertTrue((self.root / 'dep.py').read_bytes().endswith(b'API = 3\n'))
        with patch('immune.review', return_value=('warn', 'offline fixture')), \
                patch.object(selfdev, '_start_test_verification', side_effect=AssertionError('unexpected launch')):
            message = selfdev.submit(self.pid, 'update calculation', review=RV, skip_tests=True,
                                     review_task_id=self.tid, review_id=rid)
        merged = selfdev.get(self.pid)
        self.assertEqual(merged['status'], 'merged', message)
        self.assertEqual(merged['reviewer_tree'], proposal['proposal_tree_sha'])
        self.assertEqual(_sh(self.repo, 'git', 'rev-parse', 'HEAD^{tree}').stdout.strip(), proposal['tree_sha'])

    def test_drifted_draft_snapshot_never_witnesses_integration(self):
        (self.root / 'code.py').write_bytes(b'answer = 2\n')
        _track(self.repo, ('dep.py', b'API = 4\n'))
        _, record, subject = self.prepare(paths=['code.py'])
        prior = deepcopy(subject)
        del prior['proposal']['projection']
        self.assertFalse(forge_review_diff.current(prior['proposal'], self.root))
        with selfdev._proposal_stage(self.pid) as stage:
            draft = stage.observed['proposal_tree_sha']
            with self.assertRaises(RuntimeError):
                selfdev._assert_review_tree(stage, prior, record)
            for scope in ('selected paths', 'complete nonprivate source roots'):
                legacy = dict(scope=scope, manifests={'candidate': review.inventory(self.root)})
                with self.assertRaisesRegex(RuntimeError, 'интеграции'):
                    selfdev._assert_review_tree(stage, legacy, record)
            wrong = deepcopy(subject)
            wrong['proposal']['proposal_tree_sha'] = '0' * len(draft)
            with self.assertRaises(RuntimeError):
                selfdev._assert_review_tree(stage, wrong, record)

    def test_target_change_after_clear_blocks_submit_even_with_skip(self):
        (self.root / 'code.py').write_bytes(b'answer = 2\n')
        rid = self._critic()
        tip = _track(self.repo, ('dep.py', b'API = 4\n'))
        state = review.status(self.tid, rid)
        self.assertEqual((state['verdict'], state['current_eligibility']), ('clear', 'stale'))
        message = selfdev.submit(self.pid, 'update calculation', review=RV, skip_tests=True,
                                 review_task_id=self.tid, review_id=rid)
        self.assertIn('CLEAR', message)
        self.assertEqual(selfdev.get(self.pid)['status'], 'building')
        self.assertEqual(_sh(self.repo, 'git', 'rev-parse', 'HEAD').stdout.strip(), tip)

    def test_only_a_proven_merge_conflict_is_a_preflight_refusal(self):
        (self.root / 'code.py').write_bytes(b'answer = 2\n')
        _track(self.repo, ('code.py', b'answer = 3\n'))
        with self.assertRaisesRegex(review.PreflightRefusal, 'конфликтует'):
            review.prepare(self.tid)
        with patch.object(selfdev, '_compose_proposal', side_effect=RuntimeError('unexpected git failure')):
            with self.assertRaisesRegex(RuntimeError, 'unexpected git failure'):
                review.prepare(self.tid)
        legacy = forge.get(self.tid)
        del legacy['max_active_workers']
        forge._save_task(legacy)
        with self.assertRaises(review._InvalidReviewInput) as failure:
            review.prepare(self.tid)
        self.assertNotIsInstance(failure.exception, review.PreflightRefusal)
        self.assertIn('max_active_workers', forge.get(self.tid))
        self.assertFalse((forge._task_dir(self.tid) / 'reviews').exists())
