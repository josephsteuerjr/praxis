"""Real shell links, with all shell folders replaced by private fixtures."""
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from localharness import windows_shortcuts as links


@unittest.skipUnless(os.name=='nt','Windows shell links')
class DesktopUpdateLinks(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.old=root/"Элен owner's 4.0.3"
        self.new=root/'Hélène 4.0.4'
        self.other=root/(self.old.name+'-other')
        for folder in (self.old,self.new,self.other):
            (folder/'app/resources').mkdir(parents=True)
            (folder/'helene.exe').touch()
            (folder/'app/resources/python-app.ico').touch()
        self.desktop=root/'Redirected Desk'
        self.menu=root/'Programs'
        self.startup=self.menu/'Startup'
        self.common=root/'Public Desktop'
        self.desktop.mkdir();self.menu.mkdir()
        self.folders=self.enterContext(patch.object(links,'_update_folders',
                                       return_value=(self.desktop,self.menu,self.startup)))

    def run_update(self):return links.after_update(self.old,self.new)

    def binding(self,path):
        with links._loaded(path) as (link,_):return links._binding(link,icon=True)

    def test_existing_custom_links_preserve_launch_and_shell_properties(self):
        manual=self.desktop/'Мой Джарвис.LNK'
        stop=self.menu/'Мои программы/Stop!.lnk'
        app=self.desktop/'Helene (2).lnk'
        external=self.desktop/'窗口.lnk'
        args='--agent "Личный проект" --browser'
        links.write(manual,self.old/'helene.exe','',args,self.other/'helene.exe')
        links.write(stop,self.old/'helene.exe',self.old,'--panic --notify',self.old/'helene.exe')
        links.write(app,self.old/'helene.exe',self.old/'app','',self.old/'app/resources/python-app.ico')
        links.write(external,self.old/'helene.exe',self.other)
        with links._loaded(stop) as (link,persist):
            links._check(links._method(link,7,w.LPCWSTR)(link,'My own description'),'describe')
            links._check(links._method(link,15,c.c_int)(link,3),'maximize')
            links._check(links._method(link,17,w.LPCWSTR,c.c_int)(link,str(self.old/'helene.exe'),-5),'icon')
            links._check(links._method(persist,6,w.LPCWSTR,w.BOOL)(persist,str(stop),True),'save')
        expected=[manual,stop,app,external]
        self.assertCountEqual(self.run_update(),list(map(str,expected)))
        for path in expected:self.assertEqual(links.read(path)['target'],str(self.new/'helene.exe'))
        self.assertEqual(self.binding(manual),dict(target=str(self.new/'helene.exe'),cwd='',arguments=args,
                                                   icon=str(self.other/'helene.exe'),index=0))
        self.assertEqual(self.binding(stop),dict(target=str(self.new/'helene.exe'),cwd=str(self.new),
                            arguments='--panic --notify',icon=str(self.new/'helene.exe'),index=-5))
        with links._loaded(stop) as (link,_):
            description=c.create_unicode_buffer(256);show=c.c_int()
            links._check(links._method(link,6,w.LPWSTR,c.c_int)(link,description,len(description)),'description')
            links._check(links._method(link,14,c.POINTER(c.c_int))(link,c.byref(show)),'show')
            self.assertEqual((description.value,show.value),('My own description',3))
        self.assertEqual(self.binding(app)['icon'],str(self.new/'app/resources/python-app.ico'))
        self.assertEqual(self.binding(app)['cwd'],str(self.new/'app'))
        self.assertEqual(self.binding(external)['cwd'],str(self.other))
        self.assertEqual(self.binding(external)['icon'],'')
        saved=[p.read_bytes() for p in expected]
        self.assertEqual(self.run_update(),[])
        self.assertEqual([p.read_bytes() for p in expected],saved)

    def test_no_creation_and_no_changes_to_unrelated_or_login_links(self):
        self.assertEqual(self.run_update(),[])
        self.assertFalse(self.startup.exists())
        self.assertFalse(list(self.desktop.iterdir()))
        items=[(self.desktop/'Helene.lnk',self.other/'helene.exe'),
               (self.desktop/'Missing.lnk',self.other/'absent.exe'),
               (self.desktop/'Namespace.lnk',''),
               (self.desktop/'Documents/Papers.lnk',self.old/'helene.exe'),
               (self.startup/'Helene.lnk',self.new/'helene.exe'),
               (self.common/'Helene.lnk',self.old/'helene.exe')]
        for path,target in items:links.write(path,target,self.other)
        before={p:p.read_bytes() for p,_ in items}
        self.assertEqual(self.run_update(),[])
        self.assertEqual({p:p.read_bytes() for p,_ in items},before)

    def test_unreadable_link_blocks_retirement_not_env_target_migration(self):
        broken=self.desktop/'Broken.lnk';broken.write_bytes(b'bad link')
        env_link=self.menu/'My program.lnk'
        with patch.dict(os.environ,TEST_HELENE_404_ROOT=str(self.old)):
            links.write(env_link,r'%TEST_HELENE_404_ROOT%\helene.exe',r'%TEST_HELENE_404_ROOT%')
            changed=[]
            with self.assertRaises(OSError):links.after_update(self.old,self.new,changed=changed)
            self.assertEqual(changed,[str(env_link)])
            self.assertEqual(links.read(env_link),dict(target=str(self.new/'helene.exe'),
                                                       cwd=str(self.new),arguments=''))
        self.assertEqual(broken.read_bytes(),b'bad link')

    def test_login_links_veto_retirement_without_changing_the_preference(self):
        ready=self.desktop/'Manual.lnk'
        redirected=self.menu.parent/'Login'
        for folder,name in ((self.startup,'Мой Джарвис.lnk'),(self.startup,'Helene.lnk'),
                            (redirected,'Redirected.lnk'),(self.menu/'Custom login','Nested.lnk')):
            with self.subTest(name=name):
                self.folders.return_value=(self.desktop,self.menu,folder)
                path=folder/name
                links.write(path,self.old/'helene.exe',self.old,'--browser')
                links.write(ready,self.old/'helene.exe',self.old)
                before=path.read_bytes();changed=[]
                with self.assertRaisesRegex(ValueError,'startup_link'):
                    links.after_update(self.old,self.new,changed=changed)
                self.assertEqual(changed,[str(ready)])
                self.assertEqual(path.read_bytes(),before)
                path.unlink()
                self.assertEqual(self.run_update(),[])

    def test_unavailable_known_folders_do_not_hide_other_successes(self):
        for index in (0,1):
            for unavailable in (None,self.menu.parent/'Offline'):
                with self.subTest(index=index,unavailable=unavailable):
                    folders=[self.desktop,self.menu,self.startup];folders[index]=unavailable
                    self.folders.return_value=folders
                    ready=folders[1-index]/'Manual.lnk'
                    links.write(ready,self.old/'helene.exe',self.old)
                    changed=[]
                    with self.assertRaises((ValueError,FileNotFoundError)):
                        links.after_update(self.old,self.new,changed=changed)
                    self.assertEqual(changed,[str(ready)])
                    self.assertEqual(links.read(ready)['target'],str(self.new/'helene.exe'))

    def test_named_streams_survive_replacement(self):
        path=self.desktop/'Manual.lnk'
        links.write(path,self.old/'helene.exe',self.old)
        streams={'notes':b'owner notes','Zone.Identifier':b'[ZoneTransfer]\r\nZoneId=3\r\n'}
        for name,content in streams.items():Path(str(path)+':'+name).write_bytes(content)
        changed=[]
        self.assertIs(links.after_update(self.old,self.new,changed=changed),changed)
        self.assertEqual(changed,[str(path)])
        self.assertEqual(links.read(path)['target'],str(self.new/'helene.exe'))
        for name,content in streams.items():self.assertEqual(Path(str(path)+':'+name).read_bytes(),content)
        self.assertEqual(list(self.desktop.iterdir()),[path])

    def test_do_not_traverse_a_program_group_junction(self):
        from localharness.windows_paths import _tool_junction
        path=self.common/'Foreign.lnk'
        links.write(path,self.old/'helene.exe',self.old)
        alias=self.menu/'External'
        _tool_junction(alias,self.common)
        self.addCleanup(alias.rmdir)
        before=path.read_bytes()
        self.assertEqual(self.run_update(),[])
        self.assertEqual(path.read_bytes(),before)

    def test_dependencies_block_retirement_but_other_links_still_move(self):
        original=self.desktop/'Other.lnk'
        ready=self.menu/'Good.lnk'
        for target,args,icon in [(self.old/'helene.exe',f'--root="{self.old}"',None),
                                 (self.old/'helene.exe','',self.old/'unavailable.ico'),
                                 (self.old/'different.exe','',None)]:
            with self.subTest(target=target,args=args,icon=icon):
                links.write(original,target,self.old,args,icon)
                links.write(ready,self.old/'helene.exe',self.old)
                before=original.read_bytes()
                with self.assertRaises(ValueError):self.run_update()
                self.assertEqual(original.read_bytes(),before)
                self.assertEqual(links.read(ready)['target'],str(self.new/'helene.exe'))
        original.unlink()
        self.assertEqual(self.run_update(),[])

    def test_failed_publish_or_readback_does_not_destroy_original(self):
        path=self.desktop/'Manual.lnk'
        links.write(path,self.old/'helene.exe',self.old)
        original=path.read_bytes()
        # An ordinary reader denies FILE_SHARE_DELETE to ReplaceFileW.
        with path.open('rb'),self.assertRaises(OSError):
            self.run_update()
        self.assertEqual(path.read_bytes(),original)
        with patch.object(links,'_verify',side_effect=RuntimeError('mismatch')),self.assertRaises(RuntimeError):
            self.run_update()
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(list(self.desktop.iterdir()),[path])

    def test_changed_binding_between_save_and_publish_is_not_overwritten(self):
        path=self.desktop/'Manual.lnk'
        links.write(path,self.old/'helene.exe',self.old)
        verify=links._verify
        def changed(file,expected):
            verify(file,expected)
            if file!=path:links.write(path,self.other/'helene.exe',self.other)
        with patch.object(links,'_verify',side_effect=changed),self.assertRaises(RuntimeError):
            self.run_update()
        self.assertEqual(links.read(path)['target'],str(self.other/'helene.exe'))
        self.assertEqual(list(self.desktop.iterdir()),[path])


if __name__=='__main__':unittest.main()
