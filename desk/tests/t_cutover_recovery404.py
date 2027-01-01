"""A power loss during Windows retirement cannot hold future updates hostage."""
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import t_desktop_update400 as donor
from localharness import cleanup_notice, desktop_retirement, desktop_update_request as jobs
from localharness import portable_update, program_state, session_host, windows_shortcuts
from localharness.package_notice import read, write


@unittest.skipUnless(os.name == 'nt', 'Windows desktop handoff')
class Recovery(unittest.TestCase):
    def setUp(self):
        import psutil
        f = self.f = donor.DesktopUpdates('runTest')
        self.addCleanup(f.doCleanups)
        f.setUp()
        args = f.prepare(f.fixture('clean'), 'clean')
        self.new = args.new
        self.job = args.job
        self.helper = dict(pid=os.getpid(), birth=psutil.Process().create_time(),
                           job_id=args.job_id, target=str(f.old))
        write(args.job, dict(read(args.job), helper=self.helper, confirmed_by='window'))
        self.links = self.enterContext(patch.object(windows_shortcuts, 'after_update'))
        self.retire = self.enterContext(patch.object(desktop_retirement, 'retire', side_effect=SystemExit))
        with patch.object(portable_update.subprocess, 'Popen', side_effect=f.launched), self.assertRaises(SystemExit):
            donor.helper.perform(args)
        self.before = read(self.job)
        self.assertEqual(self.before['state'], 'handed_off')
        self.assertEqual(read(self.before['progress'])['stage'], 'removing_old')
        self.receipt = program_state.operation_root(self.new)/'python-migration.json'
        self.owner = SimpleNamespace(root=self.new, stop=threading.Event(), session_host=True,
                                     current=lambda: SimpleNamespace(tree=f.data, id='main'))

    def consume(self, observed='absent'):
        with patch.object(session_host, 'process_state', return_value=observed):
            jobs.consume(self.owner)
        self.retire.assert_called_once()
        self.links.assert_called_once()
        return jobs.status(self.f.data)

    def test_dead_helper_settles_without_cleanup_and_admits_next_update(self):
        peer = SimpleNamespace(root=self.new, current=lambda: SimpleNamespace(tree=self.f.peer))
        self.assertEqual(donor.updates.update_progress(peer)['stage'], 'removing_old')
        job = self.consume()
        self.assertEqual(job['state'], 'completed')
        self.assertEqual(job['result']['effect'], 'committed')
        self.assertTrue(job['result']['cleanup_unconfirmed'])
        for owner in (self.owner, peer):
            self.assertEqual(donor.updates.update_progress(owner)['stage'], 'completed')
        notice = cleanup_notice.status(self.new)
        self.assertTrue(notice['messages'])
        self.assertIsNone(notice['old_folder_removed'])
        self.assertEqual((self.f.old/'tree/author.py').read_bytes(), b'# authored\n')
        self.assertEqual(job, self.consume())
        write(session_host.control_path(self.new), dict(self.helper, generation='next'))
        admitted = jobs.admit_download(self.owner, 'https://example.org/new.zip', sourceMode='clean')
        self.assertEqual(admitted['job']['state'], 'confirmed')
        self.assertNotEqual(job['id'], admitted['job']['id'])
        self.assertEqual(read(self.job.parent/'desktop-update-jobs'/(job['id']+'.json')), job)

    def test_missing_old_folder_and_recorded_retirement(self):
        from localharness import update_progress
        newer = update_progress.Progress(program_state.progress(self.new, 'newer'), 'newer', self.new)
        newer.phase('preparing')
        self.f.old.parent.rename(self.f.downloads/'aside')
        note = dict(read(self.receipt), retirement={'old_folder_removed':True, 'reason':''})
        write(self.receipt, note)
        result = self.consume('changed')['result']
        self.assertTrue(result['old_folder_removed'])
        self.assertEqual(note, read(self.receipt))
        self.assertEqual(newer.value, update_progress.status(self.new))

    def test_late_cancel_preserves_both_owner_intent_and_commit(self):
        jobs.request(self.f.data, 'cancel', identity=self.before['id'], root=self.new, by='window')
        job = self.consume()
        self.assertEqual(job['state'], 'cancelled')
        self.assertTrue(job['cancel_requested'])
        self.assertEqual(job['result']['effect'], 'committed')

    def test_live_or_unknown_helper_keeps_custody(self):
        jobs.consume(self.owner)  # real live PID and birth
        self.assertEqual(self.before, read(self.job))
        self.assertEqual(self.before, self.consume('unknown'))
        with self.assertRaisesRegex(ValueError, 'already admitted'):
            jobs.request(self.f.data, 'plan', root=self.new)
        # A later normal helper report wins, even after the helper exits.
        args = SimpleNamespace(job=self.job, job_id=self.before['id'])
        donor.helper._job_report(args, 'completed', result={'effect':'committed', 'old_folder_removed':False})
        self.assertEqual(read(self.job), self.consume())
        self.assertFalse(cleanup_notice.status(self.new)['messages'])

    def test_stopped_startup_does_not_revive_work(self):
        write(self.receipt, dict(read(self.receipt), startup_proof={'stopped':True, 'root':str(self.new)}))
        job = self.consume()
        self.assertEqual(job['state'], 'cancelled')
        self.assertTrue(job['cancel_requested'])
        self.assertTrue(job['result']['cleanup_unconfirmed'])

    def test_job_changed_during_process_observation(self):
        other = dict(self.before, id='d'*32)
        def replaced(helper):
            write(self.job, other)
            return 'absent'
        with patch.object(session_host, 'process_state', side_effect=replaced):
            jobs.consume(self.owner)
        self.assertEqual(other, read(self.job))
        self.assertEqual(read(self.before['progress'])['stage'], 'removing_old')

    def test_unrelated_or_incomplete_evidence_never_settles(self):
        for path, changes in (
            (self.receipt, [{'id':'other'}, {'state':'prepared'}, {'windows_update_job':'other'},
                            {'startup_proof':{}}, {'startup_proof':{'tree':'wrong', 'channel_pid':22}},
                            {'data_paths':[]}, {'new_root':str(self.f.old)}, {'source_policy':'preserve'}]),
            (jobs.incoming_reference(self.new), [{'id':'other'}, {'path':'wrong'}, {'program':'other'}]),
            (program_state.helper_directory(self.new)/'binding.json', [{'operation':'other'}]),
            (self.job, [{'operation':'restore_upstream'}, {'kind':'migration'}, {'from_version':'3.8.0'},
                        {'helper':dict(self.helper, birth=None)}, {'helper':dict(self.helper, job_id='other')}]),
        ):
            original = read(path)
            for change in changes:
                with self.subTest(path=path.name, change=change):
                    write(path, dict(original, **change))
                    self.assertEqual(self.consume()['state'], 'handed_off')
            write(path, original)


if __name__ == '__main__':unittest.main()
