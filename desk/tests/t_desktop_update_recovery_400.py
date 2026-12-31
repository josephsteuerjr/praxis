"""A 3.x attempt is evidence, not a perpetual lock on the 4.x Settings UI."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import t_desktop_prior_400 as prior
from localharness import desktop_update_request as jobs, first_start, program_state
from localharness import python_updates as updates, session_host
from localharness.package_notice import read, write
from localharness.python_controller import Controller


class Recovery(unittest.TestCase):
    def setUp(self):
        f = self.f = prior.OrdinaryDesktop('runTest')
        self.addCleanup(f.doCleanups)
        f.setUp()
        base = f.profile.parent
        places = first_start.Places(base, (), (), base/'Downloads')
        self.enterContext(patch.object(first_start.Places, 'current', return_value=places))
        self.enterContext(patch('localharness.owner_stop.stopped', return_value=False))
        self.job = {'format':'helene-desktop-update-request.v2', 'from_version':'3.9.0', 'id':'a'*32,
                    'program':str(f.old), 'tree':str(f.data), 'state':'attention', 'phase':'preparing',
                    'kind':'download', 'source_mode':'clean', 'confirmed_by':'window',
                    'admission':{'pid':111, 'birth':123, 'generation':'previous'},
                    'execution_owner':{'pid':111, 'birth':123}, 'error':'Updater refused admission'}

    def clean_stage(self):
        f = self.f
        stage = program_state._release_parent(f.old)/'Helene 4.0.0'
        new = stage/'Helene'
        write(new/'python-app.json', read(f.program/'python-app.json'))
        write(new/'.helene/portable-stage/binding.json', program_state._binding(f.old, stage, self.job['id']))
        self.job['staging'] = str(stage)
        jobs._save(f.data, self.job)
        return new

    def retry(self, expected):
        f = self.f
        owner = Controller(f.program, lambda *_:None, agent='main')
        owner.session_host = True
        write(session_host.control_path(f.program), {'pid':os.getpid(),'birth':1,'generation':'new'})
        f.owner.side_effect = lambda row:'alive' if row['pid']==os.getpid() else 'absent'
        progress = owner.invoke('update_progress', {})
        self.assertEqual((progress['stage'], progress['job_state']), (expected, expected))
        self.assertFalse(any(progress[k] for k in ('can_reset','can_cancel','can_resume')))
        feed = {'version':'4.0.1','url':'https://example.invalid/Helene-4.0.1.zip'}
        with patch.object(updates, 'request_json', return_value=feed):
            checked = owner.invoke('update_check', {'url':'https://example.invalid/latest'})
        self.assertTrue(checked['newer'])
        new = owner.invoke('update_start', {'url':checked['url'], 'sourceMode':'clean'})['job']
        self.assertNotEqual(new['id'], self.job['id'])
        self.assertEqual(owner.invoke('update_progress', {})['job_state'], 'confirmed')
        history = jobs.path(f.data).parent/'desktop-update-jobs'/(self.job['id']+'.json')
        self.assertEqual(read(history)['state'], expected)

    def test_retired_hidden_cancelled_phase_is_not_a_live_operation(self):
        f = self.f
        f.prepare()
        for phase in ('unpacking','preparing'):
            with self.subTest(phase=phase):
                jobs._save(f.data, dict(self.job, state='cancelled', phase=phase, cancel_requested=True,
                    from_version='3.10.0', program=str(f.profile.parent/'.praxis-desktop/slot/program')))
                self.retry('cancelled')

    def test_ordinary_39_refused_clean_handoff_unblocks_new_check_and_admission(self):
        new = self.clean_stage()
        self.f.prepare()
        self.assertTrue((new/'.helene/portable-stage/binding.json').exists())
        self.assertEqual(jobs.status(self.f.data)['superseded_phase'], 'preparing')
        self.retry('superseded')

    def test_discarded_sender_requires_dead_session_writer_and_exact_clean_binding(self):
        f = self.f
        new = self.clean_stage()
        f.old.rename(f.old.with_name('offline'))
        for pid in (111, read(f.session)['pid']):
            for observed in ('unknown','alive'):
                f.owner.side_effect = lambda row:observed if row['pid']==pid else 'absent'
                with self.subTest(pid=pid, observed=observed), self.assertRaises(ValueError):f.prepare()
                self.assertEqual(jobs.status(f.data), self.job)
                self.assertFalse(f.desktop.exists())
        f.owner.side_effect = None
        binding = new/'.helene/portable-stage/binding.json'
        proof = read(binding)
        write(binding, dict(proof, old=str(f.old.parent/'different')))
        with self.assertRaisesRegex(ValueError, 'previous updater'):f.prepare()
        write(binding, proof)
        jobs._save(f.data, dict(self.job,source_mode='preserve'))
        with self.assertRaisesRegex(ValueError, 'previous updater'):f.prepare()
        jobs._save(f.data, self.job)
        f.prepare()
        self.assertFalse(f.old.exists())
        self.assertFalse((f.desktop/'helene.json').exists())
        # Ordinary first start reconnects the canonical tree, not old settings.
        write(f.desktop/'helene.json', {'tree':str(f.data), 'setup_complete':True})
        f.prepare()
        self.retry('superseded')

    def test_discarded_refused_clean_stage(self):
        new = self.clean_stage()
        new.parent.rename(new.parent.with_name('offline-stage'))
        self.f.prepare()
        self.assertFalse(new.parent.exists())
        self.retry('superseded')

    def discarded_before_helper(self, phase):
        f = self.f
        f.old.parent.rename(f.old.parent.with_name('offline'))
        job = dict(self.job, phase=phase)
        if phase == 'requested':
            job.update(state='confirmed', confirmed_by='owner-words', version='latest')
            for key in ('admission','execution_owner','kind'):job.pop(key)
        elif phase == 'unpacking':job['staging'] = str(f.old/'.helene/updates/partial')
        jobs._save(f.data, job)
        f.prepare()
        self.assertEqual(jobs.status(f.data)['state'], 'superseded')
        self.assertFalse(f.old.parent.exists())

    def test_peer_request_before_first_tick_uses_primary_owner(self):
        f = self.f
        peer = f.peer/'data'
        f.peer_at(peer)
        job = dict(self.job, tree=str(peer), state='confirmed', phase='requested',
                   confirmed_by='owner-words', version='latest')
        for key in ('admission','execution_owner','kind'):job.pop(key)
        jobs._save(peer, job)
        f.owner.return_value = 'unknown'
        with self.assertRaises(ValueError):f.prepare()
        self.assertEqual(jobs.status(peer), job)
        f.owner.return_value = 'absent'
        f.prepare()
        self.assertEqual(jobs.status(peer)['state'], 'superseded')
        self.assertEqual(jobs.status(f.desktop/'imports/friend/data')['state'], 'superseded')

    def test_pending_agent_request(self):self.discarded_before_helper('requested')
    def test_download_failed(self):self.discarded_before_helper('downloaded')
    def test_unpack_interrupted(self):self.discarded_before_helper('unpacking')

    def test_import_never_releases_an_uncertain_writer_helper_or_stage(self):
        f = self.f
        new = self.clean_stage()
        for key in ('admission','execution_owner','helper'):
            for observed in ('alive','unknown'):
                value = dict(self.job, **{key:{'pid':222,'birth':321}})
                jobs._save(f.data, value)
                f.owner.side_effect = lambda row:observed if row['pid']==222 else 'absent'
                with self.subTest(key=key, observed=observed), self.assertRaisesRegex(ValueError,'previous updater'):
                    f.prepare()
                self.assertEqual(jobs.status(f.data), value)
                self.assertFalse(f.desktop.exists())
        jobs._save(f.data, self.job)
        binding = new/'.helene/portable-stage/binding.json'
        proof = read(binding)
        write(binding, dict(proof, operation='b'*32))
        with self.assertRaisesRegex(ValueError, 'previous updater'):f.prepare()
        self.assertEqual(jobs.status(f.data), self.job)
        write(binding, proof)
        f.prepare()
        self.retry('superseded')

    def test_ordinary_310_observes_preserve_workers_in_senders_actual_stage(self):
        f = self.f
        write(f.old/'python-app.json', dict(read(f.old/'python-app.json'), version='3.10.0'))
        stage = f.old/'.helene/updates'/('.helene-update-'+self.job['id'])
        new = stage/'Helene'
        write(new/'python-app.json', read(f.program/'python-app.json'))
        self.job.update(from_version='3.10.0', source_mode='preserve', staging=str(stage))
        jobs._save(f.data, self.job)
        write(new/'.helene/incoming-job.json', {'id':self.job['id'], 'program':str(f.old),
              'path':str(jobs.path(f.data)), 'incoming':str(new)})
        directory = f.data/'memory/.source-updates'/('c'*64)
        row = {'directory':str(directory), 'tree':str(f.data)}
        # A second core is an input to the leader, not a second pipeline.
        from localharness import direct_update
        peer = f.peer/'data'
        f.peer_at(peer)
        second = peer/'memory/.source-updates'/('d'*64)
        rows = [dict(row, source=str(f.old/'tree')),
                {'tree':str(peer),'directory':str(second),'source':str(f.old/'other')}]
        group = {'format':direct_update.FORMAT,'program':str(new),'leader':str(directory),'members':rows}
        for member in rows:
            write(Path(member['directory'])/'plan.json', {'local_path':member['source'],'direct_update':group})
        write(new/'code-transition-plan.json', {'format':'helene-code-plan.v1', 'old':str(f.old),
              'direct_update':direct_update.FORMAT,'plans':rows})
        write(directory/'coordinator-process.json', {'pid':333,'birth':456})
        for state in ('alive','unknown','absent'):
            f.owner.side_effect = lambda request:state if request['pid']==333 else 'absent'
            pipeline = dict(row, id=directory.name, program=str(f.old))
            if state=='absent':pipeline['task_id']='unsettled'
            write(directory/'pipeline.json', pipeline)
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, 'previous updater'):
                f.prepare()
            self.assertEqual(jobs.status(f.data), self.job)
            self.assertFalse(f.desktop.exists())
        write(directory/'pipeline.json', dict(pipeline, stop_confirmed=True))
        f.prepare()
        self.retry('superseded')


if __name__ == '__main__':unittest.main()
