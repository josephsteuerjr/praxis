"""Exercise the pre-session presenters without creating any actual windows."""
from contextlib import nullcontext
import json
from io import BytesIO, StringIO
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import desktop_status as status, ui_language


class DesktopStatus(unittest.TestCase):
    def test_system_captions_without_opening_a_profile(self):
        with patch.object(ui_language, '_settings', side_effect=AssertionError('profile read')), \
             patch.object(status, '_present', return_value=nullcontext()) as backend, \
             patch.object(sys, 'platform', 'win32'):
            for tag, language in [('zh-Hans', 'zh'), ('fr-CA', 'fr'), ('ru', 'ru'), ('de', 'en')]:
                with patch.object(ui_language, 'system_tags', return_value=(tag,)):
                    for phase in ('downloads', 'profile'):
                        with status.show(phase):
                            catalog = ui_language._catalog(language)
                            backend.assert_called_with(catalog['native.desktop.' + phase],
                                                       catalog['native.desktop.automatic'], language=language)
        with self.assertRaises(ValueError), status.show('unknown'):
            self.fail('unexpected phase')

    def test_same_wizard_panel_without_setup_or_interactive_controls(self):
        for lang in ('ru', 'fr', 'zh', 'en'):
            catalog = ui_language._catalog(lang)
            title = catalog['native.first.b38b23d5de']
            body = status._page(lang, 'step <2>', 'first\nsecond')
            self.assertIn(f'lang="{lang}"', body)
            self.assertIn('data:font/woff2;base64,', body)
            self.assertIn('>é</div>', body)
            self.assertIn(f'>{title}</span>', body)
            self.assertIn('>step &lt;2&gt;</span>', body)
            self.assertIn('id="steps">first\nsecond</p>', body)
            self.assertIn('<progress', body)
            for tag in ('<script', '<form', '<button', '<select', '<input'):
                self.assertNotIn(tag, body)

    def test_bundled_interpreter_and_eof_on_success_or_interruption(self):
        with patch.dict(os.environ, {'HELENE_BOOTSTRAP_EVENT': 'secret', 'DISPLAY': ':mock'}), \
             patch.object(ui_language, 'system_tags', return_value=('en',)):
            for interrupted in (False, True):
                with patch.object(status.subprocess, 'Popen') as launch:
                    process = launch.return_value
                    process.stdout.read.return_value = b'1'
                    if interrupted:
                        process.wait.side_effect = [subprocess.TimeoutExpired('status', 1), 0]
                    with self.assertRaises(InterruptedError) if interrupted else nullcontext():
                        with status.show('profile'):
                            args = launch.call_args.args[0]
                            self.assertEqual(args[1:3], ['-I', '-B'])
                            self.assertEqual(Path(args[3]).name, 'desktop_status.py')
                            self.assertEqual(Path(args[0]).name, 'python.exe' if os.name == 'nt' else 'python3')
                            self.assertEqual(json.loads(args[4]), [False, list(status._captions('profile'))])
                            self.assertNotIn('HELENE_BOOTSTRAP_EVENT', launch.call_args.kwargs['env'])
                            self.assertEqual(os.environ['HELENE_BOOTSTRAP_EVENT'], 'secret')
                            process.stdin.close.assert_not_called()
                            if interrupted:
                                raise InterruptedError('preparation failed')
                    process.stdin.close.assert_called_once()
                    process.stdout.close.assert_called_once()
                    self.assertEqual(process.kill.called, interrupted)
                    self.assertEqual(process.wait.call_count, 2 if interrupted else 1)

    def test_no_display_or_failed_child_still_allows_preparation(self):
        for display in ('', ':failed'):
            with patch.dict(os.environ, {'DISPLAY': display, 'WAYLAND_DISPLAY': ''}), \
                 patch.object(sys, 'platform', 'linux'), patch.object(sys, 'stderr', StringIO()) as output, \
                 patch.object(status.subprocess, 'Popen', side_effect=OSError('no runtime')) as launch:
                with status._present('phase', 'detail', language='en'):
                    self.assertEqual(launch.called, bool(display))
                    self.assertIn('phase\ndetail', output.getvalue())

    def test_slow_observer_exit_does_not_replace_migration_error(self):
        with patch.dict(os.environ, {'DISPLAY': ':mock'}), \
             patch.object(sys, 'stderr', StringIO()) as output, patch.object(status.subprocess, 'Popen') as launch:
            process = launch.return_value
            process.stdout.read.return_value = b'1'
            process.wait.side_effect = subprocess.TimeoutExpired('status', 1)
            with self.assertRaisesRegex(ValueError, 'profile failure'), status._present('phase', 'detail', language='en'):
                raise ValueError('profile failure')
            process.kill.assert_called_once()
            self.assertIn('exit unconfirmed', output.getvalue())

    def test_rapid_updates_are_data_and_parent_eof_closes_window(self):
        view = MagicMock()
        closed = threading.Event()
        view.create_window.return_value.destroy.side_effect = closed.set
        def start(func, **kwargs):
            self.assertTrue(kwargs['private_mode'])
            self.assertTrue(Path(kwargs['storage_path']).is_dir())
            func()
            self.assertTrue(closed.wait(2))
        view.start.side_effect = start
        with patch.dict(sys.modules, webview=view), patch.object(sys, 'stdin') as stdin, \
             patch.object(sys, 'platform', 'linux'), patch.dict(os.environ):
            stdin.buffer.raw = BytesIO(b'["en","memory","checked"]\n["fr","open","checked\\nconnected"]\n')
            status._display(True, ['ru', 'initial', 'automatic'])
        self.assertTrue(view.create_window.call_args.kwargs['frameless'])
        self.assertNotIn('js_api', view.create_window.call_args.kwargs)
        calls = view.create_window.return_value.run_js.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIn('checked\\nconnected', calls[-1].args[0])
        self.assertIn('textContent', calls[-1].args[0])


if __name__ == '__main__':
    unittest.main()
