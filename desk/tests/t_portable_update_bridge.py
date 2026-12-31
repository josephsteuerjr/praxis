"""Exercise the two 3.10→4.0 helper entries without starting a UI or a kernel."""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path as LocalPath
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(LocalPath(__file__).resolve().parents[1]))
from localharness import clean_update, code_transition, desktop_downloads, desktop_layout, first_start
from localharness import legacy_desktop, login_migration, migration_lifecycle, owner_stop, program_state
from localharness import portable_update_bridge as bridge, python_platform, python_updates, session_exit
from localharness import update_composition, update_profile, update_source
from localharness.package_notice import read, write
from localharness.windows_paths import Path


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def hashes(folder):
    return {path.relative_to(folder).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob('*') if path.is_file()}


def package(folder, version):
    meta = {'format':'helene-python-app.v1', 'delivery':'portable', 'version':version,
            'target':python_platform.runtime_target()}
    if version == '3.10.0':meta['portable_seed'] = legacy_desktop.SEED
    else:meta['desktop_profile'] = desktop_layout.FORMAT
    write(folder/'python-app.json', meta)
    for name in ('app/localharness/portable_update_bridge.py', 'app/windows_start.py', 'app/python_app.py',
                 'tree/agent.py', 'runtime/pythonw.exe', 'runtime/bin/python3', 'helene.exe', 'helene',
                 'Helene.app/Contents/MacOS/Helene'):
        put(folder/name, (version + name).encode())
        if os.name != 'nt':(folder/name).chmod(0o755)
    code_transition.seal(folder)
    write(folder/legacy_desktop.INVENTORY, {'format':'helene-python-program-files.v1', 'version':version,
                                            'files':hashes(folder)})


class Bridge(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        self.profile = base / 'профиль'
        self.home = self.profile / 'Helene'
        self.tree = self.home/'data' if os.name == 'nt' else self.home
        self.downloads = self.profile / 'Downloads'
        self.private = self.profile / '.praxis-desktop'
        self.enterContext(patch.dict(os.environ, HOME=str(self.profile), USERPROFILE=str(self.profile),
                                     LOCALAPPDATA=str(base/'local'), HELENE_USER_DATA=str(self.tree)))
        self.enterContext(patch.object(tempfile, 'gettempdir', return_value=str(base)))
        self.enterContext(patch.object(first_start.Places, 'current', return_value=first_start.Places(
            self.profile, (), (), self.downloads)))
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        self.enterContext(patch.object(desktop_downloads, '_downloads', return_value=self.downloads))
        self.enterContext(patch.object(owner_stop, 'stopped', return_value=False))
        self.enterContext(patch.object(legacy_desktop, '_quiescent'))
        self.enterContext(patch.object(migration_lifecycle, 'quiescent'))
        self.enterContext(patch.object(login_migration, 'capture'))
        self.wait = self.enterContext(patch.object(bridge.updater, 'wait_owner'))
        self.stages = []
        self.enterContext(patch('localharness.desktop_status.show', side_effect=lambda s, **options:self.stages.append(s) or nullcontext()))
        target = python_platform.runtime_target()  # platform.machine() can itself run Windows ver.exe
        self.spawn = self.enterContext(patch.object(bridge.subprocess, 'Popen'))
        self.enterContext(patch.object(python_updates, 'await_admission', side_effect=self.admitted))
        self.slot = self.private/(target + ('-debian' if target == 'linux-x86_64' else ''))
        self.old = self.slot / 'program'
        package(self.old, '3.10.0')
        record = {'format':legacy_desktop.SEED, 'id':'a'*32}
        write(self.slot/'active.json', dict(record, program='program'))
        write(self.old/legacy_desktop.MARKER, record)
        write(self.old/'helene.json', {'tree':str(self.tree), 'code':str(self.old/'tree'), 'setup_complete':True})
        write(self.old/'.helene/first-start.json', {'format':first_start.FORMAT, 'state':'completed',
              'completed_at':'2026-01-01T10:00:00+00:00', 'data':str(self.tree)})
        put(self.tree/'memory/groups/1/archive.jsonl', b'private')
        self.identity = 'b'*32

    def prepare(self, mode='clean', *, peer=False, version=None):
        if version is None:
            version = read(LocalPath(__file__).resolve().parents[1]/'app/package.json')['version']
        wrapper = 'Helene ' + version
        self.visible = self.downloads/wrapper/'Helene'
        self.before = [str(self.tree)]
        self.after = [str(self.tree)]
        actor = self.tree
        if peer:
            actor = self.profile/'Helene-agents/other-123/data'
            self.peer = self.home/'agents/other-123/data'
            put(actor/'memory/groups/peer/archive.jsonl', b'second profile')
            write(self.old/'agents/other/helene.json', {'tree':str(actor), 'code':str(self.old/'tree')})
            self.before.append(str(actor))
            self.after.append(str(self.peer))
        stage = self.slot/wrapper if mode=='clean' else program_state.staging(self.old, self.identity)
        self.new = stage / 'Helene'
        package(self.new, version)
        self.expected = hashes(self.new)
        write(self.new/'.helene/portable-stage/binding.json', program_state._binding(self.old, stage, self.identity))
        choice = {'format':'helene-source-choice.v1', 'mode':mode, 'old':str(self.old), 'new':str(self.new)}
        note = {'format':'helene-python-migration.v1', 'id':'c'*32, 'state':'prepared', 'source_policy':mode,
                'old_root':str(self.old), 'old_data_paths':self.before, 'new_root':str(self.new)}
        prepared = {'old':str(self.old), 'new':str(self.new), 'note':note}
        if mode == 'clean':
            note.update(clean_switch=clean_update.FORMAT, old_directory_identity=program_state._file_id(self.old))
            prepared.update(format=clean_update.FORMAT)
        else:
            choice.update(update_source.identity(self.old,self.new), require_review=True)
            note.update(new_root=str(self.old), update_source=str(self.new), source_choice=choice)
            prepared.update(format='helene-prepared-install.v1', folder_switch=False, selection=update_profile.selection(self.old))
            write(self.new/'source-materials.json', {'id':note['id'],'target':str(self.old)})
        write(self.new/'.helene/source-choice.json', choice)
        write(self.new/'python-migration.json', note)
        write(bridge._prepared(self.new), prepared)
        job = {'id':self.identity, 'format':'helene-desktop-update-request.v2', 'tree':str(actor), 'kind':'install',
               'program':str(self.old), 'staging':str(stage), 'source_mode':mode, 'from_version':'3.10.0', 'state':'running'}
        path = bridge.jobs.path(actor)
        write(path, job)
        write(self.new/'.helene/incoming-job.json', {'id':self.identity, 'program':str(self.old),
              'path':str(path), 'incoming':str(self.new)})
        self.args = SimpleNamespace(old=self.old, new=self.new, staging=stage, archive=[], cleanup=False,
            pid=123, job_id=self.identity, job=path, admission_name='updater-admitted-'+'d'*32+'.json',
            browser=True, source_mode=None)

    def admitted(self, process, scratch, old, *, receipt_name):
        self.assertEqual(scratch, bridge._scratch(self.new))
        self.assertEqual(old, self.old)
        self.assertNotEqual(receipt_name, self.args.admission_name)
        return read(scratch/self.args.admission_name)  # both simulated helpers use this test PID

    def publish(self):
        self.assertEqual(bridge.enter(self.args), 0)
        self.assertEqual(self.stages, ['downloads'])
        self.assertEqual(self.spawn.call_count, 1, [call.args[0][:2] for call in self.spawn.call_args_list])
        argv = self.spawn.call_args.args[0]
        self.assertTrue(Path(argv[0]).is_relative_to(self.visible/'runtime'))
        self.assertEqual(argv[1], '-B')
        self.assertEqual(Path(argv[2]), self.visible/'app/localharness/portable_update_bridge.py')
        env = self.spawn.call_args.kwargs['env']
        self.assertEqual(env['HELENE_USER_DATA'], str(self.tree))
        self.assertEqual(env['HELENE_RECOVERY_AUTOMATIC'], '1')
        self.assertEqual(read(self.slot/'active.json')['program'], 'program')
        self.assertFalse((self.home/'desktop').exists())
        self.assertEqual(hashes(self.visible), self.expected)
        self.assertEqual(read(self.args.job)['state'], 'handed_off')
        self.packet = json.loads(argv[-1])

    def resume(self):
        with patch.object(bridge, '__file__', str(self.visible/'app/localharness/portable_update_bridge.py')):
            return bridge._resume(self.packet)

    def started(self, argv, **kwargs):
        self.assertFalse(self.private.exists())
        self.assertEqual(self.stages, ['downloads', 'profile'])
        self.assertEqual(kwargs['cwd'], self.visible)
        self.assertIn('--browser', argv)
        self.assertEqual(Path(argv[argv.index('--root')+1]), self.visible)
        self.assertTrue(Path(argv[0]).is_relative_to(self.visible))
        receipt = program_state.operation_root(self.visible)/'python-migration.json'
        note = read(receipt)
        self.assertEqual(note['new_root'], str(self.visible))
        self.assertEqual(note['data_paths'], self.after)
        self.assertEqual(note['old_data_paths'], self.before)
        if self.before != self.after:
            self.assertEqual(note['data_relocation']['aliases'], {self.before[-1]:self.after[-1]})
        self.assertEqual(note['state'], 'prepared')
        write(receipt, dict(note, state='completed', startup_proof={'test':True}))

    def test_external_main_rejected_before_shutdown(self):
        self.prepare()
        external = self.profile/'external'
        external.mkdir()
        config = self.old/'helene.json'
        write(config, dict(read(config),tree=str(external)))
        with self.assertRaisesRegex(ValueError, 'Import the existing agent'):
            bridge.enter(self.args)
        self.wait.assert_not_called()
        self.spawn.assert_not_called()
        self.assertFalse((bridge._scratch(self.new)/self.args.admission_name).exists())
        self.assertTrue(config.exists())

    def test_clean_handoff_and_visible_proof(self):
        self.prepare()
        self.publish()
        self.spawn.side_effect = self.started
        self.assertEqual(self.resume(), 0)
        self.assertEqual(self.wait.call_count, 2)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(hashes(self.visible), self.expected)
        self.assertEqual(read(self.home/'desktop/helene.json')['code'], str(self.visible/'tree'))
        self.assertEqual((self.tree/'memory/groups/1/archive.jsonl').read_bytes(), b'private')
        self.assertEqual(read(self.args.job)['state'], 'completed')
        self.assertEqual(read(self.args.job)['result']['installed_root'], str(self.visible))

    def test_previous_patch_can_still_complete_a_handoff(self):
        self.prepare(version='4.0.1')
        self.publish()
        self.spawn.side_effect = self.started
        self.assertEqual(self.resume(), 0)
        self.assertEqual(read(self.visible/'python-app.json')['version'], '4.0.1')

    def test_unqualified_incoming_version_cannot_retire_the_slot(self):
        self.prepare(version='99.0.0')
        with self.assertRaises(ValueError):
            bridge.enter(self.args)
        self.wait.assert_not_called()
        self.spawn.assert_not_called()
        self.assertFalse(self.downloads.exists())
        self.assertTrue((self.old/'helene.json').is_file())

    def test_published_but_corrupt_cannot_retire(self):
        self.prepare()
        self.publish()
        put(self.visible/'tree/agent.py', b'changed')
        with self.assertRaises(ValueError):self.resume()
        self.assertEqual(read(self.args.job)['state'], 'attention')
        self.assertTrue((self.old/'helene.json').exists())
        self.assertEqual(self.spawn.call_count, 1)

    def hold_main(self):
        marker = 'a'*24
        config = self.old/'helene.json'
        write(config, dict(read(config), mode='local', return_pending=marker))
        write(self.tree/'memory/.state/server-transfer.json',
              {'id':marker, 'phase':'server-stopped', 'returned':{'id':'here'}})

    def test_held_main_without_an_active_peer_cannot_confirm_migration(self):
        self.prepare()
        self.hold_main()
        with self.assertRaisesRegex(RuntimeError, 'No active profile'):bridge.enter(self.args)
        self.assertFalse((bridge._scratch(self.new)/self.args.admission_name).exists())
        self.assertTrue(self.old.exists())
        self.spawn.assert_not_called()

    def test_initiating_peer_moves_with_its_job(self):
        self.prepare(peer=True)
        self.hold_main()
        self.publish()
        self.spawn.side_effect = self.started
        self.assertEqual(self.resume(), 0)
        self.assertFalse(Path(self.before[-1]).exists())
        path = bridge.jobs.path(self.peer)
        self.assertEqual(read(path)['tree'], str(self.peer))
        self.assertEqual(read(path)['state'], 'completed')
        self.assertEqual(read(bridge.jobs.incoming_reference(self.visible))['path'], str(path))
        self.assertEqual((self.peer/'memory/groups/peer/archive.jsonl').read_bytes(), b'second profile')
        self.assertIsNone(bridge._importing.get())

    def interrupted_peer(self, *, rebound):
        self.prepare(peer=True)
        self.publish()
        move = bridge.moved_profile
        def crash(old, new):
            if rebound:move(old,new)
            raise RuntimeError('interrupted peer move')
        with patch.object(bridge, 'moved_profile', side_effect=crash), self.assertRaisesRegex(RuntimeError,'interrupted peer move'):
            self.resume()
        self.assertIsNone(bridge._importing.get())
        self.assertFalse(Path(self.before[-1]).exists())
        self.assertTrue(self.peer.exists())
        path = bridge.jobs.path(self.peer)
        self.assertEqual(read(path)['tree'], self.after[-1] if rebound else self.before[-1])
        # A manual relaunch after the helper exited must only finish moving
        # this journalled generation. Never replay admission or agent work.
        with patch('localharness.session_host.process_state', return_value='absent'):
            desktop_layout.prepare(self.visible)
            desktop_layout.prepare(self.visible)
        self.assertEqual(read(path)['state'], 'superseded')
        self.assertEqual(read(self.home/'desktop/agents/other/helene.json')['tree'], str(self.peer))
        self.assertEqual((self.peer/'memory/groups/peer/archive.jsonl').read_bytes(), b'second profile')
        self.assertEqual(self.spawn.call_count, 1)

    def test_interrupted_peer_before_rebinding(self):
        self.interrupted_peer(rebound=False)

    def test_interrupted_peer_after_rebinding(self):
        self.interrupted_peer(rebound=True)

    def test_wrong_helper_cannot_move_peer(self):
        self.prepare(peer=True)
        self.publish()
        write(self.args.job, dict(read(self.args.job), helper={'pid':1, 'birth':0}))
        with self.assertRaisesRegex(ValueError, 'handoff was not confirmed'):self.resume()
        self.assertTrue(self.old.exists())
        self.assertFalse(self.peer.exists())
        self.assertEqual(self.spawn.call_count, 1)

    def test_stop_before_admission(self):
        self.prepare()
        owner_stop.stopped.return_value = True
        with self.assertRaises(InterruptedError):bridge.enter(self.args)
        self.assertFalse((bridge._scratch(self.new)/self.args.admission_name).exists())
        self.assertFalse(self.downloads.exists())
        self.spawn.assert_not_called()

    def test_owner_latch_while_waiting_for_the_incoming_helper(self):
        self.prepare()
        self.publish()
        self.wait.side_effect = lambda *a, **k:write(self.home/'data/owner-stop.json', {'state':'stop'})
        with self.assertRaises(InterruptedError):self.resume()
        self.assertFalse((self.home/'desktop').exists())
        self.assertTrue((self.old/'helene.json').is_file())
        self.assertEqual(self.spawn.call_count, 1)

    def test_cancelled_job_cannot_publish(self):
        self.prepare()
        write(self.args.job, dict(read(self.args.job), cancel_requested=True))
        with self.assertRaises(InterruptedError):bridge.enter(self.args)
        self.assertFalse(self.downloads.exists())
        self.spawn.assert_not_called()

    def test_exit_after_admission(self):
        self.prepare()
        self.wait.side_effect = lambda *a, **k:write(session_exit.profile_path(self.old,self.tree), {})
        with self.assertRaises(InterruptedError):bridge.enter(self.args)
        self.assertFalse(self.downloads.exists())
        self.spawn.assert_not_called()

    def test_stop_during_import(self):
        self.prepare()
        self.publish()
        original = legacy_desktop._save
        def stop(*args, **kwargs):
            result = original(*args, **kwargs)
            put(self.old/'owner-stop.json', b'stop')
            return result
        with patch.object(legacy_desktop,'_save',side_effect=stop), self.assertRaises((InterruptedError,ValueError)):
            self.resume()
        self.assertTrue((self.old/'helene.json').is_file())
        self.assertFalse((self.home/'desktop').exists())
        self.assertEqual(self.spawn.call_count, 1)

    def test_tampered_preparation_or_foreign_job(self):
        self.prepare()
        write(self.new/'python-migration.json', {'id':'wrong'})
        with self.assertRaises(ValueError):bridge.enter(self.args)
        write(self.new/'python-migration.json', read(bridge._prepared(self.new))['note'])
        write(self.args.job, dict(read(self.args.job), id='other'))
        with self.assertRaises(ValueError):bridge.enter(self.args)
        self.assertFalse((bridge._scratch(self.new)/self.args.admission_name).exists())
        self.spawn.assert_not_called()

    def test_preserve_uses_reviewed_changes_not_prepared_scratch(self):
        self.prepare('preserve')
        directory = self.tree/'memory/.source-updates/plan'
        content = b'reviewed change'
        put(directory/'result/agent.py', content)
        put(self.new/'code/agent.py', b'unreviewed scratch')
        choice = read(self.new/'.helene/source-choice.json')
        source = str(self.old/'tree')
        incoming = read(self.new/'code-upstream.json')['files']
        accepted = {'agent.py':{'sha256':hashlib.sha256(content).hexdigest()}}
        write(directory/'plan.json', {'require_review':True, 'state':'ready', 'files':{'incoming':incoming},
              'local_path':source, 'result':accepted})
        write(self.new/'code-transition-plan.json', {'format':'helene-code-plan.v1', 'old':str(self.old),
              'choice':choice, 'require_review':True, 'sources':[source], 'incoming':incoming,
              'plans':[{'source':source, 'directory':str(directory)}]})
        write(update_composition.overlay_path(self.new), {'format':update_composition.FORMAT, 'identities':[], 'files':{}})
        self.expected['tree/agent.py'] = accepted['agent.py']['sha256']
        with patch.object(code_transition, 'validate') as gate, patch.object(update_source, 'selected', return_value=choice):
            gate.side_effect = ValueError('review withdrawn')
            with self.assertRaisesRegex(ValueError,'review withdrawn'):bridge.overlay(self.new)
            gate.side_effect = None
            self.publish()
            self.spawn.side_effect = self.started
            self.assertEqual(self.resume(), 0)
            self.assertEqual(gate.call_count, 3)
        self.assertEqual((self.visible/'tree/agent.py').read_bytes(), content)
        self.assertEqual(read(self.args.job)['state'], 'completed')


if __name__ == '__main__':
    unittest.main()
