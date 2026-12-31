"""Synthetic profile and local runner subprocess. No provider or Telegram."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import socket
import threading
import time
import unittest
from unittest.mock import patch

import activity_ram
import activity_service
import agent
import forks_service
import run_context
import run_manager
import step_control

from test_coverage_vs_current import Base, ROOM, OTHER


def wait_for(client, n=1):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        response = client.ask(action='status')
        if not response['ok']:
            raise AssertionError(response)
        status = response['coverage']
        if status['passes'] >= n:
            return status
        time.sleep(0.01)
    raise AssertionError('no completed pass')


class Integration(Base):
    def history(self):
        history = activity_ram.History(self.tmp)
        self.addCleanup(history.close)
        list(history.walk())
        return history

    def test_exact_record_recovery_and_incremental_update(self):
        self._msg(1, 'lighthouse')
        history = self.history()
        stmt = 'SELECT record_id, original(record_id) FROM life ORDER BY record_id'
        first = history.ask('sql', stmt)
        self.assertTrue(first['ok'], first)
        self.assertIn('lighthouse', first['rows'][0][1])
        list(history.walk())
        self.assertEqual(history.status()['loaded'], 0)
        self._msg(2, 'two')
        list(history.walk())
        second = history.ask('sql', stmt)
        self.assertEqual(first['rows'], second['rows'][:1])
        self.assertEqual(len(second['rows']), 2)
        self.assertFalse(history.ask('sql', stmt, version=first['version'])['ok'])
        path, = (self.tmp/'memory/life/events').glob('*.jsonl')
        old = path.read_bytes()
        path.write_bytes(old.replace(b'lighthouse', b'steamships') + b'{')
        self.assertFalse(history.ask('sql', stmt)['ok'])
        list(history.walk())
        self.assertEqual(history.status()['row_errors'], 1)
        self.assertIn('steamships', history.ask('sql', stmt)['rows'][0][1])
        path.write_bytes(old)
        list(history.walk())
        self.assertFalse(history.status()['partial'])
        with patch.object(history, '_open', side_effect=FileNotFoundError):
            path.touch()
            list(history.walk())
            self.assertTrue(history.status()['partial'])
            self.assertEqual(history.ask('sql', stmt)['rows'], [])
        list(history.walk())
        self.assertEqual(len(history.ask('sql', stmt)['rows']), 2)
        path.unlink()
        list(history.walk())
        self.assertEqual(history.ask('sql', stmt)['rows'], [])
        self.assertEqual(history.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_busy_warmup_does_not_read_an_open_transaction(self):
        self._msg(1, 'lighthouse')
        opened, release = threading.Event(), threading.Event()
        original = activity_ram.History._record
        def delayed(*args):
            original(*args)
            opened.set()
            release.wait(10)
        parent, child = socket.socketpair()
        parent.settimeout(4)
        with patch.object(activity_ram.History, '_record', delayed), child, parent:
            thread = threading.Thread(target=activity_service._serve, args=(child,self.tmp,60))
            thread.start()
            def ask(action, **kw):
                activity_service._send(parent, dict(action=action, **kw))
                return activity_service._receive(parent)
            try:
                self.assertTrue(opened.wait(4))
                self.assertTrue(ask('status')['coverage']['partial'])
                self.assertEqual(ask('sql', query='SELECT 1')['reason'], 'activity_busy')
                self.assertEqual(ask('refresh')['requested_pass'], 2)
                release.set()
                until = time.monotonic() + 5
                while ask('status')['coverage']['passes'] < 2:
                    self.assertLess(time.monotonic(), until)
                self.assertEqual(ask('sql', query='SELECT count(*) FROM life')['rows'], [[1]])
            finally:
                release.set()
                parent.shutdown(socket.SHUT_RDWR)
                thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_growing_log_keeps_verified_prefix_only(self):
        self._msg(1, 'first')
        history = self.history()
        first_id = history.db.execute('SELECT record_id FROM life').fetchone()[0]
        self._msg(2, 'second')
        record = history._record
        def append(*args):
            record(*args)
            if args[1].startswith('memory/life/events/') and args[3] == 2:
                self._msg(3, 'third')
        with patch.object(history, '_record', append):
            list(history.walk())
        self.assertTrue(history.status()['partial'])
        self.assertEqual(history.db.execute('SELECT count(*) FROM life').fetchone(),
                         (0,) if os.name == 'nt' else (2,))  # strict handle checks discard a moving file
        list(history.walk())
        self.assertFalse(history.status()['partial'])
        self.assertEqual(history.db.execute('SELECT count(*) FROM life').fetchone(), (3,))
        if os.name != 'nt':
            self.assertEqual(history.db.execute('SELECT min(record_id) FROM life').fetchone(), (first_id,))

    def test_manifest_and_wal_gaps_survive_clean_file_scan(self):
        path = self.tmp / 'memory/runs/2026-01/fixture-000000'
        path.mkdir(parents=True)
        context = dict(run_id=path.name, kind='task_window', scope='owner')
        (path/'manifest.json').write_text(json.dumps(dict(context=context, event_seq=1, status='done')))
        (path/'events.jsonl').write_text(json.dumps(dict(run_id=path.name, seq=1,
            kind='model_completed', at='2026-01-01T00:00:00Z'))+'\n')
        hist = self.history()
        self.assertFalse(hist.status()['partial'])
        wal = path / 'events.jsonl'
        data = wal.read_bytes()
        wal.unlink()
        list(hist.walk())
        self.assertTrue(hist.status()['partial'])
        self.assertEqual(hist.status()['last_pass_gaps']['run_gap'], 1)
        wal.write_bytes(data)
        (path/'manifest.json').unlink()
        list(hist.walk())
        self.assertEqual(hist.status()['last_pass_gaps']['orphan_journal'], 1)

    def test_independent_traces_with_rotated_calls(self):
        rows = {'.state/llm_calls.jsonl.1': dict(run='a', ok=False, retries=2),
                '.state/llm_calls.jsonl': dict(run='a', ok=True, cached=36),
                'desires/events.jsonl': dict(desire_id='d',run_id='a'),
                '.forge/tasks/demo/usage-ledger.jsonl': dict(task_id='demo', unit_id='worker'),
                '.forge/tasks/demo/mailbox.jsonl': dict(message='a'*300),
                '.forge/tasks/demo/coordinator-checkpoints/000001.json': dict(revision=1),
                '.forge/tasks/demo/coordinator-checkpoints/000002.json': dict(revision=2),
                '.state/social_pulse.json': dict(status='paused'),
                'self/observations.jsonl': dict(id='self', text='marina')}
        for key, data in rows.items():
            path = self.tmp / 'memory' / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data)+'\n')
        history = self.history()
        self.assertFalse(history.status()['partial'])
        self.assertEqual(history.ask('sql', 'SELECT ok,cached,retries FROM model_call ORDER BY ok')['rows'],
                         [[0,None,2],[1,36,None]])
        self.assertEqual(history.ask('sql', 'SELECT count(*) FROM trace')['rows'], [[9]])
        self.assertEqual(history.ask('sql', "SELECT count(*) FROM trace WHERE task_id='demo'")['rows'], [[4]])
        self.assertEqual(history.ask('sql', "SELECT json_extract(original(record_id),'$.text') FROM trace WHERE stream='self'")['rows'], [['marina']])

    def test_missing_artifact_context_and_recap(self):
        mgr = run_manager.RunManager(self.tmp)
        ctx = run_context.RunContext.create(kind='chat_turn', goal='synthetic', principal_id='42', scope='owner')
        mgr.create(ctx, 'fixture')
        rid = ctx.run_id
        mgr.transition(rid, 'running')
        artifact = mgr.store_artifact(rid, b'pixel', name='one.png')
        mgr.transition(rid, 'done')
        mgr.write_recap(rid, 'one')
        hist = self.history()
        self.assertFalse(hist.status()['partial'])
        for path in (artifact['path'], 'context.md', 'RECAP.md'):
            with self.subTest(path=path):
                file = mgr.path(rid)/path
                data = file.read_bytes()
                file.unlink()
                list(hist.walk())
                try:
                    self.assertTrue(hist.status()['partial'])
                    self.assertEqual(hist.ask('sql', 'SELECT body_path FROM missing_body')['rows'], [[path]])
                finally:
                    file.write_bytes(data)
                    list(hist.walk())
                self.assertFalse(hist.status()['partial'])

    def test_runner_channel_lost_mid_transaction(self):
        # Same lifetime pipe EOF as os._exit(42), but the test retains custody to reap.
        import subprocess, sys
        script = """
import runpy, sys, time
sys.path.insert(0,sys.argv[1])
import activity_ram
orig = activity_ram.History._record
def hold(*args):
    orig(*args)
    time.sleep(10)
activity_ram.History._record=hold
sys.argv=sys.argv[2:]
runpy.run_path(sys.argv[0],run_name='__main__')
"""
        self._msg(1, 'long transaction')
        parent, child = socket.socketpair()
        parent.settimeout(8)
        with parent, child:
            file = os.path.abspath(activity_service.__file__)
            windows = os.name == 'nt'
            worker = subprocess.Popen([sys.executable, '-IBS', '-c', script, os.path.dirname(file),
                                       file, 'share' if windows else str(child.fileno()), str(self.tmp), '60', '3072'],
                                      stdin=subprocess.PIPE, pass_fds=() if windows else (child.fileno(),))
            try:
                if windows:
                    shared = child.share(worker.pid)
                    worker.stdin.write(len(shared).to_bytes(4,'big') + shared)
                    worker.stdin.flush()
                child.close()
                activity_service._send(parent, dict(action='sql', query='SELECT 1'))
                self.assertEqual(activity_service._receive(parent).get('reason'), 'activity_busy')
                worker.stdin.close()  # runner custody handle lost mid-transaction
                self.assertEqual(worker.wait(timeout=3), 0)
            finally:
                worker.stdin.close()
                if worker.poll() is None:
                    worker.kill()
                    worker.wait()

    def test_service_lifecycle_including_cancel(self):
        self._msg(1, 'one')
        self.enterContext(patch.object(agent, 'BASE', self.tmp))
        self.enterContext(patch.dict(os.environ, PRAXIS_ACTIVITY_RAM='1'))
        with activity_service.running(self.tmp):
            client = activity_service.current(self.tmp)
            self.assertIsNone(activity_service.current(self.tmp/'other'))
            wait_for(client)
            self.assertEqual(client.ask(action='sql', query='PRAGMA database_list')['rows'][0][2], '')
            self.assertTrue(client.ask(action='schema')['tables']['life'])
            cut = client.ask(action='sql', query='SELECT count(*) FROM life')
            self.assertEqual(cut['rows'], [[1]])
            self._msg(2, 'two')
            wanted = client.ask(action='refresh')['requested_pass']
            wait_for(client, wanted)
            self.assertEqual(client.ask(action='sql', query='SELECT count(*) FROM life')['rows'], [[2]])
            step_control.publish_cancel('run-synthetic', 'stop', base=self.tmp)
            stopped = client.ask(action='sql', query='SELECT count(*) FROM life', current_run='run-synthetic')
            self.assertEqual(stopped['reason'], 'stopped')
            self.assertTrue(client.ask(action='sql', query='SELECT 1')['ok'])
        self.assertIsNone(activity_service.current(self.tmp))
        self.assertEqual(client.process.returncode, 0)
        with activity_service.running(self.tmp):
            next_client = activity_service.current(self.tmp)
            wait_for(next_client)
            self.assertFalse(next_client.ask(action='sql', query='SELECT 1', version=cut['version'])['ok'])
            self.assertEqual(next_client.ask(action='sql', query='SELECT count(*) FROM life')['rows'], [[2]])
        self.assertFalse(list(self.tmp.rglob('*.sqlite*')))

    def test_choose_full_scan_and_drop_ram(self):
        self._msg(1, 'lighthouse')
        with activity_service.running(self.tmp, lazy=True) as c:
            self.assertIs(activity_service.current(self.tmp), c)
            self.assertTrue(c.ask(action='schema')['tables']['life'])
            status = c.ask(action='status')
            self.assertEqual(status['coverage']['phase'], 'dormant')
            self.assertNotIn('version', status)
            self.assertIsNone(c.process)
            sql = dict(action='sql', query='SELECT count(*) FROM life')
            self.assertEqual(c.ask(**sql)['reason'], 'activity_warming')
            wait_for(c)
            self.assertEqual(c.ask(**sql)['rows'], [[1]])
            self.assertFalse(c.ask(action='status')['periodic'])
            self.assertEqual(c.ask(action='start')['reason'], 'single_scan_session')
            self._msg(2, 'two')
            wait_for(c, c.ask(action='refresh')['requested_pass'])
            page = c.ask(**sql)
            self.assertEqual(page['rows'], [[2]])
            proc = c.process
            self.assertTrue(c.ask(action='stop')['stopped'])
            self.assertIsNotNone(proc.poll())
            self.assertTrue(c.ask(action='stop')['stopped'])
            self.assertEqual(c.ask(**sql, version=page['version'])['reason'], 'history_changed_repeat_query')
            self.assertIsNone(c.process)
            self.assertTrue(c.ask(action='start')['periodic'])
            wait_for(c)
            proc = c.process
            self.assertTrue(c.ask(action='start')['periodic'])
            self.assertIs(c.process, proc)
            self.assertEqual(c.ask(**sql)['rows'], [[2]])
        self.assertIsNotNone(proc.poll())
        self.assertFalse(c.ask(action='start')['ok'])
        with activity_service.running(self.tmp, lazy=True) as next_client:
            self.assertIsNone(next_client.process)

    def test_failed_launch_and_refresh_preserve_single_scan(self):
        with activity_service.running(self.tmp, lazy=True) as c:
            with patch('subprocess.Popen', side_effect=OSError):
                self.assertEqual(c.ask(action='start')['reason'], 'activity_start_failed')
            self.assertIsNone(c.process)
            self.assertEqual(c.ask(action='refresh')['requested_pass'], 1)
            wait_for(c)
            c.process.kill()
            c.process.wait(timeout=5)
            with patch('subprocess.Popen', side_effect=OSError):
                self.assertEqual(c.ask(action='refresh')['reason'], 'activity_restart_failed')
            self.assertEqual(c.ask(action='sql', query='SELECT 1')['reason'], 'activity_exited')
            restarted = c.ask(action='refresh')
            self.assertTrue(restarted['restarted'])
            self.assertFalse(restarted['periodic'])
            wait_for(c)

    def test_close_reaps_a_racing_restart(self):
        with activity_service.running(self.tmp) as c, ThreadPoolExecutor(max_workers=2) as pool:
            wait_for(c)
            c.process.kill()
            c.process.wait(timeout=5)
            launching, closing = threading.Event(), threading.Event()
            launch, interrupt = c._start, c._interrupt
            def paused_launch():
                launching.set()
                self.assertTrue(closing.wait(5))
                launch()
            def closing_now():
                interrupt()
                closing.set()
            with patch.object(c, '_start', paused_launch), patch.object(c, '_interrupt', closing_now):
                restart = pool.submit(c.ask, action='refresh')
                self.assertTrue(launching.wait(5))
                pool.submit(c.close).result(timeout=10)
                self.assertEqual(restart.result()['reason'], 'activity_stopped')
            self.assertIsNotNone(c.process.poll())
            self.assertEqual(c.ask(action='start')['reason'], 'activity_stopped')

    def test_explicit_recovery_after_worker_loss_does_not_repeat_query(self):
        self._msg(1, 'kept')
        with activity_service.running(self.tmp) as client:
            wait_for(client)
            cut = client.ask(action='status')['version']
            child = client.process
            child.kill()
            child.wait(timeout=5)
            self.assertEqual(client.ask(action='sql', query='SELECT 1')['reason'], 'activity_exited')
            self.assertIs(client.process, child)
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertTrue(pool.submit(client.ask, action='refresh').result()['restarted'])
            wait_for(client)
            self.assertFalse(client.ask(action='sql', query='SELECT 1', version=cut)['ok'])
            self.assertEqual(client.ask(action='sql', query='SELECT count(*) FROM life')['rows'], [[1]])
        self.assertEqual(client.ask(action='refresh')['reason'], 'activity_stopped')
        self.assertEqual(client.process.returncode, 0)
