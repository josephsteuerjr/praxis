"""Offline clean switch: real ZIP, durable job, staging, helper and retirement bindings."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import clean_update, desktop_update_request as jobs, migration_lifecycle
from localharness import program_state as state, python_platform, python_source_updater as helper
from localharness import python_updates as updates, upstream_recovery, session_host
from localharness.package_notice import read, write


class PortableFolders(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve() / 'Portable apps'
        self.old = self.base / 'Helene-update-previous' / 'Helene'
        self.old.mkdir(parents=True)
        self.data = self.base / 'profile'
        self.data.mkdir()
        (self.data / 'private').write_bytes(b'owner data')
        self.version(self.old, '3.7.1')
        write(self.old / 'helene.json', {'mode':'local', 'tree':str(self.data), 'code':'tree'})
        (self.old / 'app').mkdir()
        (self.old / 'app/python_app.py').write_bytes(b'# owner edit')
        (self.old / 'tree').mkdir()
        (self.old / 'tree/code.py').write_bytes(b'# owner edit')
        self.owner = SimpleNamespace(root=self.old, event=Mock(), update_job=None)
        self.enterContext(patch('localharness.owner_stop.stopped', return_value=False))
        self.enterContext(patch('localharness.session_exit.requested', return_value=False))
        self.enterContext(patch('localharness.portable_profile.default_data', return_value=self.base/'default/data'))
        for name in ('stop', 'quiescent', 'cleanup_installation', 'install_shortcuts'):
            self.enterContext(patch.object(migration_lifecycle, name, return_value={}))
        self.enterContext(patch.object(migration_lifecycle, 'owner_lease_available', return_value=True))
        self.enterContext(patch('localharness.login_migration.commit', return_value={}))

    def version(self, program, version):
        write(program/'python-app.json', {'version':version,'target':python_platform.runtime_target()})

    def package(self, version='3.7.2', operation='a'*32):
        archive = self.base / 'other name.zip'
        with zipfile.ZipFile(archive,'w') as z:
            z.writestr('Helene/python-app.json',json.dumps({'version':version, 'target':python_platform.runtime_target()}))
            z.writestr('Helene/app/python_app.py',b'# incoming')
            z.writestr('Helene/app/localharness/python_source_updater.py',b'# never execute synthetic helper')
            z.writestr('Helene/tree/code.py',b'# clean code')
        job={'id':operation,'tree':str(self.data),'program':str(self.owner.root), 'kind':'install',
             'source_mode':'clean','state':'running','archive_sha256':hashlib.sha256(archive.read_bytes()).hexdigest()}
        self.owner.update_job=job
        write(jobs.path(self.data),job)
        return archive

    def prepare(self, archive):
        with patch.object(updates,'_launch_handoff',side_effect=lambda *a:a):
            owner,stage,new,interpreter,progress=updates._update_install(self.owner, archive, sourceMode='clean')
        job=owner.update_job
        self.assertEqual(progress.value['id'],job['id'])
        self.assertEqual(read(jobs.path(self.data))['staging'],str(stage))
        self.assertTrue(state.staging_belongs(owner.root,stage,operation=job['id']))
        self.assertEqual(read(helper.prepared_install_path(new))['new'],str(new))
        self.assertEqual(read(new/'helene.json')['code'],str(new/'tree'))
        args=SimpleNamespace(old=owner.root,new=new,staging=stage,archive=[],job=jobs.path(self.data),
                             job_id=job['id'],cleanup=False,browser=False,pid=0,admission_name='updater-admitted.json')
        helper.validate_staging(args)
        return args

    def complete(self,args):
        prepared=helper.validate_prepared(args.old,args.new)
        clean_update.relocate(args.old,args.new,prepared)
        note=dict(prepared['note'],state='new_app_started',startup_proof={'tree':str(self.data)})
        write(args.new/'python-migration.json',note)
        clean_update.finish(args.old,args.new,note)
        self.assertFalse(args.old.exists())
        self.assertEqual((self.data/'private').read_bytes(),b'owner data')
        self.owner.root=args.new

    def test_two_updates_retire_only_our_empty_wrappers(self):
        private=self.old.parent/'not programme.txt';private.write_bytes(b'keep')
        a=self.prepare(self.package())
        self.assertEqual(a.staging,self.base/'Helene 3.7.2')
        self.assertEqual(list(a.staging.iterdir()),[a.new])
        self.complete(a)
        self.assertEqual(private.read_bytes(),b'keep')
        b=self.prepare(self.package('3.7.3-rc.1','b'*32))
        self.assertEqual(b.staging,self.base/'Helene 3.7.3-rc.1')
        self.complete(b)
        self.assertFalse(a.staging.exists())
        other=b.staging/'extra.txt';other.write_text('keep')
        c=self.prepare(self.package('3.7.4','c'*32))
        self.complete(c)
        self.assertEqual(other.read_text(),'keep')
        self.assertEqual(c.staging,self.base/'Helene 3.7.4')

    def test_collision_and_resume_use_exact_same_physical_folder(self):
        occupied=self.base/'Helene 3.7.2';occupied.mkdir()
        (occupied/'foreign').write_text('unrelated')
        (self.base/'Helene 3.7.2 (2)').write_text('also unrelated')
        archive=self.package();args=self.prepare(archive)
        self.assertEqual(args.staging,self.base/'Helene 3.7.2 (3)')
        with patch.object(updates,'_extract',side_effect=AssertionError('re-extracted on resume')):
            resumed=self.prepare(archive)
        self.assertEqual(args.staging,resumed.staging)
        self.assertFalse(state.staging_belongs(self.old,occupied))
        self.assertEqual((occupied/'foreign').read_text(),'unrelated')
        self.assertEqual((self.base/'Helene 3.7.2 (2)').read_text(),'also unrelated')
        self.assertFalse(state.staging_belongs(self.old,args.staging,operation='b'*32))
        self.owner.update_job['id']='b'*32
        with self.assertRaises(ValueError):updates._update_install(self.owner,archive,sourceMode='clean')
        with self.assertRaises(ValueError):updates._discard_extraction(self.owner,args.staging)
        args.cleanup=True
        with self.assertRaises(ValueError):helper.validate_staging(args)
        args.cleanup=False
        previous=self.base/'retained';args.staging.rename(previous)
        shutil.copytree(previous,args.staging)
        self.assertFalse(state.staging_belongs(self.old,args.staging))
        with self.assertRaises(ValueError):helper.validate_staging(args)
        disguised=state.staging(self.old,'b'*32,folder_switch=True)
        args.staging.rename(disguised)
        with self.assertRaises(ValueError):updates._discard_extraction(self.owner,disguised)
        self.assertTrue((disguised/'Helene/tree/code.py').is_file())
        self.assertEqual((self.old/'tree/code.py').read_bytes(),b'# owner edit')

    def test_clean_helper_admission_matches_the_private_sidecar(self):
        archive=self.package();seen=[]
        def spawn(argv,**kwargs):
            stage=Path(argv[argv.index('--staging')+1]);new=stage/'Helene'
            self.assertEqual(Path(argv[1]).parent,new/'.helene/portable-stage')
            marker=argv[argv.index('--admission-name')+1]
            args=SimpleNamespace(old=self.old,new=new,staging=stage,job=jobs.path(self.data),job_id='a'*32,
                                 cleanup=False,pid=0,browser=False,admission_name=marker,archive=[])
            # Stop at admission: no real switch, process, owner exit, or startup.
            with patch.object(helper,'wait_owner',side_effect=InterruptedError('boundary')):
                with self.assertRaisesRegex(InterruptedError,'boundary'):helper._perform(args)
            seen.append(stage)
            return SimpleNamespace(pid=os.getpid(),poll=lambda:None)
        with patch.object(updates.subprocess,'Popen',side_effect=spawn),patch.object(updates.threading,'Timer'),\
             patch.object(session_host,'process_state',return_value='alive'):
            result=updates._update_install(self.owner,archive,sourceMode='clean')
        self.assertEqual(seen,[self.base/'Helene 3.7.2'])
        self.assertEqual(result['staging'],str(seen[0]))
        self.assertEqual(list(seen[0].iterdir()),[seen[0]/'Helene'])
        self.assertEqual(read(jobs.path(self.data))['helper']['pid'],os.getpid())

    def test_incoming_cancel_and_rollback_keep_old_bytes(self):
        args=self.prepare(self.package());job=self.owner.update_job
        write(self.data/'memory/.control/desktop-session.json',{'format':session_host.FORMAT,'state':'running',
            'generation':'fixture','program':str(args.new),'tree':str(self.data)})
        with patch.object(session_host,'process_state',return_value='alive'):
            self.assertTrue(jobs._incoming_stage_owned(job,args.staging))
            self.assertFalse(jobs._incoming_stage_owned(dict(job,id='b'*32),args.staging))
        value=helper.validate_prepared(self.old,args.new)
        with patch.object(clean_update.subprocess,'Popen',return_value=SimpleNamespace(poll=lambda:1)):
            with self.assertRaisesRegex(RuntimeError,'failed'):clean_update.run(args,value,None,lambda:False)
        self.assertEqual(read(args.new/'python-migration.json')['state'],'failed_before_retirement')
        self.assertEqual((self.old/'tree/code.py').read_bytes(),b'# owner edit')
        self.assertEqual((self.data/'private').read_bytes(),b'owner data')

    def test_restore_of_same_version_reserves_a_different_wrapper(self):
        a=self.prepare(self.package());self.complete(a)
        stage=state.staging(a.new,'recovery-'+'c'*32,folder_switch=True)
        new=stage/'Helene';new.mkdir(parents=True);self.version(new,'3.7.2')
        self.owner.update_job={'id':'c'*32,'tree':str(self.data),'program':str(a.new),'kind':'install',
                               'source_mode':'clean','operation':'restore_upstream','state':'running'}
        write(jobs.path(self.data),self.owner.update_job)
        self.addCleanup(updates._update_targets.discard,os.path.normcase(str(a.new)))
        with patch.object(upstream_recovery,'modern',return_value=True),patch.object(upstream_recovery,'stage',return_value=new),\
             patch.object(updates,'_prepare_handoff',side_effect=lambda owner,folder,*a,**k:folder):
            target=upstream_recovery.restore_owned(self.owner,operation='c'*32)
        self.assertEqual(target,self.base/'Helene 3.7.2 (2)')
        self.assertEqual(state.release_operation(a.new,target),'recovery-'+'c'*32)
        self.assertEqual(read(jobs.path(self.data))['staging'],str(target))
        updates._update_targets.discard(os.path.normcase(str(a.new)))
        with patch.object(upstream_recovery,'modern',return_value=True),patch.object(upstream_recovery,'stage') as stage_fn:
            with self.assertRaises(ValueError):upstream_recovery.restore_owned(self.owner,operation='c'*32)
            stage_fn.assert_not_called()
        self.assertEqual((a.new/'tree/code.py').read_bytes(),b'# clean code')

    def test_watcher_rejoins_exact_release_after_move_before_staged_checkpoint(self):
        import threading
        archive=self.package();job=self.owner.update_job
        job.update(state='confirmed',archive=str(archive),phase='downloaded')
        write(jobs.path(self.data),job)
        self.owner.stop=threading.Event()
        self.addCleanup(updates._update_targets.discard,os.path.normcase(str(self.old)))
        checkpoint=jobs.checkpoint
        def interrupt(owner,value,**changes):
            if changes.get('phase')=='staged':raise InterruptedError('before staged')
            return checkpoint(owner,value,**changes)
        with patch.object(jobs,'checkpoint',side_effect=interrupt),patch.object(updates,'_launch_handoff') as launch:
            with self.assertRaisesRegex(InterruptedError,'before staged'):jobs._run(self.owner,job)
            launch.assert_not_called()
        retained=jobs.status(self.data);expected=self.base/'Helene 3.7.2'
        self.assertEqual(retained['release_move']['binding']['stage'],str(expected))
        original=(expected/'Helene').stat().st_ino
        foreign=Path(retained['staging']);foreign.mkdir();(foreign/'mine').write_bytes(b'keep')
        retained['execution_owner']={'pid':123,'birth':1}
        write(jobs.path(self.data),retained)
        with patch.object(session_host,'process_state',return_value='absent') as observed,\
             patch.object(updates,'_extract',side_effect=AssertionError('duplicate extraction')),\
             patch.object(updates,'_launch_handoff',return_value={'fixture':True}) as launch:
            jobs._run(self.owner,retained)
            observed.assert_any_call({'pid':123,'birth':1})
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[1],expected)
        self.assertEqual((foreign/'mine').read_bytes(),b'keep')
        self.assertEqual((expected/'Helene').stat().st_ino,original)
        self.assertEqual(jobs.status(self.data)['staging'],str(expected))
        self.assertIsNone(jobs.status(self.data).get('release_move'))
        self.assertFalse((self.base/'Helene 3.7.2 (2)').exists())

    def test_resume_before_rename_refuses_a_replaced_reservation(self):
        archive=self.package()
        with patch.object(state,'resume_release',side_effect=InterruptedError('before rename')):
            with self.assertRaisesRegex(InterruptedError,'before rename'):
                updates._update_install(self.owner,archive,sourceMode='clean')
        self.owner.update_job=jobs.status(self.data)
        reserved=self.base/'Helene 3.7.2';other=self.base/'kept reservation'
        reserved.rename(other);reserved.mkdir()
        with self.assertRaises(ValueError):updates._update_install(self.owner,archive,sourceMode='clean')
        self.assertEqual(list(reserved.iterdir()),[])
        reserved.rmdir();other.rename(reserved)
        with patch.object(updates,'_extract',side_effect=AssertionError('duplicate extraction')):
            self.assertEqual(self.prepare(archive).staging,reserved)

    def test_resume_before_binding_rejects_copy_then_accepts_original(self):
        archive=self.package()
        def interrupt(path,value):
            if path.name=='binding.json':raise InterruptedError('after rename')
            write(path,value)
        with patch('localharness.package_notice.write',side_effect=interrupt):
            with self.assertRaisesRegex(InterruptedError,'after rename'):
                updates._update_install(self.owner,archive,sourceMode='clean')
        self.owner.update_job=jobs.status(self.data)
        target=self.base/'Helene 3.7.2/Helene';kept=self.base/'kept programme'
        target.rename(kept);shutil.copytree(kept,target)
        with self.assertRaises(ValueError):updates._update_install(self.owner,archive,sourceMode='clean')
        self.assertFalse((target/'.helene/portable-stage/binding.json').exists())
        target.rename(self.base/'unrelated copy');kept.rename(target)
        self.assertEqual(self.prepare(archive).new,target)

    def test_restore_rejoins_after_move_without_rebuilding_or_removing_foreign_scratch(self):
        identity='b'*32;temporary=state.staging(self.old,'recovery-'+identity,folder_switch=True)
        new=temporary/'Helene';new.mkdir(parents=True);self.version(new,'3.7.1')
        job={'id':identity,'tree':str(self.data),'program':str(self.old),'kind':'install',
             'source_mode':'clean','operation':'restore_upstream','state':'running'}
        self.owner.update_job=job;write(jobs.path(self.data),job)
        self.addCleanup(updates._update_targets.discard,os.path.normcase(str(self.old)))
        expected=self.base/'Helene 3.7.1';checkpoint=jobs.checkpoint
        def interrupt(owner,value,**changes):
            if changes.get('staging')==str(expected):
                temporary.mkdir();(temporary/'mine').write_bytes(b'keep')
                raise InterruptedError('before restore checkpoint')
            return checkpoint(owner,value,**changes)
        with patch.object(upstream_recovery,'modern',return_value=True),\
             patch.object(upstream_recovery,'stage',return_value=new) as build,\
             patch.object(updates,'_prepare_handoff',side_effect=lambda owner,folder,*a,**kw:folder) as launch:
            with patch.object(jobs,'checkpoint',side_effect=interrupt):
                with self.assertRaisesRegex(InterruptedError,'before restore checkpoint'):
                    upstream_recovery.restore_owned(self.owner)
            self.owner.update_job=jobs.status(self.data)
            self.assertEqual(upstream_recovery.restore_owned(self.owner),expected)
            build.assert_called_once();launch.assert_called_once()
        self.assertEqual((temporary/'mine').read_bytes(),b'keep')
        self.assertEqual(jobs.status(self.data)['staging'],str(expected))
        self.assertFalse((self.base/'Helene 3.7.1 (2)').exists())

    def test_old_sender_receipts_and_unsupported_versions_stay_legacy(self):
        for version in ('3.7.0','fixture','3.7.2/../not-a-path','3.7.2.','3.7.2:stream'):
            with self.subTest(version=version):
                operation=hashlib.sha256(version.encode()).hexdigest()[:32]
                stage=state.staging(self.old,operation,folder_switch=True)
                new=stage/'Helene';new.mkdir(parents=True);self.version(new,version)
                self.assertEqual(state.release_stage(self.old,stage,operation),stage)
                self.assertEqual(helper.prepared_install_path(new).parent,stage)
                helper.validate_staging(SimpleNamespace(old=self.old,new=new,staging=stage,archive=[]))
        self.assertFalse((self.base/'not-a-path').exists())


if __name__=='__main__':unittest.main()
