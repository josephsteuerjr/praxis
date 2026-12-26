"""One ordinary case, several direct workers, real reopened files and run log."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
import hashlib
import json
import unittest
from unittest.mock import patch

import forge
import llm
import run_context
import tasks
import test_work_dispatch as fixture
import work_cases as cases
import work_dispatch as dispatch
import work_hand as hand
import work_store as store


class AllWorkers(unittest.TestCase):
    def setUp(self):
        self.fx = fx = fixture.Dispatch()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        for obj, name, path in ((forge, 'BASE', fx.base), (forge, 'TASKS_DIR', fx.base / 'forge'),
                                (forge, '_WAKE_SEEN', fx.base / 'seen.json'),
                                (tasks, 'TASKS', fx.base / 'tasks.json')):
            p = patch.object(obj, name, path)
            p.start()
            self.addCleanup(p.stop)
        self.acks = []
        fx.runner._ack_focused_forge = self.acks.append
        self.a, self.b = self.worker(1), self.worker(2)

    def worker(self, n, *, task='code-12345678', prior=None, parent='', linked=False):
        aid = f'agent-{n:08x}'
        unit = forge._unit_dir(task, 'agents', aid)
        unit.mkdir(parents=True)
        context = dict(scope='owner', run_id=prior or self.fx.source.run_id, forge_task_id=task)
        forge._atomic_json(forge._task_file(task), dict(id=task, run_context=context, linked_work=linked))
        forge._atomic_json(unit / 'request.json', dict(id=aid, parent_unit_id=parent))
        return dict(forge_task=task, forge_agent=aid)

    @staticmethod
    def complete(member, status='done', text='private result', **fields):
        tid, aid = member['forge_task'], member['forge_agent']
        path = forge._unit_dir(tid, 'agents', aid) / 'result.json'
        forge._atomic_json(path, dict(status=status, result=text, **fields))
        return dict(task_id=tid, agent_id=aid, status=status,
                    result_sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    def ready(self):
        wid = self.fx.accept(wait_for='all', workers=[self.a, self.b])
        for member in [self.a, self.b]:
            self.complete(member)
        return wid

    def test_strict_wire_one_return_for_all_in_declaration_order_not_success(self):
        fx = self.fx
        workers = [self.a, self.b] + [self.worker(n) for n in range(3, 12)]
        workers.append(self.worker(1, task='code-11223344'))  # same agent id, different task
        schema = llm._openai_strict_schema(hand.TOOL['input_schema'])
        item = schema['properties']['workers']['anyOf'][0]['items']
        self.assertEqual(set(item['required']), set(self.a))
        self.assertFalse(item['additionalProperties'])
        self.assertIn('all', schema['properties']['wait_for']['anyOf'][0]['enum'])
        args = dict.fromkeys(schema['required']) | dict(action='accept', goal='Compare', next_move='Check',
                                                       wait_for='all', workers=workers)
        with run_context.bind_run(fx.source):
            accepted = json.loads(hand.invoke('group', **args))
            self.assertTrue(accepted['ok'], accepted)
            self.assertEqual(json.loads(hand.invoke('group', **args)), accepted)
        wid = accepted['id']
        pairs = [(m['forge_task'], m['forge_agent']) for m in workers]
        self.assertEqual(dispatch.forge_pairs(), set(pairs))
        self.assertEqual(cases.forge_workers(accepted['continuity']), workers)
        receipts = [self.complete(m) for m in reversed(workers[1:])]
        other = self.worker(99)
        self.complete(other)
        fx.tick()
        self.assertEqual([x['agent_id'] for x in forge.pending_completions(False)], [other['forge_agent']])
        self.assertEqual((fx.calls, self.acks, store.card(wid)['continuity']['event']), ([], [], {}))
        receipts.append(self.complete(self.a, 'failed'))
        fx.tick()
        fx.tick()
        self.assertEqual(len(fx.calls), 1)
        rid, frame = fx.calls[0]
        self.assertIn('payload_sha256=result_sha256', frame)
        self.assertNotIn('private result', frame)
        self.assertEqual(json.loads(frame.split('\n')[-1])['event'], {'receipts': receipts[::-1]})
        self.assertEqual([tuple(x['after_forge']) for x in self.acks], pairs)
        row = store.card(wid)
        self.assertEqual((row['run_ids'], row['status']), ([rid], 'blocked'))  # no decision
        self.assertEqual(row['continuity']['consumed_forge'], [])

    def test_invalid_last_member_even_after_pending_first_never_creates_case(self):
        bad = [None, [], 'all', [self.a], [self.a, self.a], [self.a, None],
               [self.a, dict(self.b, extra='unknown')], [self.a, dict(self.b, forge_task=True)],
               [self.a, dict(self.b, forge_agent=None)], [self.a, dict(self.b, forge_task='code-ffffffff')],
               [self.a, self.worker(3, parent=self.a['forge_agent'])],
               [self.a, self.worker(4, task='code-22222222', prior='foreign')],
               [self.a, self.worker(5, task='code-33333333', linked=True)]]
        for workers in bad:
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                self.fx.accept(wait_for='all', workers=workers)
        for args in (dict(wait_for='forge', **self.a), dict(wait_for='all', **self.a),
                     dict(wait_for='all', reply_to=42), dict(wait_for='manual')):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.fx.accept(workers=[self.a, self.b], **args)
        self.assertEqual(store.task_ids(), [])

    def test_revise_pending_does_not_consume_a_partial_set(self):
        wid = self.fx.accept(wait_for='all', workers=[self.a, self.b])
        self.complete(self.a)
        self.fx.tick()
        row = cases.execute(self.fx.source, 'revise', work_id=wid, revision=1, wait_for='forge', **self.a)
        self.assertNotIn('workers', row['continuity'])
        self.assertEqual(row['continuity']['consumed_forge'], [])
        self.assertEqual(dispatch.forge_pairs(), {(self.a['forge_task'], self.a['forge_agent'])})
        self.fx.tick()
        self.assertEqual(len(self.fx.calls), 1)
        with self.assertRaises(ValueError):
            cases.execute(self.fx.source, 'defer', work_id=wid, revision=store.card(wid)['revision'],
                          wait_for='all', workers=[self.b, self.a])

    def test_exact_decision_consumes_all_once_no_single_or_group_rearm(self):
        wid = self.ready()
        fx = self.fx
        fx.status = 'paused'
        fx.tick()
        fx.tick()
        row = store.card(wid)
        owner = run_context.RunContext.from_dict(fx.manager.manifest(fx.calls[0][0])['context'])
        args = dict(work_id=wid, revision=row['revision'], wait_for='manual', _call_id='decision')
        with self.assertRaises(ValueError):
            cases.execute(replace(owner, run_id='other'), 'defer', **args)
        with self.assertRaises(ValueError):
            cases.execute(owner, 'revise', work_id=wid, revision=row['revision'], goal='same wait')
        self.assertEqual(store.card(wid), row)
        decided = cases.execute(owner, 'defer', **args)
        self.assertEqual(cases.execute(owner, 'defer', **args), decided)
        self.assertEqual(decided['continuity']['consumed_forge'], [x['after_forge'] for x in self.acks])
        self.assertEqual(dispatch.forge_pairs(), set())
        fresh = self.worker(3)
        for selection in (dict(wait_for='forge', **self.b), dict(wait_for='all', workers=[fresh, self.a])):
            with self.assertRaises(ValueError):
                cases.execute(fx.source, 'defer', work_id=wid, revision=decided['revision'], **selection)
        self.assertEqual(len(fx.calls), 1)

    def test_changed_last_result_at_handoff_acknowledges_none(self):
        wid = self.ready()
        expected = cases.forge_receipt(store.card(wid))

        async def change(goal, **kw):
            original = kw['on_run']
            def on_run(rid):
                self.complete(self.b, text='replacement')
                original(rid)
            await self.fx.window(goal, **dict(kw, on_run=on_run))

        self.fx.runner._task_window = change
        with self.assertRaisesRegex(ValueError, 'receipt changed'):
            self.fx.tick()
        self.fx.runner._task_window = self.fx.window
        self.fx.tick()
        row = store.card(wid)
        self.assertEqual((self.acks, self.fx.calls, row['status']), ([], [], 'blocked'))
        self.assertEqual(row['continuity']['event'], expected)
        self.assertEqual(row['continuity']['consumed_forge'], [])

    def test_existing_wait_blocks_on_contradiction_and_does_not_ack_any_member(self):
        for n, change in enumerate(('request', 'task_id', 'id', 'agent_id', 'stop', 'generation'), 3):
            with self.subTest(change=change):
                other = self.worker(n)
                tid, aid = other['forge_task'], other['forge_agent']
                unit = forge._unit_dir(tid, 'agents', aid)
                wid = self.fx.accept(wait_for='all', workers=[self.a, other], slot=change)
                self.complete(self.a)
                old = self.complete(other)
                if change == 'request':
                    forge._atomic_json(unit / 'request.json', dict(id=aid, task_id='code-99999999'))
                elif change == 'stop':
                    forge._atomic_json(unit / 'stop.json', dict(state='settled', result_sha256=old['result_sha256']))
                    self.complete(other, text='replacement after Stop')
                elif change == 'generation':
                    forge._atomic_json(unit / 'checkpoint.json', dict(generation='b' * 32, task_id=tid, unit_id=aid))
                    self.complete(other, generation='a' * 32)
                else:
                    wrong = 'code-99999999' if change == 'task_id' else self.a['forge_agent']
                    self.complete(other, **{change: wrong})
                with self.assertRaises(forge.FocusChildConflict):
                    self.fx.accept(wait_for='all', workers=[self.a, other], slot='reject-' + change)
                self.fx.tick()
                row = store.card(wid)
                self.assertEqual((row['status'], row['run_ids'], row['continuity']['event']), ('blocked', [], {}))
                self.assertIn(aid, row['blocker'])
                self.assertEqual((self.acks, self.fx.calls), ([], []))

    def test_generation_bound_result_and_never_started_stop_are_valid(self):
        wid = self.fx.accept(wait_for='all', workers=[self.a, self.b])
        tid, aid = self.a['forge_task'], self.a['forge_agent']
        unit = forge._unit_dir(tid, 'agents', aid)
        token = 'a' * 32
        forge._atomic_json(unit / 'checkpoint.json', dict(generation=token, task_id=tid, unit_id=aid))
        a = self.complete(self.a, task_id=tid, agent_id=aid, generation=token)
        tid, aid = self.b['forge_task'], self.b['forge_agent']
        unit = forge._unit_dir(tid, 'agents', aid)
        forge._atomic_json(unit / 'request.json', dict(id=aid, task_id=tid, status='queued'))
        b = self.complete(self.b, status='stopped', never_started=True)
        forge._atomic_json(unit / 'stop.json', dict(state='pending'))
        self.fx.tick()
        self.assertEqual((self.acks, self.fx.calls), ([], []))
        forge._atomic_json(unit / 'stop.json', dict(state='settled', result_sha256=b['result_sha256']))
        self.fx.tick()
        self.assertEqual(len(self.acks), 2)
        self.assertEqual(len(self.fx.calls), 1)
        self.assertEqual(store.card(wid)['continuity']['event'], {'receipts': [a, b]})

    def test_interruption_after_reservation_retries_exact_bundle(self):
        wid = self.ready()
        expected = cases.forge_receipt(store.card(wid))
        async def interrupted(goal, **kw):
            self.assertTrue(await kw['on_open']())
            self.assertEqual(store.card(wid)['continuity']['event'], expected)
            return False
        self.fx.runner._task_window = interrupted
        self.fx.tick()
        self.assertEqual(self.acks, [])
        self.fx.runner._task_window = self.fx.window
        self.fx.tick()
        self.fx.tick()
        self.assertEqual((len(self.fx.calls), len(self.acks)), (1, 2))
        self.assertEqual(store.card(wid)['continuity']['event'], expected)

    def test_interruption_between_acks_does_not_split_or_consume_the_case(self):
        wid = self.ready()
        expected = cases.forge_receipt(store.card(wid))
        pairs = dispatch.forge_pairs()
        delivered = set()

        def ack(value):
            pair = tuple(value['after_forge'])
            if delivered and pair not in delivered:
                raise OSError('lost second ACK')
            delivered.add(pair)

        self.fx.runner._ack_focused_forge = ack
        with self.assertRaisesRegex(OSError, 'second ACK'):
            self.fx.tick()
        c = store.card(wid)['continuity']
        self.assertEqual((len(delivered), self.fx.calls, c['consumed_forge']), (1, [], []))
        self.assertEqual(dispatch.forge_pairs(), pairs)
        self.assertEqual(c['event'], expected)
        self.fx.runner._ack_focused_forge = lambda value: delivered.add(tuple(value['after_forge']))
        self.fx.tick()
        self.fx.tick()
        self.assertEqual(delivered, pairs)
        self.assertEqual(len(self.fx.calls), 1)
        self.assertEqual(json.loads(self.fx.calls[0][1].split('\n')[-1])['event'], expected)

    @staticmethod
    def lose(member):
        tid, aid = member['forge_task'], member['forge_agent']
        d = forge._unit_dir(tid, 'agents', aid)
        forge._atomic_json(d / 'request.json', dict(id=aid, task_id=tid, role='worker',
                           created='2020-01-01T00:00:00Z', supervisor_pid=1234, supervisor_started_at='2020-01-01T00:00:01Z'))

    def test_lost_worker_is_not_an_eternal_wait_or_a_success(self):
        wid = self.fx.accept(wait_for='all', workers=[self.a, self.b])
        self.complete(self.a)
        self.lose(self.b)
        with patch.object(forge, '_pid_alive', return_value=False):
            self.fx.tick()
        self.assertEqual((self.acks, self.fx.calls), ([], []))
        self.assertEqual(store.card(wid)['status'], 'blocked')
        self.assertEqual(dispatch.forge_pairs(), set())
        self.assertIn(self.b['forge_agent'], store.card(wid)['blocker'])
        self.assertEqual([x['agent_id'] for x in forge.pending_completions(False)], [self.a['forge_agent']])

    def test_blocked_bundle_does_not_swallow_later_loss_or_other_events(self):
        import mtproto_runner as runner
        from core import events, subagents

        wid = self.fx.accept(wait_for='all', workers=[self.a, self.b])
        other = self.worker(3)
        generic = []

        def publish(member, status):
            tid, aid = member['forge_task'], member['forge_agent']
            key = subagents.event_key(tid, aid)
            event = events.emit('subagent_result', 'forge',
                                dict(task_id=tid, agent_id=aid, forge_status=status,
                                     status='failed' if status == 'lost' else status), dedup_key=key)
            self.assertIsNotNone(event)
            return key

        with ExitStack() as stack:
            stack.enter_context(patch.dict('os.environ', PRAXIS_FORGE_EVENTS='1', PRAXIS_LINKED_WORK=''))
            stack.enter_context(patch.multiple(events, JOURNAL=self.fx.base / 'events.jsonl',
                                               DELIVERED=self.fx.base / 'delivered.json'))
            stack.enter_context(patch.multiple(runner, _ONE_MIND=asyncio.Lock(), _FORGE_EVENT_LAST={},
                                               _service_job=lambda scope, fn: fn))
            stack.enter_context(patch.multiple(runner.agent, BASE=self.fx.base, forge_event_turn=generic.extend,
                                               resumed_wakes=lambda keys: (set(), set())))
            stack.enter_context(patch.object(runner.agent.llm, 'configured', return_value=True))
            stack.enter_context(patch.object(forge, '_pid_alive', return_value=False))

            self.lose(self.a)
            first = publish(self.a, 'lost')
            self.complete(other)
            unrelated = publish(other, 'done')
            asyncio.run(runner._run_forge_event_pass())
            self.assertEqual([x['dedup_key'] for x in generic], [unrelated])

            self.fx.tick()
            self.assertEqual(store.card(wid)['status'], 'blocked')
            asyncio.run(runner._run_forge_event_pass())
            self.assertEqual([x['dedup_key'] for x in generic], [unrelated, first])

            self.lose(self.b)
            second = publish(self.b, 'lost')
            self.fx.tick()
            for _ in range(2):
                asyncio.run(runner._run_forge_event_pass())
            self.assertEqual([x['dedup_key'] for x in generic], [unrelated, first, second])
            self.assertEqual(events.undelivered(), [])
            self.assertEqual((self.acks, self.fx.calls), ([], []))

    def test_bad_card_cannot_swallow_a_different_selection(self):
        wid = self.fx.accept(wait_for='all', workers=[self.a, self.b])
        cases.update(wid, lambda r: r['continuity'].update(workers=[]))
        self.fx.accept(wait_for='forge', slot='independent', **self.b)
        self.assertEqual(dispatch.forge_pairs(), {(self.b['forge_task'], self.b['forge_agent'])})
