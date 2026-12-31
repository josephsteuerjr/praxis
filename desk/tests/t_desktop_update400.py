"""Offline ZIP → sender → incoming helper → visible application startup.

HELENE_TEST_310_DESK may point at an extracted 59644936:desk for the old
sender. No downloads or git checkout in the test. Synthetic review and OS
boundaries; actual Git A/L/B, preparation, custody receipts, publication,
profile import/rebinding and migration acknowledgement.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

SENDER = __name__ == '__main__' and sys.argv[1:2] == ['--legacy-sender']
sys.path.insert(0, os.environ['HELENE_TEST_310_DESK'] if SENDER else str(Path(__file__).resolve().parents[1]))
from localharness import authored_baseline, code_transition, desktop_update_request as jobs, first_start
from localharness import migration_lifecycle, program_state, python_platform, python_updates as updates
from localharness import python_source_updater as helper, source_merge, source_update, update_composition
from localharness.package_notice import read, write


def fixture_review(old, new, row, notify):
    # No model or service. Bind this synthetic approval to the real, tiny
    # composition, not to the result of a network or shell command.
    directory = Path(row['directory'])
    plan = source_merge.validate_inputs(directory)
    if not plan['require_review'] or plan['state'] != 'ready':
        raise AssertionError('Expected an automatically merged, review-required fixture')
    operation = {'coordinator': {'kind':'incoming-update-runtime.v1', 'program':str(new)},
                 'input_sha256':source_merge.input_signature(plan)}
    update_composition.prepare(directory, operation)
    signature = update_composition.signature(directory, operation)
    marker = directory/'fixture-signature'
    if marker.exists():fixture_validate(directory)
    else:marker.write_text(signature)
    row.update(state='ready', error='')


def fixture_validate(directory):
    path = Path(directory)
    if update_composition.signature(path) != (path/'fixture-signature').read_text():
        raise AssertionError('Different candidate at application')


def legacy_send(old, data, archive, mode):
    owner = SimpleNamespace(root=old, update_job=read(jobs.path(data)), event=Mock())
    import psutil
    process={'pid':os.getpid(),'birth':psutil.Process().create_time()}
    owner.update_job.update(confirmed_by='window',execution_owner=process,
                            admission=dict(process,generation='sender'))
    def launch(argv, **kwargs):
        # The parent runs the 4.0 helper. The actual 3.10 await_admission
        # reads its PID/birth and receipt; never let a test timer call os._exit.
        print(json.dumps(argv), flush=True)
        return SimpleNamespace(pid=int(input()), poll=lambda:None, terminate=Mock(), wait=Mock())
    if not Path(updates.__file__).resolve().is_relative_to(Path(os.environ['HELENE_TEST_310_DESK']).resolve()):
        raise AssertionError('The legacy sender must come from the supplied 3.10 folder')
    with patch('localharness.owner_stop.stopped', return_value=False), \
         patch('localharness.session_exit.requested', return_value=False), \
         patch.object(first_start.Places, 'current', return_value=SimpleNamespace(data=data,profile=data.parent.parent)), \
         patch('localharness.portable_profile.default_data', return_value=data), \
         patch.object(code_transition, '_admit', side_effect=fixture_review), \
         patch.object(source_update, 'validate_ready', side_effect=fixture_validate), \
         patch.object(updates,'subprocess',SimpleNamespace(Popen=launch,DEVNULL=subprocess.DEVNULL,STDOUT=subprocess.STDOUT)), \
         patch.object(updates.threading,'Timer') as timer:
        if mode in ('clean','preserve'):
            # Same 3.10 session: cancel preserve during review, then request
            # another update. The historical, unbound stage cannot become code.
            current=owner.update_job
            prior=dict(current,id='c'*32,source_mode='preserve')
            owner.update_job=prior
            jobs._save(data,prior)
            with patch.object(updates,'prepare_code',side_effect=InterruptedError('cancel preserve')):
                try:updates._update_install(owner, archive, sourceMode='preserve')
                except InterruptedError:pass
                else:raise AssertionError('Cancelled preserve started a helper')
            (Path(prior['staging'])/'mine.txt').write_bytes(b'old preserve scratch')
            jobs._save(data,dict(prior,state='cancelled',cancel_requested=True))
            owner.update_job=current
        jobs._save(data,owner.update_job)
        result = updates._update_install(owner, archive, sourceMode=mode)
        timer.return_value.start.assert_called_once()
        print(json.dumps(result), flush=True)


class DesktopUpdates(unittest.TestCase):
    def setUp(self):
        from localharness import desktop_layout, desktop_downloads
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base/'Helene'
        self.desktop = self.home/'desktop'
        self.data = self.home/'data'
        self.data.mkdir(parents=True)
        (self.data/'private').write_bytes(b'owner memory')
        self.downloads = self.base/'Downloads'
        self.old = self.downloads/'Helene 4.0.0/Helene'
        self.enterContext(patch.dict(os.environ, {k:str(self.base) for k in ('HOME','USERPROFILE','LOCALAPPDATA','APPDATA','XDG_CONFIG_HOME')}))
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        self.enterContext(patch.object(sys,'path',list(sys.path)))
        self.enterContext(patch.object(desktop_downloads,'_downloads', return_value=self.downloads))
        self.enterContext(patch.object(first_start.Places, 'current', return_value=SimpleNamespace(
            data=self.data, profile=self.base, downloads=self.downloads)))
        for func in ('owner_stop.stopped','session_exit.requested','session_host.ensure_available'):
            self.enterContext(patch('localharness.'+func,return_value=False))
        for func in ('login_migration.commit','login_migration.capture','component_store.migrate_pins','migration_lifecycle.quiescent'):
            self.enterContext(patch('localharness.'+func,return_value={}))
        self.enterContext(patch.object(code_transition,'_admit',side_effect=fixture_review))
        self.enterContext(patch.object(source_update,'validate_ready',side_effect=fixture_validate))

    def package(self, root, version):
        meta = {'format':'helene-python-app.v1', 'version':version, 'delivery':'portable',
                'target':python_platform.runtime_target()}
        if version.startswith('3.'):meta['portable_seed']='helene-desktop-seed.v1'
        else:meta['desktop_profile']='helene-desktop-profile.v1'
        write(root/'python-app.json',meta)
        for name in ('tree/agent.py','app/python_app.py','app/localharness/python_source_updater.py',
                     'app/localharness/portable_update_bridge.py','app/windows_start.py','runtime/pythonw.exe',
                     'runtime/python.exe','runtime/bin/python3','helene','helene.exe','Helene.app/Contents/MacOS/Helene'):
            path = root/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(('# test only '+version+'\n').encode())
            if os.name!='nt' and name in ('helene','runtime/bin/python3','Helene.app/Contents/MacOS/Helene'):
                path.chmod(0o755)
        code_transition.seal(root)
        authored_baseline.seal(root)
        write(root/'python-package-files.json', {'format':'helene-python-program-files.v1','version':version,
              'files':{p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in root.rglob('*') if p.is_file()}})

    def fixture(self, mode, *, legacy=False):
        if legacy:
            target = python_platform.runtime_target()
            self.old = self.base/'.praxis-desktop'/(target+('-debian' if target=='linux-x86_64' else ''))/'program'
            self.package(self.old, '3.10.0')
            marker={'format':'helene-desktop-seed.v1','id':'b'*32}
            write(self.old/'.helene/seed.json',marker)
            write(self.old.parent/'active.json',dict(marker,program='program'))
            settings=self.old
        else:
            self.package(self.old, '4.0.0')
            settings=self.desktop
        write(settings/'helene.json',{'mode':'local','tree':str(self.data),'code':str(self.old/'tree'),'custom':'owner'})
        self.peer = self.home/'agents/peer'
        self.peer.mkdir(parents=True)
        write(settings/'agents/peer/helene.json', {'mode':'local','tree':str(self.peer),'code':str(self.old/'tree')})
        (self.old/'tree/author.py').write_bytes(b'# authored\n')
        delivery=self.base/'delivery'
        self.package(delivery, '4.0.0' if legacy else '4.0.1')
        archive=self.base/'incoming.zip'
        with zipfile.ZipFile(archive,'w') as z:
            for p in delivery.rglob('*'):
                if p.is_file():z.write(p,'Helene/'+p.relative_to(delivery).as_posix())
        job={'format':'helene-desktop-update-request.v2','from_version':read(self.old/'python-app.json')['version'],
             'id':'a'*32,'tree':str(self.data),'program':str(self.old),'kind':'install', 'source_mode':mode,
             'state':'running','archive_sha256':hashlib.sha256(archive.read_bytes()).hexdigest()}
        write(jobs.path(self.data),job)
        self.owner=SimpleNamespace(root=self.old,event=Mock(),update_job=job)
        return archive

    def prepare(self, archive, mode):
        with patch.object(updates,'_launch_handoff',side_effect=lambda *a:a):
            owner,stage,new,interpreter,progress=updates._update_install(self.owner,archive,sourceMode=mode)
        self.assertEqual(stage,self.downloads/'Helene 4.0.1')
        self.assertEqual(new,stage/'Helene')
        self.assertTrue(interpreter.is_relative_to(new))
        self.assertTrue(helper.prepared_install_path(new).is_relative_to(self.desktop))
        self.assertTrue(progress.path.is_relative_to(self.desktop))
        self.assertNotEqual(program_state.operation_root(self.old),program_state.operation_root(new))
        self.assertEqual(read(self.desktop/'helene.json')['code'],str(self.old/'tree'))
        self.assertEqual((self.old/'tree/author.py').read_bytes(),b'# authored\n')
        return SimpleNamespace(old=owner.root,new=new,staging=stage,archive=[],job=jobs.path(self.data),
              job_id=owner.update_job['id'],cleanup=False,browser=False,pid=0,admission_name='updater-admitted.json')

    def launched(self, argv, **kwargs):
        from localharness import app_migration, desktop_layout
        new = Path(argv[argv.index('--root')+1])
        identity = argv[argv.index('--migration')+1]
        self.assertTrue(Path(argv[0]).is_relative_to(new))
        self.assertTrue(new.is_relative_to(self.downloads))
        self.assertFalse((self.base/'.praxis-desktop').exists())
        helper.recover_startup(new, identity)
        desktop_layout.prepare(new)
        note=app_migration.confirm_started(new,identity,proof={'tree':str(self.data),'code':str(new/'tree'),
                                                           'channel_pid':22,'runner_pid':23})
        self.assertEqual(note['state'],'completed')
        self.assertFalse(note['cleanup_errors'])
        self.assertEqual(read(self.desktop/'helene.json')['custom'],'owner')
        self.assertEqual(read(self.desktop/'agents/peer/helene.json')['code'],str(new/'tree'))
        self.assertEqual((self.data/'private').read_bytes(),b'owner memory')
        for path in ('helene.json','agents','.helene','python-migration.json','code-transition-plan.json'):
            self.assertFalse((new/path).exists(),path)
        self.launched_root=new
        return SimpleNamespace(poll=lambda:None)

    def finish(self, args):
        from localharness import portable_update
        helper.validate_staging(args)
        with patch.object(portable_update.subprocess,'Popen',side_effect=self.launched):
            self.assertEqual(helper.perform(args),0)
        self.assertEqual(self.launched_root,args.new)
        self.assertFalse(jobs.status(self.data)['result']['old_folder_removed'])
        self.assertEqual((self.old/'tree/author.py').read_bytes(),b'# authored\n')

    def test_clean_handoff_and_reopen_previous_extraction(self):
        from localharness import desktop_layout
        archive=self.fixture('clean')
        args=self.prepare(archive,'clean')
        with patch.object(updates,'_extract',side_effect=AssertionError('unexpected duplicate extraction')):
            self.assertEqual(self.prepare(archive,'clean').new,args.new)
        self.finish(args)
        self.assertFalse((args.new/'tree/author.py').exists())
        shutil.rmtree(args.new)
        desktop_layout.prepare(self.old)
        self.assertEqual(read(self.desktop/'helene.json')['code'],str(self.old/'tree'))
        self.assertEqual((self.data/'private').read_bytes(),b'owner memory')

    def test_preserve_is_reviewed_and_selects_merged_source(self):
        args=self.prepare(self.fixture('preserve'),'preserve')
        self.assertTrue(code_transition._admit.called)
        self.assertTrue(source_update.validate_ready.called)
        self.assertEqual((args.new/'tree/author.py').read_bytes(),b'# authored\n')
        plan=program_state.operation_root(args.new)/'code-transition-plan.json'
        original=plan.read_bytes();plan.unlink()
        with self.assertRaisesRegex(ValueError,'composition is missing'):helper.validate_staging(args)
        plan.write_bytes(original)
        self.finish(args)

    def test_no_live_profile_move_or_legacy_cleanup(self):
        args=self.prepare(self.fixture('clean'),'clean')
        args.cleanup=True
        with self.assertRaises(ValueError):helper.validate_staging(args)
        args.cleanup=False
        with patch.object(migration_lifecycle,'owner_lease_available',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'owns'):helper.perform(args)
        self.assertEqual(read(self.desktop/'helene.json')['code'],str(self.old/'tree'))
        self.assertFalse((program_state.operation_root(args.new)/'python-migration.json').exists())
        self.assertEqual((self.data/'private').read_bytes(),b'owner memory')

    def test_changed_selection_and_unsupported_mode(self):
        archive=self.fixture('clean')
        with self.assertRaises(ValueError):updates._update_install(self.owner,archive,sourceMode='unknown')
        with patch('localharness.agents.update_roster',return_value=([],{'base':{'id':'held'}})), \
             patch.object(updates,'_launch_handoff') as launch:
            with self.assertRaisesRegex(RuntimeError,'No active profile'):
                updates._update_install(self.owner,archive,sourceMode='clean')
            launch.assert_not_called()
        args=self.prepare(archive,'clean')
        replacement=self.home/'new';replacement.mkdir()
        write(self.desktop/'helene.json',dict(read(self.desktop/'helene.json'),tree=str(replacement)))
        with self.assertRaisesRegex(ValueError,'changed'):helper.validate_prepared(self.old,args.new)

    def test_interrupted_310_unpack_only_with_exact_job_and_departed_writer(self):
        from localharness import desktop_layout, legacy_desktop
        self.fixture('clean',legacy=True)
        current=jobs.status(self.data)
        stage=program_state.staging(self.old,current['id'],folder_switch=True)
        (stage/'Helene').mkdir(parents=True)
        (stage/'Helene/python-app.json').write_bytes(b'{')
        (stage/'mine.txt').write_bytes(b'unknown and precious')
        visible=self.downloads/'Helene 4.0.0/Helene'
        self.package(visible,'4.0.0')
        job=dict(current,staging=str(stage),phase='unpacking',confirmed_by='window',
                 execution_owner={'pid':100,'birth':1})
        with patch('localharness.session_host.process_state') as observe:
            for state,identity in [('alive',job['id']),('unknown',job['id']),('absent','f'*32)]:
                observe.return_value=state
                write(jobs.path(self.data),dict(job,id=identity))
                with self.assertRaises((ValueError,FileNotFoundError)):
                    desktop_layout.prepare(visible)
                self.assertTrue((stage/'mine.txt').is_file())
                self.assertFalse(self.desktop.exists())
            write(jobs.path(self.data),job)
            desktop_layout.prepare(visible)
            jobs.supersede_inactive_legacy(self.data)
            self.assertEqual(jobs.status(self.data)['state'],'superseded')
        saved=self.desktop/legacy_desktop.RECORD/'other'/stage.name
        self.assertEqual((saved/'mine.txt').read_bytes(),b'unknown and precious')
        self.assertEqual((saved/'Helene/python-app.json').read_bytes(),b'{')
        self.assertFalse((self.base/'.praxis-desktop').exists())

    def test_interrupted_310_release_move_bound_to_both_directory_identities(self):
        from localharness import desktop_layout, legacy_desktop
        self.fixture('clean',legacy=True)
        current=jobs.status(self.data)
        scratch=program_state.staging(self.old,current['id'],folder_switch=True)
        wrapper=self.old.parent/'Helene 4.0.0';wrapper.mkdir()
        child=scratch/'Helene';self.package(child,'4.0.0')
        (child/'mine.txt').write_bytes(b'unknown and precious')
        proof=program_state._binding(self.old,wrapper,current['id'],source=child)
        move={'binding':proof,'scratch_id':program_state._file_id(scratch)}
        job=dict(current,staging=str(scratch),phase='preparing',confirmed_by='window',
                 release_move=move,execution_owner={'pid':100,'birth':1})
        visible=self.downloads/'Helene 4.0.0/Helene';self.package(visible,'4.0.0')
        with patch('localharness.session_host.process_state',return_value='absent'):
            write(jobs.path(self.data),job)
            self.assertEqual(list(legacy_desktop._identify(self.old.parent)[1]),[self.old])
            child.rename(wrapper/'Helene')
            for bad in (dict(move,scratch_id=[0,0]),dict(move,binding=dict(proof,program_id=[0,0])),
                        dict(move,binding=dict(proof,wrapper_id=[0,0]))):
                write(jobs.path(self.data),dict(job,release_move=bad))
                with self.assertRaises((ValueError,FileNotFoundError)):desktop_layout.prepare(visible)
                self.assertTrue((wrapper/'Helene/mine.txt').is_file())
            scratch.rmdir()
            write(jobs.path(self.data),job)
            desktop_layout.prepare(visible)
        self.assertEqual(jobs.status(self.data)['state'],'superseded')
        saved=self.desktop/legacy_desktop.RECORD/'other'/wrapper.name
        self.assertEqual((saved/'Helene/mine.txt').read_bytes(),b'unknown and precious')
        self.assertFalse((self.base/'.praxis-desktop').exists())

    def legacy(self,mode):
        from localharness import portable_update_bridge as bridge, portable_update
        status=self.enterContext(patch('localharness.desktop_status.show'))
        archive=self.fixture(mode,legacy=True)
        command=[sys.executable,'-B',str(Path(__file__).resolve()),'--legacy-sender',str(self.old),str(self.data),str(archive),mode]
        with subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as child:
            try:
                line=child.stdout.readline()
                if not line:self.fail(child.stderr.read())
                argv=json.loads(line)
                self.assertEqual(Path(argv[argv.index('--old')+1]),self.old)
                def owner_exit(*a,**kw):
                    out,error=child.communicate(str(os.getpid())+'\n',timeout=30)
                    self.assertEqual(child.returncode,0,error)
                    self.assertEqual(json.loads(out)['updater_pid'],os.getpid())
                packets=[]
                def new_helper(command,**kw):
                    packet=json.loads(command[-1]);packets.append(packet)
                    self.assertTrue(Path(command[0]).is_relative_to(self.downloads))
                    bridge._admit(SimpleNamespace(old=self.old,new=Path(packet['new']),job_id=packet['job_id']),packet['admission_name'])
                    return SimpleNamespace(pid=os.getpid(),poll=lambda:None)
                with patch.object(sys,'argv',argv[1:]),patch.object(helper,'wait_owner',side_effect=owner_exit), \
                     patch.object(bridge.subprocess,'Popen',side_effect=new_helper):
                    self.assertEqual(helper.main(),0)
            finally:
                if child.poll() is None:child.kill()
        visible=self.downloads/'Helene 4.0.0/Helene'
        self.assertFalse(self.desktop.exists())
        self.assertTrue(self.old.exists())
        with patch.object(bridge,'__file__',str(visible/'app/localharness/portable_update_bridge.py')), \
             patch.object(bridge,'_admit'),patch.object(helper,'wait_owner'), \
             patch.object(portable_update.subprocess,'Popen',side_effect=self.launched):
            self.assertEqual(bridge._resume(packets[0]),0)
        self.assertEqual(self.launched_root,visible)
        self.assertEqual((visible/'tree/author.py').exists(),mode=='preserve')
        if mode=='clean':
            self.assertEqual([p.read_bytes() for p in self.desktop.rglob('mine.txt')],[b'old preserve scratch'])
        self.assertTrue(jobs.status(self.data)['result']['old_folder_removed'])
        self.assertEqual([call.args[0] for call in status.call_args_list],['downloads','profile'])
        # A crash just after successful retirement leaves the 3.10 job
        # pointing at an absent hidden stage. No still-live helper is taken
        # over and a dead one cannot block all subsequent updates forever.
        prior=dict(jobs.status(self.data),state='handed_off',phase='handoff')
        prior.pop('result')
        write(jobs.path(self.data),prior)
        for observed in ('alive','unknown','absent'):
            with patch('localharness.session_host.process_state',return_value=observed):
                jobs.supersede_inactive_legacy(self.data)
            expected='superseded' if observed=='absent' else 'handed_off'
            self.assertEqual(jobs.status(self.data)['state'],expected)

    @unittest.skipUnless(os.environ.get('HELENE_TEST_310_DESK'),'requires 59644936 desk snapshot')
    def test_sender_310_clean(self):self.legacy('clean')

    @unittest.skipUnless(os.environ.get('HELENE_TEST_310_DESK'),'requires 59644936 desk snapshot')
    def test_sender_310_preserve(self):self.legacy('preserve')


if __name__=='__main__':
    if SENDER:legacy_send(*map(Path,sys.argv[2:5]),sys.argv[5])
    else:unittest.main()
