"""Offline desktop admission, durable receipts and transfer; no updater launched."""
import hashlib
import io
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import patch

import psutil
from localharness import agents, component_downloads, desktop_update_request as jobs
from localharness import owner_stop, program_state, python_updates as updates, session_host
from localharness import update_transfer, update_progress
from localharness.package_notice import read, write
from localharness.python_controller import Controller


BODY = b'0123456789'
SHA = hashlib.sha256(BODY).hexdigest()
URL = 'https://example.invalid/Helene-3.7.1.zip'


class Response(io.BytesIO):
    def __init__(self, body, start=0):
        super().__init__(body)
        self.status = 206 if start else 200
        self.headers = {'Content-Length': str(len(BODY) - start)}
        if start:
            self.headers['Content-Range'] = f'bytes {start}-9/10'


class DownloadRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'Helene'
        self.tree = self.root.parent / 'profile'
        self.tree.mkdir()
        write(self.root/'python-app.json', {'version': '3.7.0', 'target': 'windows-x86_64'})
        write(self.root/'helene.json', {'tree': str(self.tree), 'mode': 'local'})
        self.agent = SimpleNamespace(id='main', tree=self.tree, enabled=True, conflict=None,
                                     config=self.root/'helene.json')
        self.enterContext(patch.object(agents, 'roster', return_value=[self.agent]))
        self.enterContext(patch.object(agents, 'find', return_value=self.agent))
        self.enterContext(patch.object(owner_stop, 'stopped', return_value=False))
        self.enterContext(patch.object(updates, 'installed_extensions', return_value=[]))
        self.enterContext(patch.object(component_downloads, 'incoming', return_value=None))
        self.enterContext(patch.object(updates, 'download_http', return_value=self))
        self.install = self.enterContext(patch.object(updates, 'update_install', return_value={'stub': True}))
        self.requests = []
        self.responses = []
        self.owner = Controller(self.root, lambda *args: None, agent='main')
        self.owner.session_host = True
        write(session_host.control_path(self.root), {'pid': os.getpid(), 'birth': psutil.Process().create_time(),
                                                     'generation': 'fixture'})
        self.target = program_state.directory(self.root, 'downloads') / 'Helene-3.7.1.zip'
        self.part = update_transfer._paths(self.target, SHA)[1]

    def open(self, request, timeout):
        self.requests.append(None if isinstance(request, str) else request.get_header('Range'))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def start(self):
        return self.owner.invoke('update_start', {'url': URL, 'sha256': SHA, 'sourceMode': 'clean'})['job']

    def progress(self):
        return self.owner.invoke('update_progress', {})

    def command(self, command, job):
        return self.owner.invoke('update_' + command, {'id': job['id']})

    def interrupted(self):
        job = self.start()
        job.update(state='running', phase='downloading', execution_owner={'pid': os.getpid(), 'birth': 1.0})
        jobs._save(self.tree, job)
        self.part.write_bytes(BODY[:4])
        receipt = update_progress.Progress(program_state.progress(self.root, job['id']), job['id'], self.root)
        receipt.phase('downloading', bytes=2, total_bytes=10)  # publication lags the file
        return job

    def test_crashed_download_waits_for_explicit_resume_and_installs_once(self):
        job = self.interrupted()
        old = update_progress.Progress(program_state.progress(self.root, 'other'), 'other', self.root)
        old.phase('completed', bytes=999)
        jobs.consume(self.owner)
        jobs.consume(self.owner)
        row = self.progress()
        self.assertEqual((row['stage'], row['error_code'], row['bytes'], row['total_bytes']),
                         ('attention', 'download_interrupted', 4, 10))
        self.assertTrue(row['can_resume'] and row['can_reset'])
        self.assertEqual(self.requests, [])
        self.install.assert_not_called()
        self.assertEqual(self.command('resume', job)['id'], job['id'])
        with self.assertRaises(ValueError):
            self.command('resume', job)
        self.responses.append(Response(BODY[4:], 4))
        jobs.consume(self.owner)
        jobs.consume(self.owner)
        self.assertEqual(self.requests, ['bytes=4-'])
        self.assertEqual(self.target.read_bytes(), BODY)
        self.install.assert_called_once_with(self.owner, str(self.target), forceExtensions=False, sourceMode='clean')
        self.assertEqual(jobs.status(self.tree)['state'], 'handed_off')
        with self.assertRaises(ValueError):
            self.command('reset', job)
        with self.assertRaises(ValueError):
            self.command('cancel', job)
        self.assertFalse(jobs.cancelled(self.tree, job['id']))

    def test_explicit_exit_marker_is_not_revived_and_new_download_reuses_prefix(self):
        job = self.interrupted()
        host = object.__new__(session_host.Host)
        host.root, host.owner, host.control_tree, host.migration_request = self.root, self.owner, self.tree, None
        host.cancel_owned_jobs('Owner explicitly exited the application')
        jobs.consume(self.owner)
        row = self.progress()
        self.assertEqual((row['stage'], row['bytes']), ('cancelled', 4))
        self.assertTrue(row['can_reset'])
        self.assertFalse(row['can_resume'])
        with self.assertRaises(ValueError):
            self.command('resume', job)
        self.assertTrue(self.command('reset', job)['ok'])
        self.assertIsNone(self.progress())
        self.assertEqual(self.part.read_bytes(), BODY[:4])
        next_job = self.start()
        self.assertNotEqual(next_job['id'], job['id'])
        for cmd in ('cancel', 'reset', 'resume'):
            with self.assertRaises(ValueError):
                self.command(cmd, job)
        self.assertFalse(jobs.cancelled(self.tree, next_job['id']))
        self.responses.append(Response(BODY[4:], 4))
        jobs.consume(self.owner)
        self.assertEqual(self.requests, ['bytes=4-'])
        self.install.assert_called_once()
        history = read(jobs.path(self.tree).parent/'desktop-update-jobs'/(job['id'] + '.json'))
        self.assertEqual(history['state'], 'cancelled')
        self.assertIn('dismissed_at', history)

    def test_cancel_interrupts_active_transfer_without_waiting_for_the_zip(self):
        job = self.start()
        owner = self
        class Stream(Response):
            def read(self, size):
                owner.assertTrue(owner.progress()['can_cancel'])
                owner.command('cancel', job)
                owner.assertTrue(owner.progress()['cancel_requested'])
                owner.assertFalse(owner.progress()['can_reset'])
                return super().read(size)
        self.responses.append(Stream(BODY[:4]))
        jobs.consume(self.owner)
        self.assertEqual(self.requests, [None])
        self.assertEqual(self.part.read_bytes(), BODY[:4])
        self.assertEqual(self.progress()['stage'], 'cancelled')
        self.assertEqual(self.progress()['bytes'], 4)
        self.assertFalse(self.target.exists())
        self.install.assert_not_called()

    def test_403_keeps_partial_records_code_and_reset_never_touches_program_files(self):
        job = self.start()
        self.part.write_bytes(BODY[:4])
        self.responses.append(urllib.error.HTTPError(URL, 403, 'Forbidden', {}, None))
        jobs.consume(self.owner)
        row = self.progress()
        self.assertEqual((row['http_status'], row['stage']), (403, 'attention'))
        self.assertEqual(row['bytes'], 4)
        self.assertTrue(row['can_reset'] and row['can_resume'])
        self.assertEqual(self.requests, ['bytes=4-'])
        self.command('reset', job)
        self.assertIsNone(self.progress())
        self.assertTrue(jobs.cancelled(self.tree, job['id']))
        self.assertEqual(jobs.status(self.tree)['http_status'], 403)
        self.assertEqual(self.part.read_bytes(), BODY[:4])
        self.assertEqual(updates.version(self.root), '3.7.0')
        self.install.assert_not_called()

    def test_feed_denial_is_a_transport_error_not_agent_key_or_install_failure(self):
        with patch.object(updates.urllib.request, 'build_opener', return_value=self):
            self.responses.append(urllib.error.HTTPError(URL, 403, 'Forbidden', {}, None))
            with self.assertRaisesRegex(urllib.error.HTTPError, 'HTTP Error 403'):
                self.owner.invoke('update_check', {'url': 'https://example.invalid/releases/latest'})
        self.assertEqual(jobs.status(self.tree), {'state': 'none'})
        self.install.assert_not_called()

    def test_sidecar_hash_is_pinned_even_if_feed_did_not_supply_it(self):
        job = self.owner.invoke('update_start', {'url': URL, 'sourceMode': 'clean'})['job']
        self.responses.extend([Response(SHA.encode()), urllib.error.HTTPError(URL, 403, 'Forbidden', {}, None)])
        jobs.consume(self.owner)
        self.assertEqual(jobs.status(self.tree)['resolved_download_sha256'], SHA)
        self.assertEqual(self.progress()['http_status'], 403)
        self.command('resume', job)
        self.assertNotIn('http_status', self.progress())
        self.responses.append(Response(BODY))
        jobs.consume(self.owner)
        self.assertEqual(self.requests, [None, None, None])  # sidecar once, archive twice
        self.install.assert_called_once()

    def test_cancelled_download_without_receipt_ignores_unrelated_partial(self):
        job = self.start()
        jobs._save(self.tree, {**job, 'state': 'cancelled', 'phase': 'downloading'})
        other = update_transfer._paths(self.target, 'f'*64)[1]
        other.write_bytes(b'not-our-file')
        self.assertNotIn('bytes', self.progress())
        self.part.write_bytes(BODY[:6])
        self.assertEqual(self.progress()['bytes'], 6)
        self.command('reset', job)
        self.assertEqual(other.read_bytes(), b'not-our-file')
        self.assertEqual(self.part.read_bytes(), BODY[:6])

    def test_terminal_download_from_previous_folder_never_shows_as_running(self):
        job = self.start()
        jobs._save(self.tree, {**job, 'state': 'cancelled', 'phase': 'downloading',
                              'program': str(self.root.parent/'former')})
        self.assertIsNone(self.progress())
        fresh = update_progress.Progress(program_state.progress(self.root, 'fresh'), 'fresh', self.root)
        fresh.phase('completed')
        self.assertEqual(self.progress()['id'], 'fresh')

    def test_unconfirmed_previous_owner_never_admits_resume_or_settlement(self):
        job = self.interrupted()
        for observation in ('alive', 'unknown'):
            with patch.object(session_host, 'process_state', return_value=observation):
                jobs.consume(self.owner)
                self.command('cancel', job)
                jobs.consume(self.owner)
                self.assertEqual(jobs.status(self.tree)['state'], 'running')
                for cmd in ('resume', 'reset'):
                    with self.assertRaises(ValueError):
                        self.command(cmd, job)
        self.assertEqual(self.requests, [])
        self.install.assert_not_called()
        jobs.consume(self.owner)
        self.assertEqual(self.progress()['stage'], 'cancelled')

    def test_no_replay_or_dismissal_of_non_download_or_changed_installation(self):
        job = self.interrupted()
        jobs.consume(self.owner)
        original = jobs.status(self.tree)
        for fields in ({'archive': 'checked.zip'}, {'staging': 'started'}, {'helper': {'pid': 5}},
                       {'phase': 'unpacking'}, {'from_version': 'different'}, {'operation': 'restore_upstream'}):
            jobs._save(self.tree, {**original, **fields})
            for cmd in ('resume', 'reset'):
                with self.subTest(cmd=cmd, fields=fields), self.assertRaises(ValueError):
                    self.command(cmd, job)
        self.assertFalse(jobs.cancelled(self.tree, job['id']))
        self.install.assert_not_called()

    def test_legacy_waiter_is_bound_to_its_receipt(self):
        event = threading.Event()
        with patch.dict(updates._waiting_updates, {os.path.normcase(str(self.root)): ('exact', event)}):
            with self.assertRaises(ValueError):
                self.command('cancel', {'id': 'previous'})
            self.assertFalse(event.is_set())
            self.command('cancel', {'id': 'exact'})
            self.assertTrue(event.is_set())
