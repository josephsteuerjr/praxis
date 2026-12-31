"""HTTP-only view caching: bounded staleness, isolation and control invalidation."""
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys,tempfile,threading,time,unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent))
from deskd import forge_snapshot as view
from deskd import forge_reader


def page(status='stop_pending'):
    return {'active':[{'id':'task','goal':'fixture','observed_at':'original-observation',
             'agents':[{'id':'worker','status':status,'liveness':{'state':'exited'},
                        'private_payload':'DO-NOT-INLINE','request_ref':{'kind':'request','sha256':'a'*64}}]}],
            'recent':[],'next_cursor':None}


class Snapshots(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);view.invalidate();self.addCleanup(view.invalidate)

    def test_idle_unknown_worker_remains_visible_without_repeated_tree_scan(self):
        value=page()
        with patch.object(forge_reader,'activity',return_value=value) as read,patch.object(view.time,'monotonic',return_value=100):
            first=view.activity(self.root);first['active'].clear()
            second=view.activity(self.root)
            self.assertEqual(read.call_count,1)
            self.assertEqual(second,page())
            self.assertEqual(second['active'][0]['observed_at'],'original-observation')
            self.assertEqual(view.interval(second),10)

    def test_active_worker_refreshes_after_one_second_and_idle_after_ten(self):
        for state,ttl in [('running',1),('queued',1),('stop_pending',10)]:
            with self.subTest(state=state):
                view.invalidate()
                with patch.object(forge_reader,'activity',side_effect=lambda *a:page(state)) as read,patch.object(view.time,'monotonic',return_value=100) as clock:
                    view.activity(self.root)
                    clock.return_value=100+ttl-.01;view.activity(self.root)
                    self.assertEqual(read.call_count,1)
                    clock.return_value=100+ttl;view.activity(self.root)
                    self.assertEqual(read.call_count,2)

    def test_scope_pagination_and_phone_redaction_do_not_share_wrong_views(self):
        with patch.object(forge_reader,'activity',side_effect=lambda *a:copy.deepcopy(page())) as read:
            view.activity(self.root,20,'');view.activity(self.root,21,'')
            view.activity(self.root,20,'cursor');view.activity(self.root/'other',20,'')
            limited=view.phone_activity(self.root,20,'')
            self.assertEqual(read.call_count,4)
            unit=limited['active'][0]['agents'][0]
            self.assertNotIn('private_payload',unit);self.assertEqual(unit['request_ref']['sha256'],'a'*64)
            self.assertIn('private_payload',view.activity(self.root)['active'][0]['agents'][0])

    def test_errors_retry_and_invalidation_during_build_does_not_reinstall_old_cache(self):
        with patch.object(forge_reader,'activity',side_effect=forge_reader.ReadError('unreadable')):
            with self.assertRaises(forge_reader.ReadError):view.activity(self.root)
        def during_read(*args):view.invalidate();return page()
        with patch.object(forge_reader,'activity',side_effect=during_read) as read:
            view.activity(self.root);view.activity(self.root)
            self.assertEqual(read.call_count,2)
        with patch.object(forge_reader,'activity',return_value=page()) as read:
            view.activity(self.root);view.invalidate();view.activity(self.root)
            self.assertEqual(read.call_count,2)

    def test_concurrent_views_coalesce_and_storage_is_bounded(self):
        entered=threading.Event();release=threading.Event();calls=[]
        def read(*args):
            calls.append(1);entered.set();self.assertTrue(release.wait(5));return page()
        with patch.object(forge_reader,'activity',side_effect=read),ThreadPoolExecutor(max_workers=3) as pool:
            futures=[pool.submit(view.activity,self.root) for _ in range(3)]
            self.assertTrue(entered.wait(5));release.set()
            self.assertTrue(all(f.result(timeout=5)==page() for f in futures))
        self.assertEqual(len(calls),1)
        with patch.object(forge_reader,'activity',return_value=page()):
            for index in range(view._LIMIT+10):view.activity(self.root,20,str(index))
        self.assertLessEqual(len(view._entries),view._LIMIT)


class Activity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.tasks = self.root / 'memory/.forge/tasks'

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')

    def unit(self, task_id, unit_id, *, status='running', result=None, life=None,
             age=0, family='agents', stop=None):
        task = self.tasks / task_id
        self.put(task / 'task.json', {'id': task_id, 'status': 'done'})
        folder = task / family / unit_id
        ident = {'pid': 42, 'birth': 'fixture-birth'}
        self.put(folder / 'request.json', {'id': unit_id, 'task_id': task_id, 'status': status,
                                           'supervisor_pid': 42, 'process_identity': ident})
        if result is not None:
            self.put(folder / 'result.json', result)
        if life is not None:
            self.put(folder / 'liveness.json', {'schema': 1, 'unit_id': unit_id, 'task_id': task_id,
                                               'supervisor_pid': 42, 'process_identity': ident,
                                               'state': life, 'observed_at': (datetime.now(timezone.utc)
                                                                            - timedelta(seconds=age)).isoformat()})
        if stop is not None:
            self.put(folder / 'stop.json', {'state': stop})

    def test_child_custody_projects_current_parent_without_changing_original_request(self):
        task = 'code-custody'
        self.unit(task, 'agent-old', result={'status': 'error'})
        self.unit(task, 'agent-next', status='queued')
        self.unit(task, 'agent-child', result={'status': 'done'})
        agents = self.tasks / task / 'agents'
        child = agents / 'agent-child' / 'request.json'
        self.put(child, {'id': 'agent-child', 'task_id': task, 'parent_unit_id': 'agent-old'})
        self.put(agents / 'agent-next' / 'request.json', {'id': 'agent-next', 'task_id': task,
                 'child_custody_from': 'agent-old', 'child_custody_id': 'binding', 'status': 'queued'})
        raw = child.read_bytes()

        def display():
            return next(row for row in forge_reader.task_detail(self.root, task)['agents']
                        if row['id'] == 'agent-child')

        self.assertEqual(display()['parent_unit_id'], 'agent-old')
        receipt = {'schema': 1, 'task_id': task, 'from_unit_id': 'agent-old', 'to_unit_id': 'agent-next',
                   'custody_id': 'binding', 'generation': 'fixture'}
        link = agents / 'agent-old' / 'child-custody.json'
        self.put(link, receipt)
        observed = display()
        self.assertEqual(observed['parent_unit_id'], 'agent-next')
        self.assertEqual(observed['original_parent_unit_id'], 'agent-old')
        self.assertEqual(child.read_bytes(), raw)
        self.assertNotIn('_custody_request', observed)
        self.put(link, dict(receipt, custody_id='unbound'))
        observed = display()
        self.assertEqual(observed['parent_unit_id'], 'agent-old')
        self.assertTrue(observed['ancestry_unknown'])

    def test_exited_model_retry_is_unresolved_but_bound_child_wait_is_retained(self):
        task = 'code-dead-model'
        self.unit(task, 'agent-retry', life='exited')
        self.unit(task, 'agent-parent', life='exited')
        agents = self.tasks / task / 'agents'
        self.put(agents / 'agent-retry' / 'progress.json', {'phase': 'waiting', 'generation': 'model'})
        self.put(agents / 'agent-parent' / 'progress.json', {
            'phase': 'tool', 'tool': 'delegate', 'generation': 'child', 'call_id': 'wait-1'})
        self.put(agents / 'agent-parent' / 'handoff.json', {'state': 'waiting', 'child_unit_id': 'agent-child',
            'wait': {'generation': 'child', 'call_id': 'wait-1'}})
        row = forge_reader.task_detail(self.root, task)
        self.assertEqual(row['activity_counts'], {'running': 0, 'waiting': 1, 'unresolved': 1})
        statuses = {unit['id']: unit['status'] for unit in row['agents']}
        self.assertEqual(statuses, {'agent-retry': 'unknown', 'agent-parent': 'waiting'})

    def test_terminal_workers_stay_in_paginated_history_with_finish_reasons(self):
        self.unit('code-stalled', 'agent-a', result={'status': 'stalled', 'stop_reason': 'end_turn',
                                                     'iters_used': 50, 'iters_max': 50})
        self.unit('code-timedout', 'agent-b', result={'status': 'timed_out'})
        page = forge_reader.activity(self.root, limit=1)
        self.assertEqual(page['active'], [])
        self.assertIsNotNone(page['next_cursor'])
        tail = forge_reader.activity(self.root, limit=1, cursor=page['next_cursor'])
        history = {row['id']: row for row in page['recent'] + tail['recent']}
        self.assertEqual(history['code-stalled']['agents'][0]['finish_reason'], 'iteration_limit')
        self.assertEqual(history['code-timedout']['agents'][0]['finish_reason'], 'timeout')
        self.assertIsNone(tail['next_cursor'])

    def test_model_failure_shows_saved_continuation_in_history(self):
        task = 'code-model'
        self.unit(task, 'agent-empty', result={'status': 'error', 'stop_reason': 'empty_response',
                                             'continuation_available': True})
        self.unit(task, 'agent-legacy-cut', result={'status': 'stalled', 'stop_reason': 'max_tokens'})
        page = forge_reader.activity(self.root)
        self.assertEqual(page['active'], [])
        units = {unit['id']: unit for unit in page['recent'][0]['agents']}
        self.assertEqual(units['agent-empty']['finish_reason'], 'empty_response')
        self.assertIs(units['agent-empty']['continuation_available'], True)
        self.assertEqual(units['agent-legacy-cut']['finish_reason'], 'max_tokens')
        self.assertIs(units['agent-legacy-cut']['continuation_available'], False)

    def test_only_confirmed_processes_run_and_unknowns_stay_visible(self):
        task = 'code-mixed'
        self.unit(task, 'agent-alive', life='alive')
        self.unit(task, 'agent-stale', life='alive', age=25)
        self.unit(task, 'agent-partial', result={'status': 'running'}, life='exited')
        self.unit(task, 'agent-queued', status='queued')
        self.unit(task, 'agent-done', result={'status': 'done'}, life='alive')
        self.unit(task, 'agent-stopping', result={'status': 'done'}, life='exited', stop='unresolved')
        self.unit(task, 'proc-unknown', family='processes', life='exited')
        page = forge_reader.activity(self.root)
        self.assertEqual(len(page['active']), 1)
        row = page['active'][0]
        self.assertEqual(row['activity_counts'], {'running': 1, 'waiting': 1, 'unresolved': 4})
        self.assertEqual({unit['id']: unit['status'] for unit in row['agents']}, {
            'agent-alive': 'running', 'agent-stale': 'unknown', 'agent-partial': 'unknown',
            'agent-queued': 'queued', 'agent-done': 'done', 'agent-stopping': 'stop_pending',
        })
        self.assertEqual([unit['id'] for unit in row['recovery_units']], ['proc-unknown'])


if __name__=='__main__':unittest.main()
