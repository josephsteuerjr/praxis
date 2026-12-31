"""Synthetic profile, Linux runner and real local agent dispatch. No provider or Telegram."""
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
import test_forks_navigation as nav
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


@unittest.skipUnless(os.name == 'posix', 'runner process')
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
        with patch.object(activity_ram, 'safe_evidence_stream', side_effect=FileNotFoundError):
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
        self.assertEqual(history.db.execute('SELECT count(*) FROM life').fetchone(), (2,))
        list(history.walk())
        self.assertFalse(history.status()['partial'])
        self.assertEqual(history.db.execute('SELECT min(record_id),count(*) FROM life').fetchone(), (first_id,3))

    def test_manifest_and_wal_gaps_survive_clean_file_scan(self):
        import bench_activity_ram
        path = bench_activity_ram._build(self.tmp, 0)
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
        # Same socket EOF as os._exit(42), but the test retains custody to reap.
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
            worker = subprocess.Popen([sys.executable, '-IBS', '-c', script, os.path.dirname(file),
                                       file, str(child.fileno()), str(self.tmp), '60', '3072'],
                                      pass_fds=(child.fileno(),))
            child.close()
            try:
                activity_service._send(parent, dict(action='sql', query='SELECT 1'))
                self.assertEqual(activity_service._receive(parent).get('reason'), 'activity_busy')
                parent.close()
                self.assertEqual(worker.wait(timeout=3), 0)
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.wait()

    def test_service_lifecycle_including_cancel(self):
        self._msg(1, 'one')
        self.enterContext(patch.object(agent, 'BASE', self.tmp))
        self.enterContext(patch.dict(os.environ, PRAXIS_ACTIVITY_RAM='1'))
        with forks_service.runner():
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
        with forks_service.runner():
            next_client = activity_service.current(self.tmp)
            wait_for(next_client)
            self.assertFalse(next_client.ask(action='sql', query='SELECT 1', version=cut['version'])['ok'])
            self.assertEqual(next_client.ask(action='sql', query='SELECT count(*) FROM life')['rows'], [[2]])
        self.assertFalse(list(self.tmp.rglob('*.sqlite*')))

    def test_choose_full_scan_and_drop_ram(self):
        self._msg(1, 'lighthouse')
        self.enterContext(patch.object(agent, 'BASE', self.tmp))
        self.enterContext(patch.dict(os.environ, PRAXIS_ACTIVITY_RAM='choice'))
        with forks_service.runner():
            c = activity_service.current(self.tmp)
            self.assertIsNotNone(c)
            self.assertTrue(c.ask(action='schema')['tables']['life'])
            self.assertEqual(c.ask(action='status')['coverage']['phase'], 'dormant')
            self.assertIsNone(c.process)
            sql = dict(action='sql',query='SELECT count(*) FROM life')
            self.assertEqual(c.ask(**sql)['reason'], 'activity_warming')
            wait_for(c)
            self.assertEqual(c.ask(**sql)['rows'], [[1]])
            self.assertFalse(c.ask(action='status')['periodic'])
            self._msg(2,'two')
            wait_for(c,c.ask(action='refresh')['requested_pass'])
            self.assertEqual(c.ask(**sql)['rows'], [[2]])
            version = c.ask(**sql)['version']
            proc = c.process
            self.assertTrue(c.ask(action='stop')['stopped'])
            self.assertIsNotNone(proc.poll())
            self.assertEqual(c.ask(**sql,version=version)['reason'],'history_changed_repeat_query')
            self.assertIsNone(c.process)
            self.assertTrue(c.ask(action='start')['periodic'])
            wait_for(c)
            self.assertTrue(c.ask(action='status')['periodic'])
            self.assertEqual(c.ask(**sql)['rows'], [[2]])
            proc = c.process
        self.assertIsNotNone(proc.poll())
        self.assertFalse(c.ask(action='start')['ok'])
        with forks_service.runner():
            self.assertIsNone(activity_service.current(self.tmp).process)

    def test_group_model_reads_private_run_via_pointer_and_native(self):
        for pointers in ('on', 'off'):
            with self.subTest(pointers=pointers):
                self._exercise(pointers)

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
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertTrue(pool.submit(client.ask, action='refresh').result()['restarted'])
            wait_for(client)
            self.assertFalse(client.ask(action='sql', query='SELECT 1', version=cut)['ok'])
            self.assertEqual(client.ask(action='sql', query='SELECT count(*) FROM life')['rows'], [[1]])
        self.assertEqual(client.ask(action='refresh')['reason'], 'activity_stopped')
        self.assertEqual(client.process.returncode, 0)

    def _exercise(self, pointers):
        import test_group_compact_roundtrip as flow
        group = flow.OrdinaryGroupCompact()
        group.setUp()
        try:
            import memory_life as ml
            base = ml.BASE
            mgr = run_manager.RunManager(base)
            ctx = run_context.RunContext.create(kind='chat_turn', goal='earlier', principal_id='42',
                scope='owner', origin_chat_id='42', delivery_chat_id='42')
            mgr.create(ctx, 'fixture')
            rid = ctx.run_id
            mgr.transition(rid, 'running')
            mgr.start_tool(rid, 'a', 'work', {'goal': '[private] driftwood'})
            ref = mgr.store_result(rid, 'found-it', call_id='a', name='work')
            mgr.transition(rid, 'done')
            calls, errors = [], []
            def provider(role, *, messages, tools, system, **kw):
                calls.append(len(calls)+1)
                def hand(cid, **args):
                    if pointers == 'on':
                        return nav.call(cid, 'call', name='activity_sql', args_json=json.dumps(args))
                    return nav.call(cid, 'activity_sql', **args)
                try:
                    if len(calls) == 1:
                        self.assertNotIn('driftwood', str(messages))
                        self.assertIn('activity_sql', str((tools,system)))
                        return hand('warm', action='refresh')
                    if len(calls) == 2:
                        self.assertEqual(nav.result(messages,'warm')['requested_pass'],1)
                        wait_for(client)
                        return hand('q', action='sql', query="SELECT run_id,result_id FROM attempt WHERE tool='work'")
                    if len(calls) == 3:
                        page = nav.result(messages, 'q')
                        self.assertEqual(page['rows'], [[rid, ref['result_id']]], page)
                        return hand('r', action='result', run_id=page['rows'][0][0], result_id=page['rows'][0][1])
                    self.assertEqual(nav.result(messages, 'r')['text'], 'found-it')
                except Exception as exc:
                    errors.append(exc)
                return nav.call('close', 'end_turn', outcome='done')
            with patch.object(agent, 'BASE', base), patch.object(agent, '_RUN_MANAGER', mgr), \
                    patch.dict(os.environ, PRAXIS_TOOLS_POINTERS=pointers), \
                    activity_service.running(base, lazy=True) as client, patch.object(agent.llm, 'chat', provider):
                self.assertIsNone(client.process)
                group._msg(2, 'Hello')
                ml.record_message(ROOM, 'Praxis: Hi', actor='Praxis', direction='out',
                                  source_id='3', ts=3., is_dm=False)
                group._msg(5, 'Check?')
                group.turn(5, 'Check?')
                if errors:
                    raise errors[0]
                self.assertEqual(calls, [1,2,3,4])
                seen = [e['result'].get('projection') for key in mgr.run_ids() if key != rid
                        for e in mgr.events(key, strict=True) if e['kind']=='tool_result' and e['name']=='activity_sql']
                self.assertEqual(seen, ['memory_navigate']*3)
        finally:
            group.doCleanups()
            group.tearDown()
