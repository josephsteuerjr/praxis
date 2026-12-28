"""Desktop Selfdev: uncommitted draft → integrated snapshot → offline critic and receipts."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import forge
import forge_review as review
import forge_review_diff as delta
import forge_review_windows as windows
import frame_language
import selfdev
import selfdev_gate as gate
import test_forge_review_packing as packing
from test_forge_review_windows import read
import work_receipts


@unittest.skipUnless(shutil.which('git'), 'Git-managed local proposal required')
class ProposalDiff(unittest.TestCase):
    def setUp(self):
        self.worker = packing.Packing()
        self.worker.setUp()
        self.addCleanup(self.worker.doCleanups)
        self.tid, self.repo = self.worker.tid, self.worker.root.resolve()
        self.base = self.worker.fixture.base
        self.enterContext(patch.multiple(selfdev, REPO=self.repo, LEDGER=self.base / 'ledger.json',
                                         POLICY_FILE=self.base / 'policy.json', JOURNAL_DIR=self.base / 'notes'))
        self.enterContext(frame_language.use('en'))
        gate.git(self.repo, 'init', '-q', '-b', 'master')
        gate.git(self.repo, 'config', 'core.autocrlf', 'false')
        self.tip = self.track({'.gitignore': b'.env\n.proposals/\n', '.gitattributes': b'code.py -diff\n',
                               'code.py': b'answer = 1\n', 'old': b'old behavior',
                               'dep.py': b'# other\n' * 2000 + b'API = 3\n', 'font.woff2': b'\x00\xfffont'})
        proposal = selfdev.begin('review diff')
        self.assertTrue(proposal['ok'], proposal)
        self.pid = proposal['id']
        self.root = Path(proposal['path']).resolve()
        forge._save_task(dict(self.worker.fixture.task, root=str(self.root), worktree_root=str(self.root),
                              cleanup='selfdev', isolation='proposal-worktree', proposal_id=self.pid,
                              branch='proposal/' + self.pid, base_commit=self.tip))

    def track(self, files):
        for name, data in files.items():
            (self.repo / name).write_bytes(data)
        gate.git(self.repo, 'add', '-A')
        gate.git(self.repo, 'commit', '-qm', 'fixture')
        return gate.git(self.repo, 'rev-parse', 'HEAD').strip()

    def prepare(self, **args):
        state = json.loads(review.command(self.tid, action='prepare', **args))
        where, record = review._record(self.tid, state['id'])
        subject = review.validate_snapshot(where, record['subject_sha256'])
        self.assertEqual(state['scope'], 'proposal diff')
        self.assertEqual(state['current_eligibility'], 'current')
        return where, record, subject

    def test_deletion_rename_eol_mode_assertion_and_frozen_dependencies(self):
        (self.root / 'old').rename(self.root / 'new file')
        (self.root / 'code.py').write_bytes(b'answer = 2\r\n')
        # Simulate the executable bit via Git even on Windows, where chmod cannot store it.
        gate.git(self.root, 'config', 'core.filemode', 'false')
        gate.git(self.root, 'update-index', '--chmod=+x', 'code.py')
        paths = ['old', 'new file', 'code.py']
        index = gate.git(self.root, 'ls-files', '--stage')
        with frame_language.use('fr'), self.assertRaisesRegex(review.PreflightRefusal, 'chemins modifiés'):
            review.prepare(self.tid, paths=paths[:-1])
        with self.assertRaisesRegex(review.PreflightRefusal, 'target_old'):
            review.prepare(self.tid, paths=paths + ['dep.py'])
        folder, record, subject = self.prepare(paths=paths)
        self.assertEqual(gate.git(self.root, 'ls-files', '--stage'), index)
        self.assertEqual(gate.git(self.root, 'rev-parse', 'HEAD').strip(), self.tip)
        self.assertEqual(subject['proposal']['target_old'], self.tip)
        self.assertEqual(subject['proposal']['changed_paths'], sorted(paths))
        self.assertEqual(set(subject['manifests']['base']), {'old', 'code.py'})
        self.assertEqual(review.required_files(subject), {'diff/changes.patch'})
        self.assertNotIn('.env', subject['manifests']['candidate'])
        self.assertIn('font.woff2', subject['manifests']['candidate'])
        raw = (folder / 'diff/changes.patch').read_bytes()
        for fragment in (b'-answer = 1\n', b'+answer = 2\r\n', b'old mode 100644\nnew mode 100755',
                         b'deleted file mode', b'new file mode', b'-old behavior', b'+old behavior'):
            self.assertIn(fragment, raw)
        self.assertNotIn(b'font.woff2', raw)
        source = windows.Source(folder, subject, record['subject_sha256'])
        hit = source.page(dict(action='read', side='candidate', path='dep.py', find='API'),
                          100, protocol=windows.CURRENT)
        self.assertIn('API = 3', hit['text'])
        self.assertEqual(source.page(dict(action='read', side='base', path='old'), 50)['text'], 'old behavior')
        candidate = gate.subject(self.repo, self.root, self.pid, 120, draft=True)
        delta.assert_matches(candidate, subject, record)
        # A Git-clean checkout with another newline policy can keep both tree
        # IDs while changing the bytes of an untouched dependency.
        with patch.object(gate, 'preview', return_value=candidate):
            drift = dict(subject['proposal'], inputs_sha256='0' * 64)
            self.assertFalse(delta.current(drift, self.root))
        for side, name in [('diff', 'changes.patch'), ('candidate', 'dep.py'), ('base', 'old')]:
            forged = deepcopy(subject)
            forged['manifests'][side][name]['sha256'] = '0' * 64
            with self.assertRaisesRegex(ValueError, 'mismatch'):
                delta.assert_matches(candidate, forged, record)
        (self.root / 'dep.py').write_bytes(b'new ABI')
        self.assertEqual(review.status(self.tid, record['id'])['current_eligibility'], 'stale')
        (folder / 'candidate/dep.py').write_bytes(b'changed frozen bytes')
        with self.assertRaisesRegex(ValueError, 'frozen review source changed'):
            review.status(self.tid, record['id'])

    def test_critic_reads_integration_optional_context_and_linked_receipt(self):
        (self.root / 'code.py').write_bytes(b'answer = API + 1\n')
        tip = self.track({'dep.py': b'API = 4\n', 'test_dep.py': b'from dep import API\n'})
        sdk = self.worker.sdk
        create = sdk.create

        def respond(**kwargs):
            response = create(**kwargs)
            message = response.choices[0].message
            if len(sdk.requests) == 1:
                for name, side, limit in [('dep.py', 'candidate', 5), ('code.py', 'base', 10),
                                          ('font.woff2', 'candidate', 20)]:
                    tool, args = read(name, side=side, limit=limit)
                    message.tool_calls.append(SimpleNamespace(id='read-' + name, type='function',
                        index=len(message.tool_calls), function=SimpleNamespace(name=tool, arguments=json.dumps(args))))
            if message.content:
                report = json.loads(message.content)
                report['coverage'] = ['diff/changes.patch']
                message.content = json.dumps(report)
            return response

        with patch.object(sdk, 'create', side_effect=respond):
            self.worker.start()
            state = self.worker.run_critic()
        rid = self.worker.rid
        folder, record = review._record(self.tid, rid)
        subject = review.validate_snapshot(folder, record['subject_sha256'])
        proposal = subject['proposal']
        self.assertEqual(proposal['target_old'], tip)
        self.assertNotEqual(proposal['proposal_tree_sha'], proposal['tree_sha'])
        self.assertEqual(proposal['changed_paths'], ['code.py'])
        self.assertIn('test_dep.py', subject['manifests']['candidate'])
        self.assertEqual((folder / 'candidate/dep.py').read_bytes(), b'API = 4\n')
        self.assertTrue((self.root / 'dep.py').read_bytes().endswith(b'API = 3\n'))
        book = state['review_book']
        self.assertEqual(book['progress'], dict(assessed=1, remaining=0, opaque=0))
        self.assertFalse(book['reads']['candidate/dep.py']['complete'])
        self.assertIn('candidate/font.woff2', book['opaque'])
        self.assertNotIn('coverage_gap', json.loads(sdk.requests[-1]['messages'][-1]['content']))
        status = review.status(self.tid, rid)
        self.assertEqual(status['verdict'], 'clear', status['critics'])
        self.assertEqual(status['expected_files'], 1)
        outcome = dict(review_id=rid, subject_sha256=record['subject_sha256'],
                       critics=status['critics'], verdict='clear')
        self.assertTrue(work_receipts.publishable_review(self.base, record, outcome))
        candidate = gate.subject(self.repo, self.root, self.pid, 120, draft=True)
        self.assertEqual(selfdev._critic(self.tid, rid, candidate, ['code.py'])['verdict'], 'clear')
        original = forge.get(self.tid)
        forge._save_task(dict(original, branch='other'))
        self.assertEqual(selfdev._critic(self.tid, rid, candidate, ['code.py'])['state'], 'stale')
        forge._save_task(original)
        self.track({'dep.py': b'API = 5\n'})
        status = review.status(self.tid, rid)
        self.assertEqual((status['verdict'], status['current_eligibility']), ('clear', 'stale'))
        (folder / 'base/code.py').write_bytes(b'not what the critic saw')
        self.assertFalse(work_receipts.publishable_review(self.base, record, outcome))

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
        self.assertIn(b'+visible = 2', (folder / 'diff/changes.patch').read_bytes())
        self.assertEqual(review.status(self.tid, rid)['verdict'], 'insufficient')

    def test_excluded_or_sensitive_inputs_never_reach_a_review(self):
        bad = self.root / 'credentials'
        bad.mkdir()
        (bad / 'item').write_bytes(b'private fixture')
        with self.assertRaisesRegex(review.PreflightRefusal, 'excluded'):
            review.prepare(self.tid)
        (bad / 'item').unlink()
        (self.root / 'code.py').write_bytes(b'sk-' + b'x' * 40)
        with self.assertRaisesRegex(review.PreflightRefusal, 'credentials'):
            review.prepare(self.tid)
        self.assertEqual(review.list_reviews(self.tid)['reviews'], [])
