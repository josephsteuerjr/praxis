"""Synthetic Activity races: lost membership is not proof of ineligibility."""
from contextlib import ExitStack
import errno
import os
from pathlib import Path
import shutil
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import forks_activity as activity
import forks_activity_worker as worker
import forks_runs as runs
from run_context import RunContext
import run_manager


class Enrollment(unittest.TestCase):
    def test_notice_not_installed_while_initial_permission_unknown(self):
        for grant in ('', 'grant'):
            with self.subTest(grant=grant), patch.object(worker, 'activity') as api, \
                    patch.object(worker.social, 'owner_id', return_value='42'), \
                    patch.object(run_manager, '_activity_notice', None), \
                    patch.object(worker, '_inventory', return_value=({}, True)) as inventory, ExitStack() as stack:
                entered, release, ready = threading.Event(), threading.Event(), threading.Event()
                caller = threading.current_thread()
                def permission(*args):
                    if threading.current_thread() is caller:
                        raise OSError(errno.EIO, 'fixture')
                    entered.set()
                    release.wait(5)
                    return grant
                api.permission.side_effect = permission
                api.indexed_ids.return_value = set()
                api.mark.side_effect = lambda *args: ready.set() if args[-1] == 'caught_up' else None
                store = SimpleNamespace(_stack=stack, root=Path('fixture/memory'))
                worker.start(store)
                w = store._activity_worker
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertIsNone(run_manager._activity_notice)
                    inventory.assert_not_called()
                finally:
                    release.set()
                if grant:
                    self.assertTrue(ready.wait(5))
                    self.assertEqual(run_manager._activity_notice, w.notice)
                else:
                    w.thread.join(5)
                    self.assertFalse(w.thread.is_alive())
                    self.assertIsNone(run_manager._activity_notice)
                    inventory.assert_not_called()
                    api.mark.assert_not_called()
                    api.indexed_ids.assert_not_called()


@unittest.skipUnless(os.name == 'posix', 'Linux SQLite and POSIX evidence reads')
class Reconciliation(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / 'memory'
        self.root.mkdir()
        self.m = run_manager.RunManager(self.base)
        activity.access(self.root, '42', 'on')
        self.w = worker._Worker(self.root, '42', activity.permission(self.root, '42'))

    def publish(self, rid, *, window=False, owner='42'):
        if window:
            from test_activity_scope import ActivityScope
            context = ActivityScope().document()
            channel = dict(kind='task_window', principal_id='praxis:self')
        else:
            context = 'fixture'
            channel = dict(kind='chat_turn', principal_id=owner, origin_chat_id=owner, delivery_chat_id=owner)
        self.m.create(RunContext.create(run_id=rid, goal='fixture', scope='owner', **channel), context)
        self.m.transition(rid, 'running')
        self.m.transition(rid, 'done')
        return self.m.path(rid)

    def check_recovery(self, rid):
        self.assertTrue(self.w.retry)
        self.assertNotIn(rid, activity.indexed_ids(self.root, '42'))
        expected = activity.facts.load(self.base, '42', rid)[1]['version']
        with patch.object(activity.facts, 'load', wraps=activity.facts.load) as load:
            for _ in range(3):
                self.w.sweep()
                self.assertFalse(self.w.retry)
                with activity._index(self.root, '42') as db:
                    self.assertEqual(db.execute('SELECT version FROM run WHERE id=?', (rid,)).fetchall(), [(expected,)])
            self.assertEqual([call.args[2] for call in load.call_args_list], [rid])

    def test_only_run_folder_gone_during_load_initial_and_late_publication(self):
        self.publish('neighbor')
        folder = self.publish('one')
        load = activity.facts.load
        def transient(base, owner, rid):
            if rid != 'one':
                return load(base, owner, rid)
            hidden = folder.rename(self.base / 'hidden')
            try:
                return load(base, owner, rid)
            finally:
                hidden.rename(folder)
        for late in (False, True):
            if late:
                self.m.append_event('one', 'observation')
            stamp = worker._stamp(self.m.root, folder.parent.name, 'one')
            with patch.object(activity.facts, 'load', transient):
                self.w.sweep()
            self.assertEqual(worker._stamp(self.m.root, folder.parent.name, 'one'), stamp)
            self.assertEqual(activity.indexed_ids(self.root, '42'), {'neighbor'})
            self.check_recovery('one')

    def test_missing_after_lookup_and_at_final_window_check(self):
        self.publish('window', window=True)
        real_open = os.open
        # ENOENT on the final component after discovery, including the final
        # recheck following the separate context read for a private window.
        for member, nth in [('manifest.json', 1), ('events.jsonl', 1), ('context.md', 1), ('events.jsonl', 3)]:
            with self.subTest(member=member, nth=nth):
                self.m.append_event('window', 'observation')
                seen = 0
                def missing(name, *args, **kw):
                    nonlocal seen
                    if name == member:
                        seen += 1
                        if seen == nth:
                            raise FileNotFoundError(errno.ENOENT, 'fixture', name)
                    return real_open(name, *args, **kw)
                with patch.object(os, 'open', missing):
                    self.w.sweep()
                self.assertEqual(seen, nth)
                self.check_recovery('window')

    def test_gone_at_final_membership_check_and_no_runs_root(self):
        folder = self.publish('window', window=True)
        check = runs._stable
        calls = 0
        def transient(snapshot):
            nonlocal calls
            calls += 1
            if calls == 1:
                return check(snapshot)
            hidden = folder.rename(self.base / 'hidden')
            try:
                return check(snapshot)
            finally:
                hidden.rename(folder)
        with patch.object(runs, '_stable', transient):
            self.w.sweep()
        self.assertEqual(calls, 2)
        self.check_recovery('window')
        self.m.append_event('window', 'observation')
        load = activity.facts.load
        def no_root(*args):
            hidden = self.m.root.rename(self.base / 'hidden')
            try:
                return load(*args)
            finally:
                hidden.rename(self.m.root)
        with patch.object(activity.facts, 'load', no_root):
            self.w.sweep()
        self.check_recovery('window')

    def test_stable_gaps_duplicate_and_ineligible_not_requeued(self):
        removed = self.publish('gone')
        self.w.sweep()
        shutil.rmtree(removed)
        self.publish('foreign', owner='43')
        other = self.m.root / '1900-01'
        shutil.copytree(self.publish('dup'), other / 'dup')
        (self.publish('manifest') / 'manifest.json').unlink()
        (self.publish('window', window=True) / 'context.md').unlink()
        (self.publish('wal') / 'events.jsonl').unlink()
        (other / 'wal').mkdir()
        (other / 'wal' / 'events.jsonl').touch()  # unrelated orphan
        self.w.sweep()
        self.assertFalse(self.w.retry)
        self.assertFalse(activity.indexed_ids(self.root, '42'))
        with patch.object(activity, 'refresh', wraps=activity.refresh) as refresh:
            self.w.sweep()
            refresh.assert_not_called()

    def test_only_copy_in_another_bucket_at_final_check(self):
        folder = self.publish('one')
        other = self.m.root / '1900-01'
        other.mkdir()
        original = runs._stable
        def move(snapshot):
            target = folder.rename(other / 'one')
            try:
                return original(snapshot)
            finally:
                target.rename(folder)
        with patch.object(runs, '_stable', move):
            self.w.sweep()
        self.check_recovery('one')

    def test_receipt_hidden_with_its_run_is_not_a_permanent_miss(self):
        from test_activity_transport import ActivityTransport
        case = ActivityTransport()
        self.addCleanup(case.doCleanups)
        case.setUp()
        import memory_life as life
        from test_forks_navigation import lookup
        life.record_message('42', 'Praxis: marzipan', actor='Praxis', direction='out', is_dm=True,
                            source_id='81', ts=81., dedupe_key='telegram:42:81:out')
        message, = lookup(corpus='history', action='search', mode='fts', query='marzipan')['results']
        case.boundary('42')
        root = case.turn.tmp / 'memory'
        w = worker._Worker(root, '42', activity.permission(root, '42'))
        read = activity.facts._receipt
        def moved(directory, *args):
            hidden = directory.rename(case.turn.tmp / 'hidden')
            try:
                return read(directory, *args)
            finally:
                hidden.rename(directory)
        with patch.object(activity.facts, '_receipt', moved):
            w.sweep()
        self.assertTrue(w.retry)
        w.sweep()
        with activity._index(root, '42') as db:
            self.assertEqual(db.execute("SELECT run_id,mid FROM message WHERE direction='out'").fetchall(),
                             [(case.rid, 81)])
        hit, = case.read('follow', address=message['address'], version=message['version'])
        self.assertEqual((hit['run_id'], hit['relation']), (case.rid, 'reply_receipt'))
        shutil.rmtree(case.turn.manager.path(case.rid) / 'results')
        w.sweep()
        self.assertFalse(w.retry)
        with patch.object(activity.facts, 'load', side_effect=AssertionError):
            w.sweep()

    def test_no_retry_thread_for_unconfigured_owner(self):
        with patch.object(worker.social, 'owner_id', return_value='0'), ExitStack() as stack:
            store = SimpleNamespace(_stack=stack, root=self.root)
            worker.start(store)
            self.assertFalse(hasattr(store, '_activity_worker'))
