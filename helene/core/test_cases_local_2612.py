"""Local case state machine. Only the published desk origin is substituted."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from run_context import RunContext
import work_cases as cases
import work_delivery
import work_origin
import work_store as store


class LocalCases(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(store, 'BASE', Path(tmp)))
        self.enterContext(patch.dict(os.environ, PRAXIS_CONTINUITY='1'))
        self.stamp = 'owner-1'
        self.origins = {}
        self.enterContext(patch.object(work_origin, '_read', side_effect=self.origin))
        import agent
        from types import SimpleNamespace
        self.enterContext(patch.object(agent, '_helene_continuity',
                                       SimpleNamespace(owner_stamp=lambda: self.stamp), create=True))
        self.ctx = self.chat('run-1', 1)

    def chat(self, rid, number, room='window'):
        ctx = RunContext.create(kind='chat_turn', run_id=rid, goal='test', scope='owner',
                                principal_id='unknown', origin_chat_id=room, delivery_chat_id=room)
        ingress = f'note:20261226T100000{number:06d}Z' + ('' if room == 'window' else '__to__' + room)
        self.origins[rid] = ctx, dict(run_id=rid, kind=ctx.kind, scope=ctx.scope,
                                     principal_id=ctx.principal_id, chat_id=room, message_ids=[],
                                     owner_stamp=self.stamp, ingress_id=ingress)
        return ctx

    def origin(self, rid, current=None):
        ctx, facts = self.origins[rid]
        if facts['owner_stamp'] != self.stamp or (current and ctx != current):
            raise ValueError('stale')
        return dict(facts)

    def accept(self, ctx=None, **overrides):
        args = dict(goal='A', next_move='open the file', report_required=False, _call_id='accept')
        return cases.execute(ctx or self.ctx, 'accept', **(args | overrides))

    def reserve(self, wid, rid='run-R'):
        def claim(row):
            row.update(status='running')
            row['continuity']['claim'] = dict(run_id=rid, revision=row['revision'] + 1)
        cases.update(wid, claim)
        store.attach_run(wid, rid)
        return RunContext.create(kind='task_window', run_id=rid, goal='return', scope='owner',
                                 principal_id='praxis:self', work_id=wid)

    def test_same_ingress_replays_current_revision_after_rename(self):
        first = self.accept(wait_for='manual')
        wid = first['id']
        self.assertEqual(first['run_ids'], [])
        self.assertTrue(cases.accepted_in('run-1'))
        with (store._dir(wid) / 'TASK.md').open('a', encoding='utf-8') as out:
            out.write('notes\n')
        renamed = cases.execute(self.ctx, 'revise', work_id=wid, goal='B', revision=1)
        self.assertEqual(renamed['status'], 'waiting')
        self.assertEqual(renamed['continuity']['wait_for'], 'manual')
        self.assertEqual(store.card(wid)['body'], 'notes\n')
        before = store.events(wid)
        self.assertEqual(self.accept(self.chat('run-2', 1), wait_for='manual'), renamed)
        self.assertEqual(store.events(wid), before)
        with self.assertRaisesRegex(ValueError, 'slot'):
            self.accept(wait_for='ready')
        second = self.accept(slot='other', _call_id='second')
        self.assertNotEqual(second['id'], wid)
        self.assertEqual(len(cases.rows()), 2)

    def test_simultaneous_replays_commit_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: self.accept(), range(8)))
        self.assertTrue(all(r == replies[0] for r in replies))
        self.assertEqual([r['kind'] for r in store.events(replies[0]['id'])], ['intent', 'committed'])

    def test_rejected_requests_do_not_open_cards(self):
        for fields in (dict(report_required=None), dict(report_required=1), dict(next_move=None),
                       dict(when='2026-01-01T12:00:00Z'), dict(wait_for='time'),
                       dict(wait_for='time', when='2026-01-01T12:00:00'), dict(wait_for='forge'),
                       dict(wait_for='message', when='2026-01-01T12:00:00Z'),
                       dict(wait_for='message', time_rule='invalid'), dict(personal=False),
                       dict(reply_to=0), dict(workers=[]), dict(goal='x\x00y'), dict(goal='\ud800')):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.accept(**fields)
        self.assertEqual(store.task_ids(include_cases=True), [])

    def test_only_original_owner_and_room_and_real_input(self):
        wid = self.accept()['id']
        self.assertTrue(cases.available(self.ctx))
        self.assertTrue(cases.available(self.chat('run-2', 2, 'window-eeeeeeee')))
        for stranger in (self.origins['run-2'][0], replace(self.ctx, principal_id='42'),
                         replace(self.ctx, delivery_chat_id='42'), replace(self.ctx, run_id='unbound')):
            with self.assertRaises(ValueError):
                cases.execute(stranger, 'show', work_id=wid)
        with self.assertRaises(ValueError):
            self.accept(replace(self.ctx, origin_chat_id='42'))
        self.stamp = 'owner-2'
        self.assertFalse(cases.available(self.ctx))
        self.assertEqual(cases.rows(), [])
        new = self.chat('run-3', 1)
        with self.assertRaises(ValueError):
            cases.execute(new, 'show', work_id=wid)
        with self.assertRaises(ValueError):
            cases.update(wid, lambda _: self.fail('revoked source passed to a writer'))
        self.assertNotEqual(self.accept(new)['id'], wid)
        with patch.dict(os.environ, PRAXIS_CONTINUITY='0'):
            self.assertFalse(cases.available(new))
            self.assertEqual(cases.rows(), [])
            with self.assertRaises(ValueError):
                self.accept(new)

    def test_timed_inputs_freeze_the_observation_and_rearm_after_the_latest_input(self):
        row = self.accept(wait_for='document', time_rule='both', when='2026-12-26T15:00:00+04:00')
        wid, c = row['id'], row['continuity']
        event = dict(chat_id='window', documents=[{'path': 'test'}],
                     ingress_id='note:20261226T100000000002Z', text='hello')
        for fields in (dict(documents=[]), dict(chat_id='window-ffffffff'), dict(ingress_id=c['cursor'])):
            self.assertFalse(cases._matches(c, event | fields))
        self.assertTrue(cases._matches(c, event))
        t = c['when']
        self.assertFalse(cases.input_due(c, False, t))
        self.assertFalse(cases.input_due(c, True, t - 1))
        self.assertTrue(cases.input_due(c, True, t))
        frozen = dict(c, time_rule='either', timed_return=dict(as_of=t, received=False, elapsed=True))
        self.assertTrue(cases.input_due(frozen, False, t - 1))
        with self.assertRaises(ValueError):
            cases.input_due(frozen, True, t + 1)
        observed = cases.update(wid, lambda r: r['continuity'].update(event=event))
        ctx = self.chat('run-3', 3)
        args = dict(revision=observed['revision'], work_id=wid, wait_for='message', _call_id='move')
        newer = cases.execute(ctx, 'defer', **args)
        self.assertEqual(newer['continuity']['cursor'], self.origin('run-3')['ingress_id'])
        self.assertFalse(newer['continuity']['event'])
        self.assertNotIn('time_rule', newer['continuity'])
        self.assertFalse(cases._matches(newer['continuity'], event))
        self.assertEqual(cases.execute(ctx, 'defer', **args), newer)
        with self.assertRaisesRegex(ValueError, 'replay'):
            cases.execute(ctx, 'defer', **(args | {'wait_for': 'ready'}))
        with self.assertRaisesRegex(ValueError, 'revision'):
            cases.execute(ctx, 'cancel', work_id=wid, revision=observed['revision'])

    def test_attached_return_is_private_and_cannot_make_a_second_decision(self):
        wid = self.accept()['id']
        other = self.accept(slot='B', _call_id='second')['id']
        ctx = self.reserve(wid)
        cases.boundary(ctx)
        self.assertTrue(cases.available(ctx))
        self.assertFalse(cases.available(replace(ctx, work_alarm_id='alarm')))
        self.assertFalse(cases.available(replace(ctx, run_id='copy')))
        self.assertFalse(cases.available(replace(ctx, work_id=other)))
        with self.assertRaises(ValueError):
            cases.execute(ctx, 'show', work_id=other)
        with self.assertRaises(ValueError):
            self.accept(ctx)
        args = dict(action='finish', work_id=wid, revision=3, evidence='result.txt')
        done = cases.execute(ctx, **args, _call_id='finish')
        self.assertEqual(done['status'], 'done')
        self.assertEqual(done['evidence'], ['result.txt'])
        cases.boundary(ctx, ('task_control', {'action': 'done'}, 'end'))
        cases.boundary(ctx, ('work', args, 'finish'))
        self.assertEqual(cases.execute(ctx, **args, _call_id='finish'), done)
        for op in (('send_message', {}, 'later'), ('work', args | {'evidence': 'changed'}, 'finish'),
                   ('work', {'action': 'show', 'work_id': other}, 'see')):
            with self.assertRaises(ValueError):
                cases.boundary(ctx, op)

    def test_closing_the_turn_cannot_close_a_pending_report(self):
        import agent
        import run_context
        import work_loop

        wid = self.accept(report_required=True)['id']
        ctx = self.reserve(wid)
        self.addCleanup(work_loop.release, ctx.run_id)
        with run_context.bind_run(ctx):
            agent.tool_task_control('done', evidence='without work decision')
            self.assertIsNone(work_loop.taken())
            pending = cases.execute(ctx, 'finish', work_id=wid, revision=3,
                                    evidence='checked', report_text='result')
            agent.tool_task_control('done', evidence='recorded report')
            self.assertEqual(work_loop.taken()['action'], 'done')
        self.assertEqual(store.card(wid, include_body=False), pending)
        self.assertEqual(pending['status'], 'verifying')
        self.assertEqual(pending['continuity']['report']['state'], 'ready')

    def test_explicit_wait_of_return_consumes_input_only_once(self):
        wid = self.accept(wait_for='message')['id']
        event = dict(chat_id='window', documents=[], ingress_id='note:20261226T100000000002Z', text='new')
        cases.update(wid, lambda r: r['continuity'].update(event=event))
        ctx = self.reserve(wid)
        armed = cases.execute(ctx, 'defer', work_id=wid, revision=4, wait_for='message')
        c = armed['continuity']
        self.assertEqual(c['cursor'], event['ingress_id'])
        self.assertFalse(cases._matches(c, event))
        self.assertTrue(cases._matches(c, event | {'ingress_id': 'note:20261226T100000000003Z'}))
        self.reserve(wid, 'run-next')
        self.assertFalse(cases.available(ctx))

    def test_renaming_cannot_release_an_attached_superseded_return(self):
        wid = self.accept()['id']
        old = self.reserve(wid)
        args = dict(action='revise', work_id=wid, goal='B', wait_for='ready', revision=3)
        row = cases.execute(self.ctx, **args)
        self.assertEqual(row['status'], 'blocked')
        self.assertEqual(row['continuity']['last_run']['run_id'], old.run_id)
        self.assertEqual(cases.execute(self.ctx, **args), row)
        with self.assertRaises(ValueError):
            cases.execute(self.ctx, 'revise', work_id=wid, goal='C', revision=4)
        with self.assertRaises(ValueError):
            cases.boundary(old)
        with self.assertRaises(ValueError):
            cases.execute(old, 'finish', work_id=wid, evidence='late', revision=4)
        self.assertEqual(store.card(wid, include_body=False), row)
        armed = cases.execute(self.ctx, 'revise', work_id=wid, wait_for='manual', revision=4)
        self.assertEqual(armed['status'], 'waiting')

    def test_report_and_notice_need_valid_literal_text_and_are_not_receipts(self):
        wid = self.accept(report_required=True)['id']
        for args in (dict(action='finish'), dict(action='finish', evidence='trace'),
                     dict(action='finish', evidence='trace', report_text='X' * 3801),
                     dict(action='defer', wait_for='message', report_text='wait'),
                     dict(action='defer', wait_for='message', reason='wait', report_text='X' * 3801)):
            with self.assertRaises(ValueError):
                cases.execute(self.ctx, work_id=wid, revision=1, **args)
        text = '  Отчёт\u2028窗口\u0085\u2029  '
        with patch.object(work_delivery, 'validate_text', wraps=work_delivery.validate_text) as check:
            row = cases.execute(self.ctx, 'defer', work_id=wid, revision=1, wait_for='message',
                                reason='need input', report_text=text)
            check.assert_called_once_with(text)
        self.assertEqual(row['status'], 'verifying')
        self.assertEqual(store.card(wid)['continuity']['report'],
                         dict(state='ready', text=text, notice_revision=2))
        cancelled = cases.execute(self.ctx, 'cancel', work_id=wid, revision=2)
        self.assertEqual(cancelled['continuity']['report']['state'], 'withdrawn')
        self.assertEqual(cancelled['status'], 'cancelled')
        second = self.accept(slot='B', _call_id='second', report_required=True)['id']
        finish = cases.execute(self.ctx, 'finish', work_id=second, revision=1, evidence='trace', report_text=text)
        self.assertEqual(finish['status'], 'verifying')
        self.assertEqual(finish['continuity']['report'], dict(state='ready', text=text))
        cases.update(second, lambda r: r['continuity']['report'].update(state='unknown'))
        with self.assertRaisesRegex(ValueError, 'closed'):
            cases.execute(self.ctx, 'cancel', work_id=second, revision=3)

    def test_legacy_store_neither_discovers_nor_mutates_window_cases(self):
        goal = 'private\u0085\u2028\u2029: résumé'
        wid = self.accept(goal=goal)['id']
        self.assertEqual(store.events(wid)[0]['goal'], goal)
        self.assertEqual(store.card(wid)['goal'], goal)
        normal = store.open_card(goal='case', run_id='legacy')['id']
        self.assertFalse(cases.is_case_id(normal))
        self.assertEqual(store.task_ids(), [normal])
        self.assertEqual([x['id'] for x in store.open_cards()], [normal])
        self.assertNotIn('private', store.board())
        self.assertFalse(store.is_open_card(store.card(wid), wid))
        for operation in (lambda: store.note(wid, 'noise'), lambda: store.note_attempt(wid),
                          lambda: store.transition(wid, 'done'), lambda: store.settle(wid, moved=True),
                          lambda: store.attach_run(wid, 'random')):
            with self.assertRaises(ValueError):
                operation()
        ctx = self.reserve(wid)
        self.assertIsNone(store.for_run(ctx.run_id))
        store._append(wid, 'intent', revision=99)
        self.assertEqual(store.recover(), [])
        self.assertEqual(store.events(wid)[-1]['kind'], 'intent')
        self.assertEqual(store.for_run('legacy')['id'], normal)
        self.assertEqual(store.transition(normal, 'done')['status'], 'done')
