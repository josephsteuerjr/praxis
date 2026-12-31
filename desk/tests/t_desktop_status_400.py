"""Exercise the pre-session presenters without creating any actual windows."""
from contextlib import nullcontext
import ctypes
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import desktop_status as status, ui_language


class DesktopStatus(unittest.TestCase):
    def test_system_captions_without_opening_a_profile(self):
        with patch.object(ui_language, '_settings', side_effect=AssertionError('profile read')), \
             patch.object(status, '_windows', return_value=nullcontext()) as backend, \
             patch.object(sys, 'platform', 'win32'):
            for tag, language in [('zh-Hans', 'zh'), ('fr-CA', 'fr'), ('ru', 'ru'), ('de', 'en')]:
                with patch.object(ui_language, 'system_tags', return_value=(tag,)):
                    for phase in ('downloads', 'profile'):
                        with status.show(phase):
                            catalog = ui_language._catalog(language)
                            backend.assert_called_with(catalog['native.desktop.' + phase],
                                                       catalog['native.desktop.automatic'])
        with self.assertRaises(ValueError), status.show('unknown'):
            self.fail('unexpected phase')

    def test_windows_125_percent_hidden_first_show_and_cleanup(self):
        user, gdi, common = MagicMock(), MagicMock(), MagicMock()
        user.GetDpiForSystem.return_value = 120
        user.GetSystemMetrics.side_effect = [1536, 794]
        user.CreateWindowExW.side_effect = [100, 101, 102, 103]
        user.IsWindowVisible.side_effect = [False, True]
        user.PeekMessageW.return_value = False
        gdi.CreateFontW.side_effect = [10, 11]

        def client(handle, rect):
            rect._obj.right, rect._obj.bottom = 640, 172
            return True

        user.GetClientRect.side_effect = client
        with patch.object(ctypes, 'WinDLL', create=True, side_effect=[user, gdi, common]), \
             patch.object(sys, 'platform', 'win32'), \
             patch.object(ui_language, 'system_tags', return_value=('fr',)), \
             self.assertRaisesRegex(RuntimeError, 'copy failed'):
            with status.show('downloads'):
                forms = [c.args for c in user.CreateWindowExW.call_args_list]
                self.assertEqual(forms[0][2], 'Hélène — Update')
                self.assertEqual(forms[0][4:8], (443, 289, 650, 215))
                self.assertEqual([row[2] for row in forms[1:3]], list(status._captions('downloads')))
                self.assertEqual(forms[3][1], 'msctls_progress32')
                self.assertEqual(user.ShowWindow.call_args_list, [call(100, 4), call(100, 4)])
                user.DestroyWindow.assert_not_called()
                raise RuntimeError('copy failed')
        user.DestroyWindow.assert_called_once_with(100)
        self.assertEqual(gdi.DeleteObject.call_args_list, [call(10), call(11)])
        self.assertFalse(any(t.name == 'desktop-preparation' for t in threading.enumerate()))

    def test_posix_bundled_interpreter_and_eof_on_success_or_interruption(self):
        for platform in ('linux', 'darwin'):
            with patch.object(sys, 'platform', platform), \
                 patch.dict(os.environ, {'DISPLAY': ':mock'}), \
                 patch.object(ui_language, 'system_tags', return_value=('en',)), \
                 patch.object(status.subprocess, 'Popen') as launch, \
                 patch.object(status.select, 'select', return_value=([1], [], [])):
                process = launch.return_value
                process.stdout.read.return_value = b'1'
                interrupted = platform == 'darwin'
                if interrupted:
                    process.wait.side_effect = [subprocess.TimeoutExpired('status', .5), 0]
                with self.assertRaises(InterruptedError) if interrupted else nullcontext():
                    with status.show('profile'):
                        argv = launch.call_args.args[0]
                        script = Path(status.__file__).resolve()
                        self.assertEqual(argv, [str(script.parents[2] / 'runtime/bin/python3'),
                            '-I', '-B', str(script), *status._captions('profile')])
                        process.stdin.close.assert_not_called()
                        if interrupted:
                            raise InterruptedError('preparation failed')
                process.stdin.close.assert_called_once()
                process.stdout.close.assert_called_once()
                self.assertEqual(process.kill.called, interrupted)
                self.assertEqual(process.wait.call_count, 2 if interrupted else 1)

    def test_no_display_or_failed_child_still_allows_preparation(self):
        for display in ('', ':timeout', ':failed'):
            with patch.dict(os.environ, {'DISPLAY': display, 'WAYLAND_DISPLAY': ''}), \
                 patch.object(sys, 'platform', 'linux'), patch.object(sys, 'stderr', StringIO()) as output, \
                 patch.object(status.subprocess, 'Popen') as launch, \
                 patch.object(status.select, 'select', return_value=([1] if display == ':failed' else [], [], [])):
                launch.return_value.stdout.read.return_value = b''
                with status._posix('phase', 'detail'):
                    self.assertEqual(launch.called, bool(display))
                    self.assertIn('phase\ndetail', output.getvalue())

    def test_slow_observer_exit_does_not_replace_migration_error(self):
        with patch.dict(os.environ, {'DISPLAY': ':mock'}), \
             patch.object(sys, 'stderr', StringIO()) as output, \
             patch.object(status.subprocess, 'Popen') as launch, \
             patch.object(status.select, 'select', return_value=([1], [], [])):
            process = launch.return_value
            process.stdout.read.return_value = b'1'
            process.wait.side_effect = subprocess.TimeoutExpired('status', .5)
            with self.assertRaisesRegex(ValueError, 'profile failure'), status._posix('phase', 'detail'):
                raise ValueError('profile failure')
            process.kill.assert_called_once()
            self.assertIn('exit unconfirmed', output.getvalue())

    def test_qt_shows_phase_then_closes_on_parent_eof(self):
        core, widgets = MagicMock(), MagicMock()
        modules = {'PySide6': MagicMock(), 'PySide6.QtCore': core, 'PySide6.QtWidgets': widgets}
        with patch.dict(sys.modules, modules), patch.dict(os.environ), patch.object(os, 'write') as ready, \
             patch.object(status.select, 'select', side_effect=[([], [], []), ([0], [], [])]):
            status._qt('stage', 'detail')
        window = widgets.QWidget.return_value
        window.setWindowTitle.assert_called_once_with('Hélène — Update')
        self.assertEqual(widgets.QLabel.call_args_list, [call('stage'), call('detail')])
        widgets.QProgressBar.return_value.setRange.assert_called_once_with(0, 0)
        window.show.assert_called_once()
        ready.assert_called_once_with(1, b'1')
        window.close.assert_called_once()

    def test_cocoa_shows_phase_then_dismisses_on_parent_eof(self):
        ns, objc = MagicMock(), MagicMock()
        with patch.dict(sys.modules, {'Cocoa': ns, 'objc': objc}), patch.object(os, 'write') as ready, \
             patch.object(status.select, 'select', side_effect=[([], [], []), ([0], [], [])]):
            status._cocoa('stage', 'detail')
        window = ns.NSWindow.alloc.return_value.initWithContentRect_styleMask_backing_defer_.return_value
        window.setTitle_.assert_called_once_with('Hélène — Update')
        self.assertEqual(ns.NSTextField.labelWithString_.call_args_list, [call('stage'), call('detail')])
        window.orderFrontRegardless.assert_called_once()
        ready.assert_called_once_with(1, b'1')
        window.orderOut_.assert_called_once_with(None)


if __name__ == '__main__':
    unittest.main()
