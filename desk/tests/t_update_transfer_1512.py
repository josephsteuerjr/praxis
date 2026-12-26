"""No external requests. Exercise the real prefetch/manual path and persisted partials."""
import hashlib
import io
import os
import tempfile
import threading
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from localharness import component_downloads, python_platform, python_updates, update_transfer


BODY = b'abcdefghij'
SHA = hashlib.sha256(BODY).hexdigest()
URL = 'https://example.invalid/Helene-9.9.9.zip'


class Response(io.BytesIO):
    def __init__(self, body, status=200, span=None, length=None):
        super().__init__(body)
        self.status = status
        self.headers = {'Content-Length': str(len(body) if length is None else length)}
        if span:
            self.headers['Content-Range'] = span


class Transfer(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'Helene'
        self.root.mkdir()
        self.target = self.root / 'archive.zip'
        self.part = update_transfer._paths(self.target, SHA)[1]
        self.calls, self.responses = [], []
        p = patch.object(python_updates, 'download_http', return_value=self)
        p.start()
        self.addCleanup(p.stop)

    def open(self, request, timeout):
        self.calls.append(None if isinstance(request, str) else request.get_header('Range'))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response() if callable(response) else response

    def fetch(self, progress=None, sha=SHA, url=URL):
        return python_updates._download(url, self.target, sha, progress)

    def test_prefetch_and_manual_share_the_same_writer_and_progress(self):
        writing, waiting = threading.Event(), threading.Event()
        observer = []

        def hold(row):
            writing.set()
            self.assertTrue(waiting.wait(8))

        class Manual:
            path = 'fixture'

            def phase(self, *args):
                pass

            def save(self):
                pass

            def __call__(self, row):
                observer.append(row)
                if row.get('waiting'):
                    waiting.set()

        self.responses.append(Response(BODY))
        auto = SimpleNamespace(root=self.root, prefetch_only=True, prefetch_progress=hold)
        owner = SimpleNamespace(root=self.root, event=None)
        with patch.object(python_platform, 'target', return_value='windows-x86_64'), \
                patch.object(python_platform, 'distribution', return_value=None), \
                patch.object(component_downloads, 'incoming', return_value=None), \
                patch('localharness.update_progress.Progress', return_value=Manual()), \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(python_updates.update_download, auto, URL, SHA, [])
            self.assertTrue(writing.wait(5))
            second = pool.submit(python_updates.update_download, owner, URL, SHA, [])
            manual, prefetch = second.result(timeout=12), first.result(timeout=12)
        self.assertTrue(manual['reused'])
        self.assertEqual(manual['path'], prefetch['path'])
        self.assertEqual(Path(manual['path']).read_bytes(), BODY)
        self.assertEqual(self.calls, [None])
        self.assertTrue(any(row['bytes'] == len(BODY) and row.get('waiting') for row in observer))

    def test_cancel_then_new_session_with_a_new_url_resumes_same_digest(self):
        self.responses.extend([Response(BODY[:4], length=10), Response(BODY[4:], 206, 'bytes 4-9/10')])

        def cancel(row):
            raise InterruptedError('disabled')

        with self.assertRaises(InterruptedError):
            self.fetch(cancel)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.part.read_bytes(), BODY[:4])
        rows = []
        self.assertTrue(self.fetch(rows.append, url=URL + '?renewed')['sha_ok'])
        self.assertTrue(rows[-1]['resumed'])
        self.assertEqual(self.calls, [None, 'bytes=4-'])
        self.assertEqual(self.target.read_bytes(), BODY)
        self.assertFalse(self.part.exists())

    def test_truncated_body_retries_twice_and_keeps_bytes(self):
        self.responses.extend([Response(BODY[:3], length=10), Response(BODY[3:5], 206, 'bytes 3-9/10', 7),
                               Response(BODY[5:7], 206, 'bytes 5-9/10', 5)])
        with self.assertRaises(OSError):
            self.fetch()
        self.assertEqual(self.calls, [None, 'bytes=3-', 'bytes=5-'])
        self.assertFalse(self.target.exists())
        self.assertEqual(self.part.read_bytes(), BODY[:7])
        self.responses.append(Response(BODY[7:], 206, 'bytes 7-9/10'))
        self.assertEqual(self.fetch()['sha256'], SHA)
        self.assertEqual(self.calls[-1], 'bytes=7-')

    def test_ignored_range_overwrites_only_the_partial(self):
        self.part.write_bytes(BODY[:3])
        self.responses.append(Response(BODY))
        self.fetch()
        self.assertEqual(self.calls, ['bytes=3-'])
        self.assertEqual(self.target.read_bytes(), BODY)

    def test_range_rejected_restarts_cleanly(self):
        self.part.write_bytes(BODY[:3])
        self.responses.extend([urllib.error.HTTPError(URL, 416, 'range', {}, None), Response(BODY)])
        self.fetch()
        self.assertEqual(self.calls, ['bytes=3-', None])
        self.assertEqual(self.target.read_bytes(), BODY)

    def test_invalid_span_never_appends(self):
        self.part.write_bytes(BODY[:3])
        for span in (None, 'bytes 2-9/10', 'bytes 3-10/10', 'bytes 3-7/10', 'nonsense'):
            self.responses.append(Response(BODY[3:], 206, span))
            with self.assertRaises(ValueError):
                self.fetch()
            self.assertEqual(self.part.read_bytes(), BODY[:3])
            self.assertFalse(self.target.exists())

    def test_corrupted_prefix_gets_one_full_retry(self):
        self.part.write_bytes(b'bad')
        self.responses.extend([Response(BODY[3:], 206, 'bytes 3-9/10'), Response(BODY)])
        self.fetch()
        self.assertEqual(self.calls, ['bytes=3-', None])
        self.assertEqual(self.target.read_bytes(), BODY)

    def test_do_not_publish_bad_digest(self):
        self.responses.append(Response(b'other'))
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            self.fetch()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.part.exists())

    def test_finalized_partial_needs_no_request(self):
        self.part.write_bytes(BODY)
        self.assertTrue(self.fetch()['sha_ok'])
        self.assertTrue(self.fetch()['reused'])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.target.read_bytes(), BODY)

    def test_unknown_and_other_digest_partials_stay_untouched(self):
        old = update_transfer._paths(self.target, '0' * 64)[1]
        unknown = self.root / '.legacy.part'
        for part in (old, unknown):
            part.write_bytes(BODY[:3])
        self.responses.append(Response(BODY))
        self.fetch()
        self.assertEqual(self.calls, [None])
        for part in (old, unknown):
            self.assertEqual(part.read_bytes(), BODY[:3])

    def test_no_digest_no_reuse_of_prefix(self):
        self.responses.append(Response(BODY[:4], length=10))
        with self.assertRaises(OSError):
            self.fetch(sha='')
        self.assertEqual(list(self.root.glob('*.part')), [])
        self.assertFalse(self.target.exists())

    def test_foreign_target_is_never_replaced(self):
        self.target.write_bytes(b'foreign')
        with self.assertRaises(FileExistsError):
            self.fetch()
        self.assertEqual(self.target.read_bytes(), b'foreign')
        self.assertEqual(self.calls, [])

    def test_linked_partial_is_not_overwritten(self):
        foreign = self.root / 'foreign'
        foreign.write_bytes(b'foreign')
        os.link(foreign, self.part)
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            self.fetch()
        self.assertEqual(foreign.read_bytes(), b'foreign')
        self.assertEqual(self.calls, [])
