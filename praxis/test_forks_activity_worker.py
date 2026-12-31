"""Synthetic, one-process checks of runner enrollment and activity reconciliation."""
from contextlib import ExitStack, redirect_stdout
import io
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import forks_activity as activity
import forks_activity_worker as worker
import forks_service as service
import run_manager


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.api = self.enterContext(patch.object(worker, 'activity'))
        self.api.permission.return_value = 'grant'
        self.api.indexed_ids.return_value = {'gone'}
        self.api.refresh.return_value = dict(retry_ids=[])
        self.w = worker._Worker(Path('profile/memory'), '42', 'grant')
        self.ids = {f'r{i}': ['bucket'] for i in range(25)}
        self.inventory = self.enterContext(patch.object(worker, '_inventory',
                                                        side_effect=lambda *args: (self.ids.copy(), True)))
        self.stamp = self.enterContext(patch.object(worker, '_stamp', return_value='stable'))
        self.enterContext(patch.object(worker, '_RETRY', 0.01))

    def notice(self, name):
        self.w.notice(self.w.runs / 'bucket' / name / 'manifest.json')

    def test_hot_flood_does_not_starve_cold_and_shutdown_interrupts_between_batches(self):
        batches = []

        def refresh(base, owner, ids, *, generation):
            batches.append(ids)
            self.notice('hot')
            return dict(retry_ids=[])

        self.api.refresh.side_effect = refresh
        for i in range(500):
            self.notice('hot')
        self.assertEqual(self.w.pending.qsize(), self.w.pending.maxsize)
        self.w.sweep()
        self.assertEqual(batches[:2], [['hot'], ['r0', 'r1', 'r2', 'r3']])
        self.assertTrue(all(0 < len(batch) <= worker._BATCH for batch in batches))
        self.assertEqual({rid for batch in batches for rid in batch}, set(self.ids) | {'hot', 'gone'})
        self.assertEqual([c.args[-1] for c in self.api.mark.call_args_list], ['scanning', 'caught_up'])
        self.api.refresh.reset_mock()
        self.api.refresh.side_effect = lambda *a, **kw: self.w.stop.set() or dict(retry_ids=[])
        self.stamp.return_value = 'changed'
        with self.assertRaises(worker._Stopped):
            self.w.sweep()
        self.api.refresh.assert_called_once()

    def test_only_failed_batches_and_transient_ids_retried(self):
        self.ids.clear()
        self.ids.update({rid: ['bucket'] for rid in 'abcdef'})
        self.api.refresh.side_effect = [sqlite3.OperationalError('private path'), dict(retry_ids=['f'])]
        with self.assertLogs('praxis-life', level='WARNING') as logs:
            self.w.sweep()
        self.assertNotIn('private path', str(logs.output))
        self.assertEqual(self.api.mark.call_args.args[-1], 'retrying')
        self.api.refresh.side_effect = None
        self.api.refresh.reset_mock()
        self.w.sweep()
        self.assertEqual([rid for c in self.api.refresh.call_args_list for rid in c.args[2]], list('abcdf'))
        self.assertEqual(self.api.mark.call_args.args[-1], 'caught_up')
        self.api.refresh.reset_mock()
        self.w.sweep()
        self.api.refresh.assert_not_called()
        self.assertEqual(self.api.indexed_ids.call_count, 3)  # one membership read per sweep

    def test_incomplete_enumeration_is_not_a_deletion(self):
        self.inventory.side_effect = None
        self.inventory.return_value = ({'found': ['visible']}, False)
        self.w.sweep()
        self.api.refresh.assert_called_once_with(self.w.root.parent, '42', ['found'], generation='grant')
        self.assertEqual(self.api.mark.call_args.args[-1], 'retrying')
        self.inventory.return_value = ({'found': ['visible']}, True)
        self.w.sweep()
        self.api.refresh.assert_called_with(self.w.root.parent, '42', ['gone'], generation='grant')

    def test_coalesce_before_not_during_read_and_new_grant_stops_worker(self):
        self.w.known = {}
        self.w.notice(Path('other/runs/bucket/foreign/manifest.json'))
        self.notice('late')
        self.notice('late')
        self.api.refresh.side_effect = lambda *a, **kw: self.notice('late') or dict(retry_ids=[])
        self.w.tick()
        self.api.refresh.side_effect = None
        self.w.tick()
        self.w.tick()
        self.assertEqual(self.api.refresh.call_count, 2)
        self.api.refresh.assert_called_with(self.w.root.parent, '42', ['late'], generation='grant')
        self.api.mark.assert_not_called()
        self.notice('late')
        self.api.permission.return_value = 'replacement'
        with self.assertRaises(worker._Stopped):
            self.w.tick()
        self.assertEqual(self.api.refresh.call_count, 2)

    def test_opt_in_and_store_owns_one_thread(self):
        ready = threading.Event()
        self.api.mark.side_effect = lambda *args: ready.set() if args[-1] == 'caught_up' else None
        with patch.object(worker.social, 'owner_id', return_value='42'), ExitStack() as stack:
            store = SimpleNamespace(_stack=stack, root=self.w.root)
            self.api.permission.return_value = ''
            worker.start(store)
            self.assertIsNone(run_manager._activity_notice)
            self.assertFalse(hasattr(store, '_activity_worker'))
            self.api.permission.return_value = 'grant'
            worker.start(store)
            self.assertTrue(ready.wait(5))
            current = store._activity_worker
            worker.start(store)
            self.assertIs(current, store._activity_worker)
            self.assertTrue(current.thread.is_alive())
        self.assertFalse(current.thread.is_alive())
        self.assertIsNone(run_manager._activity_notice)
        self.assertEqual(self.api.mark.call_args.args[-1], 'stopped')


@unittest.skipUnless(os.name == 'posix', 'requires RunManager POSIX discovery and Linux SQLite')
class Runner(unittest.TestCase):
    def setUp(self):
        import test_forks_service
        profile = test_forks_service.Lifecycle()
        self.addCleanup(profile.doCleanups)
        profile.setUp()
        self.addCleanup(profile.tearDown)
        profile._msg(1, 'synthetic')
        self.base = profile.tmp.resolve()
        self.root = self.base / 'memory'
        self.manager = run_manager.RunManager(self.base)
        self.enterContext(patch.dict(os.environ, PRAXIS_OWNER_ID='42'))
        self.enterContext(patch.object(worker, '_SWEEP', 3600))  # prove hot updates, not polling
        self.enterContext(patch.object(worker, '_POLL', 0.02))
        service.maintain('enable')

    def access(self, setting):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(activity.main(['--base', str(self.base), '--owner-id', '42', '--access', setting]), 0)

    def publish(self, rid, status='done'):
        from run_context import RunContext
        ctx = RunContext.create(run_id=rid, kind='chat_turn', goal='synthetic', scope='owner',
                                principal_id='42', origin_chat_id='42', delivery_chat_id='42', origin_message_ids=[7])
        self.manager.create(ctx, 'fixture')
        self.manager.transition(rid, 'running')
        self.manager.transition(rid, status)

    def indexed(self, rid):
        import forks_activity_facts as facts
        expected = facts.load(self.base, '42', rid)[1]['version']
        end = time.monotonic() + 5
        while time.monotonic() < end:
            with activity._index(self.root, '42') as db:
                row = db.execute('SELECT version FROM run WHERE id=?', (rid,)).fetchone()
            if row and row[0] == expected:
                return
            time.sleep(0.01)
        self.fail('new publication not indexed')

    def test_no_access_no_activity_reads_or_writes_at_boot_or_close(self):
        with patch.object(activity.facts, 'load') as reader, patch.object(worker, '_inventory') as inventory:
            with service.runner() as store:
                self.assertIsNone(run_manager._activity_notice)
                self.assertFalse(hasattr(store, '_activity_worker'))
                self.publish('offline')
            reader.assert_not_called()
            inventory.assert_not_called()
        self.assertFalse(list((self.root / '.state').glob('forks-activity*')))

    def test_runner_only_real_notices_late_recap_restart_and_revoke(self):
        self.publish('before')
        with service.runner() as store:
            self.assertFalse(hasattr(store, '_activity_worker'))
        self.access('on')
        with service.service() as store:
            self.assertFalse(hasattr(store, '_activity_worker'))
        ready = threading.Event()
        original = activity.mark

        def mark(root, owner, generation, phase):
            original(root, owner, generation, phase)
            if phase == 'caught_up':
                ready.set()

        with patch.object(activity, 'mark', mark), service.runner() as store:
            self.assertTrue(ready.wait(5))
            self.indexed('before')
            self.publish('late', 'failed')
            self.indexed('late')
            self.manager.write_recap('late', 'synthetic recap', promote=False)
            self.indexed('late')
            self.manager.append_event('late', 'observation')
            self.indexed('late')
        self.assertFalse(store._activity_worker.thread.is_alive())
        self.assertIsNone(run_manager._activity_notice)
        shutil.rmtree(self.manager.path('before'))
        self.publish('offline')
        ready.clear()
        with patch.object(activity, 'mark', mark), service.runner() as store:
            self.assertTrue(ready.wait(5))
            self.assertEqual(activity.indexed_ids(self.root, '42'), {'late', 'offline'})
            self.access('off')
            store._activity_worker.thread.join(5)
            self.assertFalse(store._activity_worker.thread.is_alive())
            self.assertIsNone(run_manager._activity_notice)

    def test_transient_duplicate_during_load_cannot_hide_a_stable_original(self):
        self.access('on')
        self.publish('one')
        w = worker._Worker(self.root, '42', activity.permission(self.root, '42'))
        original = self.manager.path('one')
        duplicate = self.manager.root / '1900-01' / 'one'
        load = activity.facts.load

        def transient(*args, **kw):
            shutil.copytree(original, duplicate)
            try:
                return load(*args, **kw)
            finally:
                shutil.rmtree(duplicate)

        with patch.object(activity.facts, 'load', transient):
            w.sweep()
        self.assertFalse(activity.indexed_ids(self.root, '42'))
        w.sweep()
        self.assertEqual(activity.indexed_ids(self.root, '42'), {'one'})
        shutil.copytree(original, duplicate)
        w.sweep()
        self.assertFalse(activity.indexed_ids(self.root, '42'))
        with patch.object(activity.facts, 'load', side_effect=AssertionError):
            w.sweep()  # A stable duplicate does not cause repeated WAL reads.
        self.assertFalse(w.retry)

    def test_worker_recovers_after_manual_refresh_saw_a_short_lived_copy(self):
        self.access('on')
        self.publish('one')
        self.publish('other')
        w = worker._Worker(self.root, '42', activity.permission(self.root, '42'))
        w.sweep()
        original = self.manager.path('one')
        duplicate = self.manager.root / '1900-01' / 'one'
        for args in (['--run', 'one'], ['--all']):
            shutil.copytree(original, duplicate)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(activity.main(['--base', str(self.base), '--owner-id', '42', *args]), 0)
            self.assertEqual(activity.indexed_ids(self.root, '42'), {'other'})
            shutil.rmtree(duplicate)
            with patch.object(activity.facts, 'load', wraps=activity.facts.load) as load:
                w.sweep()
                self.assertEqual(activity.indexed_ids(self.root, '42'), {'one', 'other'})
                self.assertEqual([c.args[2] for c in load.call_args_list], ['one'])

    def test_duplicate_at_window_final_check_retries_without_a_change(self):
        import forks_runs
        from test_activity_scope import ActivityScope
        from run_context import RunContext
        self.access('on')
        ctx = RunContext.create(run_id='self', kind='task_window', goal='fixture',
                                principal_id='praxis:self', scope='owner')
        self.manager.create(ctx, ActivityScope().document())
        self.manager.transition('self', 'running')
        self.manager.transition('self', 'done')
        original = self.manager.path('self')
        duplicate = self.manager.root / '1900-01' / 'self'
        w = worker._Worker(self.root, '42', activity.permission(self.root, '42'))
        read = forks_runs.read_evidence_bytes
        def copying(path, **kw):
            data = read(path, **kw)
            if path.name == 'context.md':
                shutil.copytree(original, duplicate)
            return data
        with patch.object(forks_runs, 'read_evidence_bytes', copying):
            w.sweep()
        self.assertFalse(activity.indexed_ids(self.root, '42'))
        shutil.rmtree(duplicate)
        w.sweep()
        self.assertEqual(activity.indexed_ids(self.root, '42'), {'self'})

    def test_runner_retries_membership_disagreement_after_alias_disappears(self):
        self.access('on')
        self.publish('one')
        folder = self.manager.path('one')
        alias = folder.parent.with_name('9999-alias')
        alias.symlink_to(folder.parent, target_is_directory=True)
        w = worker._Worker(self.root, '42', activity.permission(self.root, '42'))
        w.sweep()
        self.assertTrue(w.retry)
        self.assertFalse(activity.indexed_ids(self.root, '42'))
        alias.unlink()
        w.sweep()
        self.assertEqual(activity.indexed_ids(self.root, '42'), {'one'})

    def test_external_updates_duplicate_disappearance_and_unmodified_sweep(self):
        self.access('on')
        self.publish('same')
        self.publish('other')
        w = worker._Worker(self.root, '42', activity.permission(self.root, '42'))
        w.sweep()
        original = self.manager.path('same')
        duplicate = self.manager.root / '1900-01' / 'same'
        with patch.object(activity, 'refresh', wraps=activity.refresh) as refresh:
            w.sweep()
            refresh.assert_not_called()
            shutil.copytree(original, duplicate)
            w.sweep()
            self.assertEqual(activity.indexed_ids(self.root, '42'), {'other'})
            shutil.rmtree(duplicate)
            w.sweep()
            self.indexed('same')
            self.manager.append_event('same', 'observation')
            w.sweep()
            self.indexed('same')
            self.assertEqual([c.args[2] for c in refresh.call_args_list], [['same']] * 3)

    def test_runner_and_publication_survive_optional_component_failure(self):
        with patch.object(worker, 'start', side_effect=RuntimeError('secret')), self.assertLogs('praxis-life') as logs:
            with service.runner() as store:
                self.assertIsNotNone(store)
        self.assertNotIn('secret', str(logs.output))
        with patch.object(run_manager, '_activity_notice', side_effect=RuntimeError('secret')), \
             self.assertLogs('run_manager') as logs:
            self.publish('safe')
        self.assertNotIn('secret', str(logs.output))
        self.assertEqual(self.manager.manifest('safe')['status'], 'done')

    def test_operator_approval_cannot_hold_shutdown(self):
        import fcntl
        self.access('on')
        with worker._discovery_directory(self.root / '.state') as operator:
            with service.runner() as store:
                w = store._activity_worker
                fcntl.flock(operator, fcntl.LOCK_EX)
                try:
                    w.stop.set()
                    w.thread.join(3)
                    self.assertFalse(w.thread.is_alive())
                finally:
                    fcntl.flock(operator, fcntl.LOCK_UN)
        with service._lease(self.root, offline=True):
            pass

    def test_grant_read_io_error_is_not_a_revocation(self):
        self.access('on')
        self.publish('eligible')
        read = activity.read_evidence_bytes
        calls = []
        def flaky(path, **kw):
            calls.append(path)
            if len(calls) <= 2:
                raise OSError(5, 'synthetic read failure')
            return read(path, **kw)
        with patch.object(activity, 'read_evidence_bytes', flaky), patch.object(worker, '_RETRY', 0.02), service.runner() as store:
            self.indexed('eligible')
            self.assertTrue(store._activity_worker.thread.is_alive())
            self.assertGreater(len(calls), 2)

    def test_strict_manifest_probe_and_manual_failure_cannot_strand_a_run(self):
        self.access('on')
        self.publish('one')
        w = worker._Worker(self.root, '42', activity.permission(self.root, '42'))
        stat = os.stat
        def faulty(name, **kwargs):
            if name == 'manifest.json' and 'dir_fd' in kwargs:
                raise OSError(5, 'temporary failure')
            return stat(name, **kwargs)
        # Direct a one-shot I/O fault at lookup, not the preceding sweep stamp.
        import forks_runs
        lookup = forks_runs._unique_manifest
        def failed(*args):
            with patch.object(os, 'stat', faulty):
                return lookup(*args)
        with patch.object(forks_runs, '_unique_manifest', failed):
            w.sweep()
            self.assertTrue(w.retry)
        w.sweep()
        self.indexed('one')
        for args in (['--run', 'one'], ['--all']):
            with patch.object(forks_runs, '_unique_manifest', failed), redirect_stdout(io.StringIO()):
                code = activity.main(['--base', str(self.base), '--owner-id', '42', *args])
                self.assertEqual(code, 1)
            w.sweep()
            self.indexed('one')

    def test_same_named_regular_file_in_another_bucket_is_not_a_manifest(self):
        self.access('on')
        self.publish('one')
        extra = self.manager.root / '1900-01' / 'one'
        extra.parent.mkdir()
        extra.write_text('fixture', encoding='ascii')
        w = worker._Worker(self.root, '42', activity.permission(self.root, '42'))
        w.sweep()
        self.indexed('one')
        extra.unlink()
        w.sweep()
        self.indexed('one')
