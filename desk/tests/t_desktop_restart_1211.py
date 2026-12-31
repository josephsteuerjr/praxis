"""Restart the requested owner, preserving Stop and using a windowed Windows entry."""
import ctypes,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
DESK=Path(__file__).resolve().parents[1];sys.path.insert(0,str(DESK))
import python_app,python_tray
from localharness.python_platform import desktop_argv


class Restart(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'win32', 'Windows CRT')
    def test_reentry_delivers_downloads_path_as_one_argument(self):
        import json, subprocess, time
        with tempfile.TemporaryDirectory(prefix='Helene 4.0.0 ') as tmp:
            root = Path(tmp)/'Helene'
            script = root/'app/python_app.py'
            script.parent.mkdir(parents=True)
            script.write_text('import sys, json, pathlib\n'
                              'p=pathlib.Path(__file__).with_suffix(".tmp")\n'
                              'p.write_text(json.dumps(sys.argv)); p.rename(p.with_suffix(".json"))\n')
            args = ['--root', str(root), '--agent', 'peer']
            # Use this interpreter, not an installed app. _wexecv can report
            # success before the replacement has even opened the script.
            code = ('import sys; sys.path.insert(0,sys.argv[1]); '
                    'from localharness import python_platform as p; original=p.desktop_argv; '
                    'p.desktop_argv=lambda r,a: [sys.executable,*original(r,a)[1:]]; '
                    'import python_app; python_app.exec_desktop(sys.argv[2],sys.argv[3:])')
            subprocess.run([sys.executable,'-B','-c',code,str(DESK),str(root),*args], check=True, timeout=15)
            result = script.with_suffix('.json')
            deadline = time.monotonic()+10
            while not result.exists() and time.monotonic()<deadline:time.sleep(.02)
            self.assertEqual(json.loads(result.read_bytes()), [str(script), *args])

    def test_windows_gui_reentry_never_uses_console_interpreter(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(sys,'platform','win32'):
            root=Path(tmp)
            command=desktop_argv(root,['--root',str(root),'--launch-intent','manual'])
            self.assertEqual(Path(command[0]),root/'runtime/pythonw.exe')
            self.assertEqual(command[2:],['--root',str(root),'--launch-intent','manual'])

    def test_window_reconnect_detaches_but_full_restart_closes_the_session_without_owner_exit(self):
        for full in (False,True):
            with self.subTest(full=full),tempfile.TemporaryDirectory() as tmp:
                app=python_app.Application(Path(tmp),Path(tmp))
                host=Mock();app.host=host
                app.invoke('restart_self',{'full':full})
                app.invoke('python_window',{'action':'exit'})
                self.assertTrue(app.relaunch)
                app.close()
                if full:host.shutdown.assert_called_once_with(owner_exit=False)
                else:host.close.assert_called_once_with();host.shutdown.assert_not_called()

    def test_tray_restores_minimized_placement_then_foreground_without_sticky_topmost(self):
        for state in ('Minimized','Normal','Maximized'):
            with self.subTest(state=state):
                api=SimpleNamespace(ShowWindow=Mock(),SetForegroundWindow=Mock(return_value=1))
                native=Mock();native.Handle.ToInt64.return_value=1234;native.WindowState.ToString.return_value=state
                with patch.object(ctypes,'WinDLL',return_value=api,create=True):
                    self.assertTrue(python_tray.restore_window(native))
                native.Show.assert_called_once();native.BringToFront.assert_called_once();native.Activate.assert_called_once()
                api.SetForegroundWindow.assert_called_once_with(1234)
                if state=='Minimized':api.ShowWindow.assert_called_once_with(1234,9)
                else:api.ShowWindow.assert_not_called()
                self.assertNotIn('TopMost',native.__dict__)

if __name__=='__main__':unittest.main()
