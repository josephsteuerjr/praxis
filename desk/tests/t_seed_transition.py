"""Private ZIP handoff and real on-disk cutover, with synthetic owners only."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import agents, app_migration, clean_startup as startup, clean_update as clean
from localharness import migration_lifecycle as lifecycle, owner_stop, portable_profile as profile
from localharness import portable_seed as seed, program_state, python_source_updater as updater
from localharness import runner_startup, session_exit, session_host, window_preferences
from localharness.package_notice import read, write
from localharness.python_platform import runtime_target
from t_portable_seed import put, release, snapshot


class SeedTransition(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = base/'user'
        self.data = self.home/('Helene/data' if os.name == 'nt' else 'Helene')
        self.seed = release(base/'new download'/'Helene', runtime_target())
        self.old = base/'old download'/'Helene'
        self.peer = Path('agents/dawn')
        self.ticket = self.peer/'kit-birth.json'
        put(self.old/'python-app.json', {'format':'helene-python-app.v1', 'version':'3.9.0', 'target':runtime_target()})
        put(self.old/'app/python_app.py', b'# old')
        put(self.old/'tree/agent.py', b'# authored')
        put(self.old/'unknown.dat', b'not ours')
        put(self.old/'helene.json', {'tree':str(self.data), 'code':'tree', 'setup_complete':True, 'port':8180})
        put(self.old/self.peer/'helene.json', {'tree':'data', 'code':'../../tree', 'port':8181})
        put(self.old/self.ticket, {'schema':1,'state':'prepared','source':'agents.create',
                                   'tree':str(self.old/self.peer/'data')})
        put(self.old/self.peer/'soul-seed.md', b'Dawn')
        put(self.old/self.peer/'skills-seed/note.md', b'Skill')
        put(self.old/'agent-default.json', {'id':'dawn'})
        put(self.old/'window-preferences.json', {'draft.main':'before'})
        put(self.data/'memory/.control/profile-identity.json', {'id':'main-profile', 'agent_name':'Main'})
        put(self.old/'portable-program.json', {'format':'helene-portable-program.v1',
                'profiles':{'helene.json':{'path':str(self.data),'id':'main-profile'}}})
        put(self.data/'memory/groups/history', b'only copy')
        put(session_exit.profile_path(self.old,self.data), {'format':session_exit.FORMAT,'program':str(self.old)})
        self.latch = self.data/'owner-stop.json'
        for mock in (patch.object(seed, '_profile', return_value=self.home),
                     patch.object(profile, 'default_data', return_value=self.data),
                     patch.object(owner_stop, 'seed_file', return_value=self.latch),
                     patch.object(owner_stop, 'client_file', return_value=self.latch),
                     patch.object(lifecycle, 'quiescent', return_value=True),
                     patch.object(lifecycle, 'owned_processes', create=True, return_value=[]),
                     patch.object(lifecycle, 'cleanup_installation', return_value={}),
                     patch.object(lifecycle, 'install_shortcuts', return_value=[]),
                     patch('localharness.login_migration.commit', return_value={}),
                     patch.object(lifecycle, 'stop', side_effect=AssertionError('unexpected process control')),
                     patch.object(session_host, '_rpc', side_effect=AssertionError('unexpected owner RPC'))):
            self.enterContext(mock)
        self.packed = snapshot(self.seed)
        self.root = seed.prepare(self.seed)
        self.assertEqual(seed.previous(self.root), self.old)

    def confirm(self, root, value):
        proof = dict(id='main', tree=str(self.data), channel_pid=1, runner_pid=2, code=str(root/'tree'))
        if self.latch.exists():proof = dict(stopped=True, root=str(root))
        return app_migration.confirm_started(root, value['note']['id'], proof=proof)

    def adopt(self):
        value = startup.pending(self.root)
        self.assertFalse(value['note']['remove_old'])
        self.assertFalse(runner_startup.committed_program(self.root))
        window_preferences.change(self.old, {'draft.main':'last draft'})
        with startup.handoff(self.root, value['note']['id']) as locked:
            self.assertTrue(locked)
            profile.bind_program(self.root)
        note = self.confirm(self.root, value)
        self.assertEqual(note['state'], 'completed')
        self.assertFalse(note['app_retirement'])
        self.assertFalse(note['remove_old'])
        self.assertTrue(runner_startup.committed_program(self.root))
        self.assertEqual(snapshot(self.seed), self.packed)
        self.assertEqual((self.old/'tree/agent.py').read_bytes(), b'# authored')
        self.assertEqual((self.old/'unknown.dat').read_bytes(), b'not ours')
        self.assertEqual((self.data/'memory/groups/history').read_bytes(), b'only copy')
        self.assertFalse((self.old/self.ticket).exists())
        self.assertEqual([a.id for a in agents.roster(self.root)], ['main','dawn'])
        self.assertEqual(read(self.root/'agent-default.json'), {'id':'dawn'})
        self.assertEqual(window_preferences.storage(self.root), {'draft.main':'last draft'})
        peer = agents.find(self.root, 'dawn')
        self.assertTrue(peer.tree.is_dir())
        self.assertFalse(peer.tree.is_relative_to(self.old) or peer.tree.is_relative_to(self.root))
        self.assertEqual(read(self.root/self.ticket)['tree'], str(peer.tree))
        self.assertEqual((self.root/self.peer/'soul-seed.md').read_bytes(), b'Dawn')
        self.assertEqual((self.root/self.peer/'skills-seed/note.md').read_bytes(), b'Skill')
        return note

    def test_control_window_while_stopped_no_retirement_even_after_resume(self):
        put(self.latch, {'id':'keep-me'})
        with self.assertRaises(startup.Deferred), startup.handoff(self.root, automatic=True):pass
        self.assertTrue((self.old/self.ticket).is_file())
        note = self.adopt()
        self.assertEqual(read(self.latch), {'id':'keep-me'})
        self.assertTrue(note['startup_proof']['stopped'])
        self.latch.unlink()  # Explicit resume in this synthetic profile.
        self.assertIsNone(clean.start_retirement(self.root))
        with self.assertRaises(ValueError):clean.finish(self.old,self.root,note)
        window_preferences.change(self.root, {'draft.main':'new draft'})
        shutil.rmtree(self.seed)
        for version in ('3.10.0', '3.10.1'):
            fresh = release(self.home.parent/version/'Helene', runtime_target(), version)
            self.assertEqual(seed.prepare(fresh), self.root)
            self.assertIsNone(startup.pending(self.root))
            self.assertEqual(window_preferences.storage(self.root), {'draft.main':'new draft'})
            self.assertTrue((self.old/'unknown.dat').exists())

    def test_stopped_live_old_is_not_exited(self):
        put(self.latch, {'id':'stopped'})
        put(session_host.control_path(self.old), {'format':session_host.FORMAT,
            'program':str(self.old),'tree':str(self.data),'state':'owner-stopped'})
        with patch.object(session_host,'process_state',return_value='alive'), \
                self.assertRaisesRegex(RuntimeError,'Stop remains active'), startup.handoff(self.root):pass
        self.assertTrue((self.old/self.ticket).exists())
        self.assertTrue(owner_stop.stopped())

    def test_pending_old_update_and_changed_profile_cannot_be_adopted(self):
        cursor = updater.active_update(self.old)
        put(cursor, {'id':'interrupted'})
        with self.assertRaises(RuntimeError):startup.pending(self.root)
        cursor.unlink()
        put(self.data/'memory/.control/profile-identity.json', {'id':'other'})
        with self.assertRaisesRegex(ValueError,'identity changed'):startup.pending(self.root)
        self.assertFalse((self.root/'helene.json').exists())
        self.assertTrue((self.old/self.ticket).exists())

    def test_restart_after_handoff_does_not_duplicate_birth_or_replay_draft(self):
        value = startup.pending(self.root)
        with startup.handoff(self.root):profile.bind_program(self.root)
        window_preferences.change(self.root, {'draft.main':'new window'})
        with startup.handoff(self.root):profile.bind_program(self.root)
        self.confirm(self.root, value)
        self.assertEqual(window_preferences.storage(self.root), {'draft.main':'new window'})
        self.assertEqual(list(self.home.parent.rglob('kit-birth.json')), [self.root/self.ticket])

    def test_explicit_posix_connect_after_blank_setup_hands_off_the_whole_installation(self):
        from localharness import first_start, posix_first_start as posix
        from first_start_window import FirstStartWindow
        alternate = self.home.parent/'other-profile'
        alternate.mkdir()
        blank = alternate/'empty'
        places = posix.Places(blank)
        with patch.object(seed, '_profile', return_value=alternate):
            active = seed.prepare(self.seed)
            self.assertIsNone(seed.previous(active))
            put(active/'helene.json', {'tree':str(blank),'setup_complete':False})
            put(first_start.receipt(active), {'format':first_start.FORMAT,'state':'completed',
                  'data':str(blank),'completed_at':'2026-01-01T00:00:00+00:00'})
            put(self.latch, {'id':'stop'})
            window = SimpleNamespace(root=active,flow=posix,places=places,publish=lambda _:None)
            with patch('localharness.standalone_relay.ensure_configured', side_effect=AssertionError('Stop')):
                self.assertEqual(FirstStartWindow.invoke(window,'first_connect',{'path':str(self.data)}),{'connected':True})
            self.assertTrue(posix.ready(active,window.places))
            self.assertEqual(window.places.data,self.data)
            value = startup.pending(active)
            with startup.handoff(active):profile.bind_program(active)
            self.assertEqual(self.confirm(active,value)['state'],'completed')
            self.assertEqual(window_preferences.storage(active),{'draft.main':'before'})
            self.assertEqual([a.id for a in agents.roster(active)],['main','dawn'])
            self.assertTrue((active/self.ticket).exists())
            self.assertTrue((self.old/'unknown.dat').exists())

    def update(self):
        self.adopt()
        staging = program_state.staging(self.root, 'test', folder_switch=True)
        release(staging/'Helene', runtime_target(), '3.10.1')
        new = program_state.release_stage(self.root, staging, 'test')/'Helene'
        value = updater.prepare_install(self.root,new,folder_switch=True)
        args = SimpleNamespace(old=self.root,new=new,browser=False,job=None)
        window_preferences.change(self.root, {'draft.main':'closing draft'})
        self.assertEqual(seed.prepare(self.seed), self.root)
        return args,value

    def test_keep_edits_overlay_does_not_replace_private_generation_or_settings(self):
        import zipfile
        from localharness import authored_baseline, update_overlay, update_source
        self.adopt()
        active = (self.root/seed.MARKER).read_bytes()
        source = release(self.home.parent/'overlay'/'Helene',runtime_target(),'3.10.1')
        for root in (self.root,source):
            archive = root/'code-upstream.zip'
            with zipfile.ZipFile(archive,'x') as z:
                z.writestr('agent.py',(root/'tree/agent.py').read_bytes())
            put(root/'code-upstream.json', {'sha256':authored_baseline.digest(archive),
                'files':{'agent.py':{'mode':'100644','sha256':authored_baseline.digest(root/'tree/agent.py')}}})
            authored_baseline.seal(root)
        put(self.root/'tree/local.py',b'# local edit')
        update_source.select(self.root,source,'preserve',by='window')
        recovery = source.parent/'recovery'
        update_overlay.prepare(source,self.root,recovery)
        update_overlay.apply(source,self.root,recovery)
        self.assertEqual(read(self.root/'python-app.json')['version'],'3.10.1')
        self.assertEqual(seed.prepare(self.seed),self.root)
        self.assertEqual((self.root/seed.MARKER).read_bytes(),active)
        self.assertEqual((self.root/'tree/local.py').read_bytes(),b'# local edit')
        self.assertEqual(window_preferences.storage(self.root),{'draft.main':'last draft'})
        self.assertEqual(read(self.root/self.ticket)['state'],'prepared')

    def test_private_update_commit_precedes_old_directory_retirement(self):
        args,value = self.update()
        def launch(*a, **kw):
            self.confirm(args.new,value)
            self.assertEqual(seed.prepare(self.seed),self.root)  # acknowledgement alone is not a commit
            return SimpleNamespace(poll=lambda:None)
        def integrations(*a):
            self.assertEqual(seed.prepare(self.seed),args.new)
            self.assertTrue(self.root.is_dir())
            return {}
        with patch.object(lifecycle, 'stop'), patch.object(lifecycle, 'cleanup_installation',side_effect=integrations), \
                patch.object(clean.subprocess, 'Popen', side_effect=launch):
            self.assertEqual(clean.run(args,value,None,lambda:False),0)
        self.assertFalse(self.root.exists())
        self.assertEqual(seed.prepare(self.seed),args.new)
        self.assertEqual(window_preferences.storage(args.new),{'draft.main':'closing draft'})
        self.assertEqual(read(args.new/self.ticket)['state'],'prepared')
        self.assertEqual((self.data/'memory/groups/history').read_bytes(),b'only copy')
        self.assertTrue((self.old/'unknown.dat').exists())

    def test_failed_private_update_keeps_old_pointer_and_returns_spent_ticket(self):
        args,value = self.update()
        def fail(*a, **kw):
            put(args.new/self.ticket,dict(read(args.new/self.ticket),state='complete'))
            return SimpleNamespace(poll=lambda:1)
        with patch.object(lifecycle,'stop'), patch.object(clean.subprocess,'Popen',side_effect=fail), \
                self.assertRaisesRegex(RuntimeError, 'failed'):
            clean.run(args,value,None,lambda:False)
        self.assertEqual(seed.prepare(self.seed),self.root)
        self.assertEqual(read(self.root/self.ticket)['state'],'complete')
        self.assertFalse((args.new/self.ticket).exists())
        self.assertEqual(window_preferences.storage(self.root),{'draft.main':'closing draft'})
        self.assertEqual(read(args.new/'python-migration.json')['state'],'failed_before_retirement')

    def test_publication_failure_is_not_a_commit_and_retry_never_relaunches(self):
        from localharness import update_progress
        args,value = self.update()
        def launch(*a, **kw):
            self.confirm(args.new,value)
            return SimpleNamespace(poll=lambda:None)
        with patch.object(lifecycle,'stop'), patch.object(clean.subprocess,'Popen',side_effect=launch), \
                patch.object(seed,'_publish',side_effect=OSError('disk full')), self.assertRaises(OSError):
            clean.run(args,value,None,lambda:False)
        self.assertEqual(seed.prepare(self.seed), self.root)
        note=read(args.new/'python-migration.json')
        self.assertNotIn('cleanup_committed',note)
        self.assertEqual(note['state'],'new_app_started')
        self.assertEqual(update_progress.status(args.new)['effect'],'unconfirmed')
        with patch.object(clean.subprocess,'Popen',side_effect=AssertionError('duplicate startup')):
            self.assertEqual(clean.run(args,read(updater.prepared_install_path(args.new)),None,lambda:False),0)
        self.assertEqual(seed.prepare(self.seed),args.new)
        self.assertFalse(self.root.exists())


if __name__ == '__main__':unittest.main()
