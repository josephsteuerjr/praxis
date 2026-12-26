"""Offline session controls over an actual durable update request."""
from contextlib import nullcontext
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from localharness import agents, desktop_update_request as jobs, owner_stop
from localharness import python_updates as updates, session_host
from localharness.package_notice import write


class UpdatePause(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'Helene'
        self.tree = self.root.parent / 'profile'
        self.tree.mkdir()
        write(self.root / 'python-app.json', {'version': '3.7.0'})
        self.agent = SimpleNamespace(id='main', tree=self.tree, enabled=True, conflict=None)
        self.enterContext(patch.object(agents, 'roster', return_value=[self.agent]))
        self.enterContext(patch.object(owner_stop, 'stopped', return_value=False))
        self.check = self.enterContext(patch.object(updates, 'update_check', return_value={
            'newer': True, 'url': 'https://example.invalid/Helene.zip', 'sha256': 'a'*64}))
        self.enterContext(patch.object(updates, 'release_endpoint', return_value='fixture'))
        self.download = self.enterContext(patch.object(updates, 'update_download'))
        self.install = self.enterContext(patch.object(updates, 'update_install', return_value={'stub': True}))
        self.owner = SimpleNamespace(root=self.root, stop=threading.Event(), event=lambda *a: None,
                                     current=lambda: self.agent, selection=lambda _id: nullcontext())
        self.host = object.__new__(session_host.Host)
        self.host.root, self.host.control_tree = self.root, self.tree
        self.host.owner, self.host.stop, self.host.migration_request = self.owner, self.owner.stop, None

    def plan(self, consent=True):
        return jobs.request(self.tree, 'plan', root=self.root, source_mode='clean',
                            owner_spoke=consent, owner_words='Update' if consent else '')

    def control(self, action):
        return self.host.dispatch(action + '_job', {})

    def test_pause_is_not_consent_even_after_a_recorded_decline(self):
        job = self.plan(False)
        write(self.tree/'memory/.control/desktop-session.json', {'program': str(self.root), 'tree': str(self.tree)})
        for state in ('awaiting', 'declined'):
            if state == 'declined':
                job = jobs.request(self.tree, 'decline', root=self.root, identity=job['id'], by='window')
            for action in ('pause', 'resume'):
                with self.subTest(state=state, action=action), self.assertRaises(ValueError):
                    self.control(action)
                with patch.dict(os.environ), patch.object(session_host, 'process_state', return_value='absent'), \
                     self.assertRaises(ValueError):
                    session_host.main(['--root', str(self.root), '--control-tree', str(self.tree), '--control', action])
            self.assertEqual(jobs.status(self.tree), job)
            self.assertIsNone(owner_stop.pause_generation(self.tree))
            jobs.consume(self.owner)
        # The pre-fix paused shape could have been either proposal. A decline
        # also had confirmed_by='window', so this field alone is insufficient.
        jobs._save(self.tree, {**job, 'state': 'paused'})
        with self.assertRaises(ValueError):
            self.control('resume')
        with self.assertRaises(ValueError):
            jobs.request(self.tree, 'resume', root=self.root, identity=job['id'])
        jobs.consume(self.owner)
        self.check.assert_not_called()
        self.install.assert_not_called()

    def test_paused_before_start_ignores_stale_claim_and_can_cancel_reset_retry(self):
        job = self.plan()
        self.assertEqual(self.control('pause')['paused_from'], 'confirmed')
        jobs._run(self.owner, job)  # watcher selected the request before the RPC
        self.assertEqual(jobs.status(self.tree)['state'], 'paused')
        self.assertTrue(updates.update_progress(self.owner)['can_cancel'])
        updates.update_cancel(self.owner, job['id'])
        jobs.consume(self.owner)
        row = updates.update_progress(self.owner)
        self.assertEqual(row['job_state'], 'cancelled')
        self.assertTrue(row['can_reset'])
        with self.assertRaises(ValueError):
            self.control('resume')
        self.assertTrue(owner_stop.pause_generation(self.tree)['paused'])
        updates.update_reset(self.owner, job['id'])
        self.assertIsNone(updates.update_progress(self.owner))
        self.assertNotEqual(self.plan()['id'], job['id'])
        self.check.assert_not_called()
        self.install.assert_not_called()

    def test_host_releases_only_the_recorded_state_not_another_attempt(self):
        job = self.plan(False)
        updates.update_agent_confirm(self.owner, job['id'])
        self.control('pause')
        with self.assertRaises(ValueError):
            jobs.request(self.tree, 'resume', root=self.root, identity=job['id'])
        self.assertTrue(owner_stop.pause_generation(self.tree)['paused'])
        resumed = self.control('resume')
        self.assertEqual((resumed['state'], resumed['confirmed_by']), ('confirmed', 'window'))
        self.assertFalse(owner_stop.pause_generation(self.tree)['paused'])
        self.download.side_effect = OSError('offline')
        jobs.consume(self.owner)
        self.assertEqual(self.control('pause')['paused_from'], 'attention')
        self.assertEqual(self.control('resume')['state'], 'attention')
        jobs.consume(self.owner)
        self.download.assert_called_once()
        self.install.assert_not_called()

    def test_paused_local_writer_owns_its_cancellation_until_return(self):
        job = self.plan()
        observed = []
        def transfer(owner, url, sha):
            self.control('pause')
            jobs.checkpoint(owner, owner.update_job, resolved_download_sha256=sha)
            updates.update_cancel(owner, job['id'])
            observed.append(jobs.status(self.tree))
            raise InterruptedError('writer returned')
        self.download.side_effect = transfer
        jobs.consume(self.owner)
        self.assertEqual(observed[0]['state'], 'paused')
        self.assertEqual(observed[0]['cancel_observation']['downloader'], 'alive')
        self.assertEqual(jobs.status(self.tree)['state'], 'cancelled')
        self.install.assert_not_called()

    def test_watcher_settles_paused_cancel_only_after_foreign_writer_exit(self):
        job = self.plan()
        jobs._save(self.tree, {**job, 'state': 'running', 'phase': 'downloading',
                               'execution_owner': {'pid': 123, 'birth': 123}})
        self.control('pause')
        for observation in ('alive', 'unknown'):
            with patch.object(session_host, 'process_state', return_value=observation):
                updates.update_cancel(self.owner, job['id'])
                jobs.consume(self.owner)
                self.assertEqual(jobs.status(self.tree)['state'], 'paused')
                with self.assertRaises(ValueError):
                    updates.update_reset(self.owner, job['id'])
        with patch.object(session_host, 'process_state', return_value='changed'):
            jobs.consume(self.owner)
            self.assertEqual(jobs.status(self.tree)['state'], 'cancelled')
            self.assertTrue(updates.update_progress(self.owner)['can_reset'])
        self.check.assert_not_called()
        self.install.assert_not_called()
