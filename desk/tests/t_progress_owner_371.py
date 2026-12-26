"""Only the selected profile's admitted job can own a download in Settings."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from localharness import agents, desktop_update_request as jobs, update_progress
from localharness.package_notice import write
import t_download_recovery_371 as fixture


class ProgressOwner(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.DownloadRecovery('runTest')
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()

    def test_other_profile_never_inherits_download_before_or_after_reset(self):
        f = self.fx
        job = f.interrupted()
        other = SimpleNamespace(id='other', tree=f.tree.parent/'other', config=f.root/'agents/other/helene.json')
        other.tree.mkdir()
        write(other.config, {'tree': str(other.tree), 'mode': 'local'})
        with patch.object(agents, 'find', side_effect=lambda _, identity: {other.id: other, f.agent.id: f.agent}[identity]):
            self.assertEqual(f.progress()['id'], job['id'])
            with f.owner.selection(other.id):
                self.assertIsNone(f.progress())
            f.command('cancel', job)
            jobs.consume(f.owner)
            self.assertEqual(f.progress()['stage'], 'cancelled')
            f.command('reset', job)
            with f.owner.selection(other.id):
                self.assertIsNone(f.progress())
                self.assertEqual(update_progress.status(f.root)['id'], job['id'])
                self.assertEqual(update_progress.status(f.root)['stage'], 'downloading')
                new = f.start()
                self.assertEqual(f.progress()['id'], new['id'])
            self.assertIsNone(f.progress())
        f.install.assert_not_called()

    def test_legacy_download_without_install_is_not_admitted_work(self):
        f = self.fx
        args = {'url': fixture.URL, 'sha256': fixture.SHA}
        f.responses.append(HTTPError(fixture.URL, 403, 'Forbidden', {}, None))
        with self.assertRaises(HTTPError):
            f.owner.invoke('update_download', args)
        self.assertEqual(update_progress.status(f.root)['stage'], 'downloading')
        self.assertIsNone(f.progress())
        f.responses.append(fixture.Response(fixture.BODY))
        f.owner.invoke('update_download', args)
        self.assertIsNone(f.progress())
        self.assertEqual(jobs.status(f.tree), {'state': 'none'})
        self.assertEqual(f.target.read_bytes(), fixture.BODY)
        f.install.assert_not_called()

    def test_proposal_with_requested_phase_is_not_running(self):
        f = self.fx
        proposal = jobs.request(f.tree, 'plan', root=f.root, source_mode='clean')
        self.assertEqual(f.progress()['stage'], 'awaiting')
        declined = jobs.request(f.tree, 'decline', root=f.root, by='window', identity=proposal['id'])
        self.assertEqual(declined['phase'], 'requested')
        row = f.progress()
        self.assertEqual((row['id'], row['stage'], row['job_state']), (proposal['id'], 'declined', 'declined'))
        self.assertFalse(row['can_cancel'] or row['can_resume'] or row['can_reset'])
        admitted = f.start()
        self.assertNotEqual(admitted['id'], proposal['id'])
        self.assertEqual(f.progress()['job_state'], 'confirmed')
        f.install.assert_not_called()
