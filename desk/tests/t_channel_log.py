"""Synthetic channel output and legacy files; no network or user profile."""
import io
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK))
from deskd import channel_log as logs


class ChannelLog(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / 'deskapp.log'
        self.backup = self.folder / 'deskapp.log.1'
        self.enterContext(patch.dict(os.environ, HOME=str(self.folder), USERPROFILE=str(self.folder),
                                     HELENE_TREE=str(self.folder), HELENE_CONFIG=str(self.folder / 'config.json')))

    def test_only_repeated_quick_local_desktop_gets_are_quiet(self):
        import deskapp
        capture = logging.getLogger('test.channel')
        logger = deskapp.SafeAccessLogger(capture, '')
        raw = io.BytesIO()

        def emit(*, path='/api/chat/window', remote='127.0.0.1', method='GET', status=200,
                 size=456, elapsed=.1, headers=None, keep=True):
            request = SimpleNamespace(remote=remote, method=method, path=path, headers=headers or {},
                                      path_qs=path + '?key=private')
            response = SimpleNamespace(status=status, body_length=size)
            before = len(records.output)
            # A fresh TCP connection gets a fresh aiohttp logger.
            deskapp.SafeAccessLogger(capture, '').log(request, response, elapsed)
            self.assertEqual(len(records.output) - before, int(keep), (request, response, elapsed))
            if keep:
                raw.write(f'{minute.return_value}:15,281 INFO {records.records[-1].getMessage()}\n'.encode())

        with patch.dict(os.environ, HELENE_DESKTOP_LOG='1'), patch.dict(logger._recent_polls, clear=True), \
                patch.object(deskapp.dt, 'datetime') as clock, self.assertLogs(capture, 'INFO') as records:
            minute = clock.now.return_value.strftime
            minute.return_value = '2027-01-01 05:06'
            for path in ('/api/chat/window', '/api/who', '/api/pulse', '/api/home'):
                emit(path=path)
            emit(keep=False)
            emit(size=252382)
            emit(remote='::1', size=252382)
            emit()
            minute.return_value = '2027-01-01 05:07'
            emit()
            emit(keep=False)
            emit(elapsed=2)
            emit(elapsed=2)
            emit()
            for status in (503, 204, 200):
                emit(status=status)
            for method in ('POST', 'HEAD', 'OPTIONS', 'GET'):
                emit(method=method)
            for _ in range(2):
                emit(headers={'X-Forwarded-For': 'private'})
            for _ in range(2):
                emit(remote='192.0.2.1')
            for _ in range(2):
                emit(path='/api/unknown')
            desktop = raw.getvalue()
            os.environ.pop('HELENE_DESKTOP_LOG')
            emit()
            emit()
        self.assertNotIn('private', ''.join(records.output))
        self.assertIn(b'503', desktop)
        self.assertIn(b'POST', desktop)
        # An eventual cleanup must still keep both slow and forwarded GETs.
        self.assertEqual(desktop.count(b'elapsed=2.000s'), 2)
        self.assertEqual(desktop.count(b'via=proxy'), 2)
        output = io.BytesIO()
        self.assertEqual(logs._compact(io.BytesIO(desktop), output, self.folder), 0)
        self.assertEqual(output.getvalue(), desktop)

    def test_large_legacy_hole_diagnostics_and_only_duplicate_get(self):
        get = b'2027-01-01 05:06:15,281 INFO 127.0.0.1 "GET /api/chat/window" 200 252382\r\n'
        again = get.replace(b'15,281', b'16,100')
        next_minute = get.replace(b'05:06', b'05:07')
        changed = get.replace(b'252382', b'8888')
        fault = get.replace(b'200', b'503')
        post = get.replace(b'GET', b'POST')
        unknown = get.replace(b'window', b'other')
        tail = fault*2 + post*2 + unknown*2 + b'\xf1\0message\n' + get + b'last byte\xff'
        gap = 2*logs.LIMIT + 37
        with self.path.open('wb') as out:
            out.write(b'old error!')
            out.seek(gap, 1)
            out.write(b'new error!\n' + get + again + changed + next_minute + tail)
        logs.prepare(self.path)
        pending, = self.folder.glob('deskapp.pending-*.log')
        self.assertFalse(self.path.exists())
        self.assertGreater(pending.stat().st_size, gap)
        self.path.write_bytes(b'current startup')
        with self.assertLogs(level='INFO') as records:
            logs.cleanup(self.folder)
        self.assertIn('1 duplicate polls removed', records.output[0])
        archive, = self.folder.glob('deskapp.legacy-*.log')
        self.assertEqual(archive.read_bytes(), b'old error!\n[deskapp.log: %d NUL bytes omitted]\n' % gap
                         + b'new error!\n' + get + changed + next_minute + tail)
        self.assertEqual(self.path.read_bytes(), b'current startup')
        self.assertFalse(pending.exists())
        self.assertFalse(list(self.folder.glob('deskapp.working-*')))

    def test_busy_or_failed_cleanup_retries_without_dropping_original(self):
        original = b'known message\n' + b'\0'*4096 + b'unknown tail'
        self.path.write_bytes(original)
        with patch.object(logs, 'LIMIT', 512), patch.object(Path, 'rename', side_effect=PermissionError), \
                patch.object(sys, 'stderr', io.StringIO()):
            logs.prepare(self.path)
        self.assertEqual(self.path.read_bytes(), original)
        with patch.object(logs, 'LIMIT', 512):
            logs.prepare(self.path)
        pending, = self.folder.glob('deskapp.pending-*.log')
        with patch('localharness.package_notice.replace_with_retry', side_effect=PermissionError), \
                self.assertLogs(level='WARNING'):
            logs.cleanup(self.folder)
        self.assertEqual(pending.read_bytes(), original)
        with patch.object(logs.shutil, 'disk_usage', return_value=SimpleNamespace(free=100)), \
                self.assertLogs(level='WARNING'):
            logs.cleanup(self.folder)
        self.assertEqual(pending.read_bytes(), original)
        logs.cleanup(self.folder)
        self.assertFalse(pending.exists())
        archive, = self.folder.glob('deskapp.legacy-*.log')
        self.assertIn(b'unknown tail', archive.read_bytes())

    def test_archive_busy_preserves_current_until_retry(self):
        self.path.write_bytes(b'x'*1024 + b'important message')
        self.backup.write_bytes(b'previous')
        with self.path.open('a', encoding='utf-8', buffering=1) as stream, patch.object(logs, 'LIMIT', 1024):
            output = logs._Output(stream, self.path)
            with patch.object(logs.os, 'replace', side_effect=PermissionError):
                output.write('new message\n')
            self.assertIn(b'important message', self.path.read_bytes())
            self.assertEqual(self.backup.read_bytes(), b'previous')
            output.retry_at = 0
            output.write('newest\n')
        self.assertIn(b'important message', self.backup.read_bytes())
        self.assertIn(b'new message', self.backup.read_bytes())
        self.assertEqual(self.path.read_bytes().strip(), b'newest')

    def test_long_delay_does_not_disable_future_rotation(self):
        with self.path.open('a', encoding='utf-8', buffering=1) as stream, patch.object(logs, 'LIMIT', 1024):
            output = logs._Output(stream, self.path)
            output.write('x'*1024 + '\n')
            with patch.object(logs.os, 'replace', side_effect=PermissionError):
                output.write('y'*4096 + 'important message\n')
            output.retry_at = 0
            output.write('newest\n')
        self.assertIn(b'important message', self.backup.read_bytes())
        self.assertLess(self.backup.stat().st_size, 1200)
        self.assertEqual(self.path.read_bytes().strip(), b'newest')

    @unittest.skipUnless(os.name == 'nt', 'Windows reader blocks rename')
    def test_reader_releases_after_first_refusal_before_inheritance(self):
        original = b'old' * 1024
        self.path.write_bytes(original)
        reader = self.enterContext(self.path.open('rb'))
        with patch.object(logs, 'LIMIT', 1024), patch.object(logs, 'time') as clock:
            clock.monotonic.side_effect = [0, .001]
            clock.sleep.side_effect = lambda _: reader.close()
            logs.prepare(self.path)
        clock.sleep.assert_called_once()
        pending, = self.folder.glob('deskapp.pending-*.log')
        self.assertEqual(pending.read_bytes(), original)
        self.assertFalse(self.path.exists())
        with self.path.open('a', encoding='utf-8', buffering=1) as stream, patch.object(logs, 'LIMIT', 1024):
            output = logs._Output(stream, self.path)
            output.write('x'*1024 + '\n')
            output.write('newest\n')
        self.assertEqual(self.path.read_bytes().strip(), b'newest')
        self.assertEqual(self.backup.read_bytes().strip(), b'x'*1024)

    @unittest.skipUnless(os.name == 'nt', 'Windows reader blocks rename')
    def test_preexisting_log_busy_at_startup(self):
        original = b'old' * 1024
        self.path.write_bytes(original)
        with patch.object(logs, 'LIMIT', 1024):
            with self.path.open('rb'), patch.object(sys, 'stderr', io.StringIO()), patch.object(logs, 'time') as clock:
                clock.monotonic.side_effect = [0, .001, .101]
                logs.prepare(self.path)
                clock.sleep.assert_called_once()
                with self.path.open('a', encoding='utf-8', buffering=1) as stream:
                    logs._Output(stream, self.path).write('newest\n')
            self.assertTrue(self.path.read_bytes().startswith(original))
            logs.prepare(self.path)
            logs.cleanup(self.folder)
        archive, = self.folder.glob('deskapp.legacy-*.log')
        self.assertEqual(archive.read_bytes().strip(), original + b'newest')

    @unittest.skipUnless(os.name == 'nt', 'Win32 handles inherited from supervisor')
    def test_child_uses_both_inherited_handles_and_resets_offset(self):
        from localharness.desktop_process import JobChild
        code = '''
import sys, logging
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from deskd import channel_log as logs
path = Path('deskapp.log')
logs.LIMIT = 8192
logs.install(path)
assert isinstance(sys.stderr, logs._Output)
print('x' * 6000, flush=True)
path.write_bytes(b'')  # simulate another program truncating the open file
logging.warning('message after truncation')
assert path.read_bytes().startswith(b'20') and b'\\0' not in path.read_bytes()
for i in range(500):
    print(i, 'y'*120, flush=True)
    logging.error('diagnostic %d', i)
logging.warning('last message')
'''
        windowless = Path(sys.executable).with_name('pythonw.exe')
        child = JobChild.spawn([str(windowless) if windowless.is_file() else sys.executable,
                                '-Bu', '-c', code, str(DESK)], cwd=self.folder,
                               env=dict(os.environ), log=self.path, stopped=lambda: False)
        try:
            deadline = time.monotonic() + 20
            while (code := child.poll()) is None and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(code, 0, self.path.read_bytes()[-2000:])
        finally:
            child.stop()
        for path in (self.path, self.backup):
            self.assertLess(path.stat().st_size, 8400)
            self.assertNotIn(b'\0', path.read_bytes())
        self.assertIn(b'last message', self.path.read_bytes())
        self.assertEqual(set(self.folder.glob('deskapp.*')), {self.path, self.backup})


if __name__ == '__main__':
    unittest.main()
