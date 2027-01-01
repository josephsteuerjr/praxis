"""Exercise the v1 handoff with an actual Shell link, but no real profile or UI."""
import hashlib
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parent))
import t_desktop_update400 as donor
from localharness import migration_windows, portable_update, windows_shortcuts
from localharness.package_notice import read, write


@unittest.skipUnless(os.name == 'nt', 'Windows desktop handoff')
class Cutover(unittest.TestCase):
    def setUp(self):
        f = self.f = donor.DesktopUpdates('runTest')
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.old = f.downloads/'Helene'
        self.args = f.prepare(f.fixture('clean'),'clean')
        self.old = f.old
        self.new = self.args.new
        (self.old/'tree/author.py').unlink()
        self.pin = hashlib.sha256((self.old/'python-package-files.json').read_bytes()).hexdigest()
        self.enterContext(patch.dict(portable_update.WINDOWS_INVENTORIES, {'4.0.0':self.pin}))
        self.link = f.base/'Desktop/Мой запуск.lnk'
        (f.base/'Programs/Startup').mkdir(parents=True)
        self.enterContext(patch.object(windows_shortcuts,'_update_folders',
            return_value=(self.link.parent,f.base/'Programs',f.base/'Programs/Startup')))
        windows_shortcuts.write(self.link,self.old/'helene.exe',self.old)
        self.original = self.link.read_bytes()
        write(self.args.job,dict(read(self.args.job),helper={'pid':os.getpid()},confirmed_by='window'))

    def launch(self, argv, **kwargs):
        self.assertTrue(self.old.is_dir())
        self.assertEqual(self.original,self.link.read_bytes())
        return self.f.launched(argv,**kwargs)

    def perform(self, launch=None):
        with patch.object(portable_update.subprocess,'Popen',side_effect=launch or self.launch):
            self.assertEqual(donor.helper.perform(self.args),0)
        result = donor.jobs.status(self.f.data)['result']
        note = read(donor.program_state.operation_root(self.new)/'python-migration.json')
        self.assertEqual(result['retirement'],note['retirement'])
        self.assertEqual(result['old_folder_removed'],not self.old.exists())
        self.assertEqual((self.f.data/'private').read_bytes(),b'owner memory')
        return result

    def test_confirm_then_retarget_then_remove_only_exact_package(self):
        sibling = self.old.with_name('Helene 3.9.0')
        sibling.mkdir()
        result = self.perform()
        self.assertTrue(result['old_folder_removed'],result)
        self.assertTrue(sibling.exists())
        self.assertEqual(result['shortcuts_updated'],1)
        self.assertEqual(windows_shortcuts.read(self.link),dict(target=str(self.new/'helene.exe'),cwd=str(self.new),arguments=''))

    def test_no_proof_no_shell_change(self):
        with self.assertRaises(OSError):self.perform(OSError('failed startup'))
        self.assertEqual(self.link.read_bytes(),self.original)
        self.assertTrue((self.old/'helene.exe').exists())

    def test_stopped_window_is_not_a_successful_launch(self):
        from localharness import app_migration, owner_stop, login_migration
        def stopped_window(argv,**kwargs):
            with patch.object(owner_stop,'stopped',return_value=True):
                app_migration.confirm_started(self.new,argv[argv.index('--migration')+1],
                    proof={'stopped':True,'root':str(self.new)})
        self.assertFalse(self.perform(stopped_window)['old_folder_removed'])
        login_migration.commit.assert_not_called()
        self.assertEqual(self.link.read_bytes(),self.original)

    def test_edited_source_stays_but_link_moves(self):
        source=self.old/'tree/agent.py'
        source.write_bytes(b'local edits')
        self.assertFalse(self.perform()['old_folder_removed'])
        self.assertEqual(source.read_bytes(),b'local edits')
        self.assertEqual(windows_shortcuts.read(self.link)['target'],str(self.new/'helene.exe'))

    def test_local_inventory_cannot_bless_new_files(self):
        extra=self.old/'notes.txt';extra.write_bytes(b'important')
        manifest=self.old/'python-package-files.json'
        value=read(manifest);value['files'][extra.name]=hashlib.sha256(extra.read_bytes()).hexdigest()
        write(manifest,value)
        self.assertFalse(self.perform()['old_folder_removed'])
        self.assertEqual(extra.read_bytes(),b'important')

    def test_shortcut_error_retains_package_after_commit(self):
        with patch.object(windows_shortcuts,'after_update',side_effect=PermissionError('locked link')):
            result=self.perform()
        self.assertEqual(result['effect'],'committed')
        self.assertEqual(result['cleanup_errors'],['locked link'])
        self.assertTrue((self.old/'helene.exe').is_file())

    def test_changed_program_during_launch_is_not_its_predecessor(self):
        def swap(argv,**kwargs):
            process=self.launch(argv,**kwargs)
            self.old.rename(self.old.with_name('moved'))
            self.f.package(self.old,'4.0.0')
            return process
        self.assertFalse(self.perform(swap)['old_folder_removed'])
        self.assertEqual(self.link.read_bytes(),self.original)

    def test_broken_new_launcher_cannot_retire_old(self):
        from localharness import app_migration, login_migration
        def direct_python_window(argv,**kwargs):
            proof=dict(tree=str(self.f.data),code=str(self.new/'tree'),channel_pid=22,runner_pid=23)
            app_migration.confirm_started(self.new,argv[argv.index('--migration')+1],proof=proof)
        (self.new/'helene.exe').write_bytes(b'broken')
        result=self.perform(direct_python_window)
        self.assertFalse(result['old_folder_removed'])
        self.assertIn('Windows launcher differs',result['cleanup_errors'][0])
        login_migration.commit.assert_not_called()
        self.assertEqual(self.link.read_bytes(),self.original)

    def test_partial_shell_success_retained_in_job(self):
        other=self.link.parent/'Other.lnk'
        windows_shortcuts.write(other,self.old/'helene.exe',self.old,'--root="'+str(self.old)+'"')
        result=self.perform()
        self.assertFalse(result['old_folder_removed'])
        self.assertEqual(result['shortcuts_updated'],1)
        self.assertEqual(windows_shortcuts.read(other)['target'],str(self.old/'helene.exe'))
        self.assertEqual(windows_shortcuts.read(self.link)['target'],str(self.new/'helene.exe'))

    def test_process_uses_sibling_with_space_not_old_program(self):
        program=self.new/'runtime/pythonw.exe'
        row={'ExecutablePath':str(program),'Arguments':[str(program),'--root',str(self.new)]}
        self.assertFalse(migration_windows._references_program(row,self.old))
        for arg in (str(self.old), str(self.old/'tree/agent.py'), '--root='+str(self.old)):
            self.assertTrue(migration_windows._references_program(dict(row,Arguments=[arg]),self.old))


if __name__=='__main__':unittest.main()
