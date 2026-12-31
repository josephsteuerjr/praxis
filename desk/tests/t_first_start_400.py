"""Both first-start flows on one disposable home. No guest program runs."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from localharness import (boot, desktop_layout, first_start as win, posix_first_start as posix,
                          portable_start, portable_profile, session_host, python_platform)
import windows_start


def put(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(value if isinstance(value,bytes) else json.dumps(value).encode())


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob('*')}


class DesktopSetup(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.base=Path(temp.name).resolve(); user=self.base/'User — 人'
        self.home=user/'Helene';self.folder=self.home/'desktop';self.folder.mkdir(parents=True)
        self.config=self.folder/'helene.json';self.data=self.home/'data'
        self.places=win.Places(user,(),(),user/'Downloads')
        self.program=self.extract('A');self.stock=snapshot(self.program)
        self.values=dict(name='É',owner='Test',provider='openai',model='fixture',key='test-only',
                         lang='en',frame_language='fr',soul=dict(kind='text',text='{{agent}} / {{owner}}'))
        for p in (patch.dict(os.environ,HOME=str(user),USERPROFILE=str(user),APPDATA=str(user/'Roaming'),
                             LOCALAPPDATA=str(user/'Local')),patch.object(win.Places,'current',return_value=self.places),
                  patch.object(desktop_layout,'home',return_value=self.home),
                  patch.object(boot,'seed_git',return_value=False),patch.object(boot,'arm_git'),
                  patch.object(boot,'_import_self_model',return_value=None),
                  patch.object(win,'legacy_plan',side_effect=AssertionError('legacy sweep')),
                  patch('localharness.clean_update.prepare',side_effect=AssertionError('legacy update')),
                  patch('localharness.standalone_relay.install',side_effect=AssertionError('no network'))):
            p.start();self.addCleanup(p.stop)
        self.addCleanup(boot.release_tree)

    def extract(self, name):
        program=self.base/name/'Helene'
        put(program/'python-app.json',dict(format='helene-python-app.v1',delivery='portable',
            desktop_profile=desktop_layout.FORMAT,target=python_platform.runtime_target(),version='4.0.0'))
        for file in ('runtime/python.exe','runtime/bin/python3','app/windows_start.py','app/first_start_window.py',
                     'app/python_app.py','app/deskapp.py','app/resources/first-start.html','tree/agent.py','tree/llm.py'):
            put(program/file,b'LLM_ENDPOINTS_API=1\n')
        return program

    def assert_paths(self, program, tree):
        value=win.load(self.config)
        self.assertEqual(value['tree'],str(tree))
        self.assertEqual(value,portable_profile.rebase_program(value,program))
        self.assertTrue(win.receipt(program).is_relative_to(self.folder))
        self.assertTrue(win.ready(program));self.assertTrue(posix.ready(program))
        self.assertEqual(snapshot(program),self.stock)

    def fresh(self,flow):
        self.assertEqual(posix.Places.current(self.program).data,self.data)
        self.assertFalse(flow.prepare(self.program)['agent'])
        self.assert_paths(self.program,self.data)
        portable_profile.bind_program(self.program)  # a second launch before Create
        flow.create_agent(self.program,self.values)
        portable_start.initialize(self.program)
        self.assertTrue(win.load(self.folder/'kit-birth.json')['creation']['published'])
        self.assertEqual((self.data/'soul/SOUL.md').read_text(encoding='utf-8'),'É / Test')
        self.assertEqual(win.load(self.config)['lang'],'en')
        self.assertEqual(win.load(self.config)['agent']['frame_language'],'fr')
        self.assert_paths(self.program,self.data)
        with self.assertRaises(ValueError):flow.create_agent(self.program,self.values)
        identity=win.load(self.data/'memory/.control/profile-identity.json')
        new=self.extract('B');shutil.rmtree(self.program)
        portable_profile.bind_program(new)
        self.assertFalse(flow.handover(new));self.assertTrue(flow.prepare(new)['agent'])
        self.assertEqual(identity,win.load(self.data/'memory/.control/profile-identity.json'))
        self.assert_paths(new,self.data)

    def test_windows_birth_and_switch(self):self.fresh(win)
    def test_posix_birth_and_switch(self):self.fresh(posix)

    def test_interrupted_publication_cannot_open_an_incomplete_agent(self):
        win.prepare(self.program);write=win._write
        def fail(path,*args,**kwargs):
            if path==self.config:raise OSError('fixture power cut')
            return write(path,*args,**kwargs)
        with patch.object(win,'_write',side_effect=fail),self.assertRaises(OSError):
            win.create_agent(self.program,self.values)
        portable_profile.bind_program(self.program)
        self.assertFalse(win.configured(self.program,self.places))
        self.assertTrue(win.create_agent(self.program,self.values)['created'])
        self.assertTrue(win.configured(self.program,self.places))

    def test_legacy_posix_and_brain_survive_without_old_program(self):
        put(self.home/'memory/llm.json',dict(roles=dict(voice=dict(model='retained',framework='openai')),
            frameworks=dict(openai=dict(api_key='dummy'))))
        put(self.home/'memory/.state/queue.json',dict(queued=[1]))
        put(self.home/'memory/.control/desktop-session.json',dict(program=str(self.base/'gone')))
        with patch.object(session_host,'process_state',return_value='absent'):
            self.assertTrue(posix.prepare(self.program)['agent'])
        self.assert_paths(self.program,self.home)
        self.assertEqual(win.load(self.config)['model']['model'],'retained')
        self.assertEqual(win.load(self.home/'memory/.state/queue.json'),dict(queued=[1]))

    def test_return_and_carry_override_old_receipt_and_suppress_windows_wizard(self):
        win.prepare(self.program)
        for suffix in ('returns/x/roots/data','imports/z/data'):
            tree=self.folder/suffix
            put(tree/'memory/.control/profile-identity.json',dict(id='retained',agent_name='Known'))
            put(self.config,dict(tree=str(tree),setup_complete=True,model=dict(model='kept')))
            with patch.object(windows_start,'ordinary',return_value=9),patch('first_start_window.main',side_effect=AssertionError('wizard')):
                self.assertEqual(windows_start.main(['--root',str(self.program)],places=self.places),9)
                self.assertEqual(os.environ['HELENE_USER_DATA'],str(self.data))
            self.assertEqual(posix.Places.current(self.program).data,tree)
            self.assertTrue(posix.prepared(self.program,posix.Places(tree)))
            self.assertEqual(win.load(win.receipt(self.program))['data'],str(self.data))
            self.assert_paths(self.program,tree)

    def test_imported_remote_config_without_first_start_receipt_needs_no_wizard(self):
        put(self.config,dict(tree=str(self.data),mode='remote',setup_complete=True))
        with patch.object(windows_start,'ordinary',return_value=9),patch('first_start_window.main',side_effect=AssertionError('wizard')):
            self.assertEqual(windows_start.main(['--root',str(self.program)],places=self.places),9)
        self.assert_paths(self.program,self.data)

    def test_desktop_setup_refuses_legacy_migration_before_job_ui_or_install(self):
        import helene_setup,python_migration_window,python_app,python_migrate
        from localharness import migration_job,windows_installation
        target=self.base/'legacy-target'
        args=['--root',str(self.program)]
        calls=(lambda:helene_setup.main(args),lambda:python_migration_window.main(args),
               lambda:python_app._main(args+['--migration-wizard']),
               lambda:python_migrate.fresh(self.program,target,self.data),
               lambda:migration_job.admit(self.program,target,data=self.data,fresh=True),
               lambda:windows_installation.run(self.program,target,old=self.base/'old',data=self.data))
        with patch('localharness.linux_desktop.configure'),patch('localharness.bootstrap_ready.attach'), \
             patch('localharness.owner_stop.stopped',side_effect=AssertionError('before admission')):
            for call in calls:
                with self.subTest(call=call),self.assertRaises(ValueError):call()
        self.assertFalse(target.exists());self.assertFalse(self.data.exists())
        self.assertEqual(snapshot(self.program),self.stock)

    def test_direct_python_window_stays_on_first_start_instead_of_old_installer(self):
        import python_app
        with patch('localharness.linux_desktop.configure'),patch('localharness.bootstrap_ready.attach'), \
             patch('first_start_window.main',return_value=9) as wizard, \
             patch('helene_setup.main',side_effect=AssertionError('legacy setup')):
            self.assertEqual(python_app._main(['--root',str(self.program)]),9)
            self.assertEqual(wizard.call_args.kwargs['places'].data,self.data)
        self.assertFalse(self.config.exists());self.assertEqual(snapshot(self.program),self.stock)

    def test_explicit_posix_connect_never_leaves_profile_or_crosses_into_roster(self):
        posix.prepare(self.program);before=self.config.read_bytes()
        for tree in (self.base/'outside',self.home/'agents/other/data',self.folder/'agents/other'):
            put(tree/'soul/SOUL.md',b'existing')
            with self.assertRaises(ValueError):posix.connect(self.program,str(tree))
            self.assertEqual(self.config.read_bytes(),before)

    def test_explicit_posix_connect_saved_profile(self):
        posix.prepare(self.program)
        other=self.home/'saved'
        put(other/'memory/.state/helene-profile.json',dict(setup_complete=True,model=dict(model='fixture')))
        put(other/'soul/SOUL.md',b'keep')
        current=posix.connect(self.program,str(other))
        self.assertTrue(posix.configured(self.program,current))
        self.assert_paths(self.program,other)

    def test_no_recovery_while_the_old_owner_is_alive(self):
        put(self.data/'memory/.control/desktop-session.json',dict(program=str(self.base/'previous')))
        with patch.object(session_host,'process_state',return_value='alive'),self.assertRaises(RuntimeError):
            win.prepare(self.program)
        self.assertFalse(self.config.exists());self.assertEqual(snapshot(self.program),self.stock)

    def test_only_retired_private_shortcuts_are_retargeted_once(self):
        from localharness import windows_shortcuts, python_windows, migration_windows, legacy_desktop, login_migration
        desk, menu = self.base/'Desktop', self.base/'Menu'
        slot = legacy_desktop._slot(self.program,self.home.parent/'.praxis-desktop')
        old = slot/'program'
        put(self.program/'helene.exe',b'fixture')
        receipt = self.folder/legacy_desktop.RECORD/'receipt.json'
        links = {desk/'Helene.lnk':(self.base/'foreign',''),desk/'Helene (2).lnk':(old,''),
                 menu/'Helene/Stop Helene.lnk':(old,'--panic --notify'),menu/'Helene/Helene.lnk':(old,'--extra')}
        for path in links:put(path,b'fake shortcut')
        def fake(path):
            target, args = links[path]
            return dict(target=str(target/'helene.exe'),cwd=str(target),arguments=args)
        with patch.object(migration_windows,'shortcut_folders',return_value=[desk,menu]), \
             patch.object(python_windows,'shortcut_binding',side_effect=fake), \
             patch.object(python_windows,'shortcut') as write,patch.object(login_migration,'capture') as capture:
            windows_shortcuts.after_import(self.program)
            capture.assert_not_called();write.assert_not_called()
            put(receipt,dict(format=legacy_desktop.FORMAT,slot=slot.name,program='program',visible=str(self.program)))
            windows_shortcuts.after_import(self.program)
            windows_shortcuts.after_import(self.program)
            capture.assert_called_once_with(self.program,[old])
            self.assertEqual(write.call_count,2)
            for name in (desk/'Helene (2).lnk',menu/'Helene/Stop Helene.lnk'):
                write.assert_any_call(name,self.program/'helene.exe',self.program,links[name][1])


if __name__=='__main__':unittest.main()
