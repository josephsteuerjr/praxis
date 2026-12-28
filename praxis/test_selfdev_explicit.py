"""The self-author starts one battery. Submission never starts a test process."""
import json
import shutil
import os
import unittest
from unittest import mock

import catalog_families
import selfdev
import test_selfdev as fixtures


class ExplicitTest(unittest.TestCase):
    def setUp(self):
        self.flow = fixtures.DurableVerificationGate()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.addCleanup(self.flow.tearDown)
        self.pid = self.flow._begin_and_edit('core.py', 'VALUE = 2\n')

    def test_no_choice_does_not_run_or_integrate(self):
        with mock.patch.object(selfdev, '_start_test_verification') as start, mock.patch.object(selfdev, 'apply') as apply:
            reply = catalog_families.proposal('submit', id=self.pid, title='change',
                                              review=fixtures.RV, reviewer=fixtures.GN)
            self.assertIn('skip_tests', reply)
            self.assertIn('action="test"', reply)
            start.assert_not_called()
            apply.assert_not_called()
            self.assertEqual((self.flow.repo / 'core.py').read_text(), 'VALUE = 1\n')

    def test_intermediate_blocked_edit_does_not_lose_the_running_identity(self):
        wt = selfdev.worktree_path(self.pid)
        with fixtures._mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            first = selfdev.run_tests(self.pid)
            self.assertEqual(first['status'], 'running', first)
            (wt / 'core.py').write_text('VALUE = 3\n')
            second = selfdev.run_tests(self.pid)
            self.assertEqual(second['blocked_by_verification_id'], first['verification_id'])
            (wt / 'core.py').write_text('VALUE = 2\n')
            again = selfdev.run_tests(self.pid)
            self.assertEqual(again['verification_id'], first['verification_id'])
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(len(selfdev.get(self.pid)['test_pins']), 2)
            self.addCleanup(shutil.rmtree, selfdev._read_receipt(
                self.flow._directory(first) / 'request.json')['runtime'], True)

    def test_catalog_distinguishes_blocker_from_unstarted_build(self):
        with fixtures._mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            first = json.loads(catalog_families.proposal('test', id=self.pid))
            prior = self.flow._directory(first)
            self.addCleanup(shutil.rmtree, selfdev._read_receipt(prior / 'request.json')['runtime'], True)
            other = self.flow._begin_and_edit('core.py', 'VALUE = 3\n')
            for status in ('running', 'unknown'):
                if status == 'unknown':
                    (prior / 'launch.json').unlink()
                reply = json.loads(catalog_families.proposal('test', id=other))
                raw = selfdev.get(other)
                self.assertEqual(raw['tests']['status'], status)
                for tests in (reply, selfdev.current_item(raw)['tests']):
                    self.assertEqual(tests['status'], 'not_started')
                    self.assertEqual(tests['launch_status'], 'not_started')
                    self.assertEqual(tests['blocked_by_verification_id'], first['verification_id'])
                    self.assertEqual(tests['blocked_by_status'], status)
                    self.assertIn('UID', tests['summary'])
                    self.assertIn('повтори', tests['summary'])
                    self.assertFalse((self.flow._directory(tests) / 'request.json').exists())
                self.assertIn('не запущен', catalog_families.proposal('list'))
                self.assertEqual(launch.call_count, 1)

    def test_busy_admission_lock_is_not_a_background_run(self):
        with fixtures._mock_supervisor() as launch, selfdev._file_lock(selfdev.VERIFICATION_DIR / 'shared-uid-admission.lock'):
            reply = json.loads(catalog_families.proposal('test', id=self.pid))
            self.assertEqual(reply['status'], 'not_started', reply)
            self.assertIn('допуск', reply['summary'])
            self.assertFalse((self.flow._directory(reply) / 'request.json').exists())
            launch.assert_not_called()

    def test_environment_changes_verification_identity(self):
        obs = selfdev._test_tree(self.pid)
        key = selfdev._verification_id(self.pid, obs)
        with mock.patch.object(selfdev, '_test_versions', return_value={'python':'other', 'pytest':'other'}):
            self.assertNotEqual(key, selfdev._verification_id(self.pid, obs))
