"""The first matching DM can outrun a notice, but cannot retract a wire admission."""
import asyncio
import hashlib
import json
import unittest
from unittest.mock import patch

import test_work_delivery as delivery
import test_work_blocker_notice as fixture
import run_context
import telegram_outbox
import work_cases
import work_delivery
import work_dispatch
import work_store


class NoticeInput(unittest.TestCase):
    def setUp(self):
        case = self.case = fixture.OrdinaryNotice()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.fx = case.fx

    def defer(self, **changes):
        self.args = self.case.notice | changes
        self.row = work_cases.execute(self.case.ctx, 'defer', **self.args)
        self.key = self.fx.key(self.row) + ':notice:' + str(self.row['revision'])

    def check_suppressed(self, *, prepared):
        fx = self.fx
        # Exercise both clocks after a new process opens the disk journal.
        box = telegram_outbox.TelegramOutbox(fx.box.root)
        with patch.object(delivery.runner, '_DIRECT_OUTBOX', box):
            asyncio.run(delivery.runner._direct_outbox_once())
            fx.drive()
        self.assertEqual(fx.wire, [])
        row = fx.card(self.row)
        self.assertEqual(row, work_cases.execute(self.case.ctx, 'defer', **self.args))
        self.assertEqual((row['status'], row['phase']), ('waiting', 'execute'))
        c = row['continuity']
        self.assertEqual(c['report'], {})
        self.assertTrue(c['report_required'])
        notice = c['notices'][self.key]
        self.assertEqual((notice['state'], notice['text']), ('not_sent', fixture.NOTICE))
        self.assertEqual(notice['input_message_id'], c['event']['message_id'])
        self.assertNotIn('receipt', notice)
        self.assertNotIn('attempt_event_id', notice)
        if prepared:
            archived = box.get(self.key)
            self.assertEqual((archived['state'], archived['attempts']), ('dead_letter', 0))
            self.assertEqual(archived['key'], notice['outbox_key'])
            self.assertEqual(archived['last_error'], notice['reason'])
            self.assertIsNone(archived['receipt'])
        else:
            self.assertIsNone(box.get(self.key))
        frame = json.loads(work_dispatch.render(row).split('\n')[-1])
        self.assertEqual(frame['event'], c['event'])
        self.assertEqual(frame['blocker_notice']['state'], 'not_sent')
        self.assertEqual(frame['report_state'], 'owed')
        return row

    def test_document_before_first_tick_suppresses_even_offline_and_final_survives(self):
        self.defer(wait_for='document', reply_to=9)
        rel = 'workspace/inbox/private/draft'
        path = work_store.BASE / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'42')
        doc = dict(path=rel, size=2, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        work_dispatch.observe(42, 10, sender_id=42, reply_to=9, text='[file]')
        work_dispatch.observe(42, 11, sender_id=42, reply_to=8, document=doc)
        self.assertEqual(self.fx.card(self.row), self.row)
        work_dispatch.observe(42, 12, sender_id=42, reply_to=9, document=doc)
        self.fx.connected = False
        self.fx.drive()
        self.assertTrue(work_dispatch._due(self.fx.card(self.row)))
        row = self.check_suppressed(prepared=False)
        self.assertEqual(row['continuity']['event']['document'], doc)
        self.fx.connected = True

        async def window(goal, *, on_open, on_run, keep_transport, work_id, assigned_run_id):
            self.assertTrue(keep_transport and await on_open())
            ctx = run_context.RunContext.create(kind='task_window', goal=goal, principal_id='praxis:self',
                                                scope='owner', work_id=work_id, run_id=assigned_run_id)
            self.fx.manager.create(ctx, 'private')
            self.fx.manager.transition(ctx.run_id, 'running')
            current = work_store.attach_run(work_id, ctx.run_id)
            on_run(ctx.run_id)
            frame = json.loads(work_dispatch.render(current).split('\n')[-1])
            self.assertEqual(frame['event']['document'], doc)
            self.assertEqual(frame['blocker_notice']['state'], 'not_sent')
            work_cases.execute(ctx, 'finish', work_id=work_id, revision=current['revision'],
                               evidence='checked', report_text=fixture.FINAL)
            self.fx.manager.transition(ctx.run_id, 'done')

        with patch('workshop.BASE', work_store.BASE), patch.object(delivery.runner, '_task_window', window), \
                patch.object(delivery.runner.agent.llm, 'configured', return_value=True):
            asyncio.run(work_dispatch.tick(delivery.runner))
            asyncio.run(work_dispatch.tick(delivery.runner))
        self.assertEqual(len(self.fx.card(row)['run_ids']), 1)
        self.fx.drive()
        self.assertEqual(self.fx.card(row)['status'], 'done')
        self.assertEqual(self.fx.wire, [(42, 9, fixture.FINAL)])

    def test_during_resolution_retires_intent_but_keeps_both_time_gate(self):
        self.defer(when='2099-01-01T00:00:00Z', time_rule='both')

        async def resolve(peer):
            work_dispatch.observe(42, 10, sender_id=42, text='Found it')
            return peer

        with patch.object(delivery.runner, '_resolve_entity', resolve):
            self.fx.drive()
        self.assertEqual(self.fx.card(self.row)['status'], 'waiting')
        self.assertFalse(work_dispatch._due(self.check_suppressed(prepared=True)))

    def test_after_final_read_before_atomic_admission(self):
        self.defer()
        claim = work_delivery.claim_transport

        def answer_first(*args, **kwargs):
            work_dispatch.observe(42, 10, sender_id=42, text='Found it')
            claim(*args, **kwargs)

        with patch.object(work_delivery, 'claim_transport', answer_first):
            self.fx.drive()
        self.assertTrue(work_dispatch._due(self.check_suppressed(prepared=True)))

    def test_crash_between_outbox_retirement_and_card_replacement(self):
        self.defer()
        work_delivery._prepare(self.row, self.fx.box, delivery.runner)
        stale = self.fx.box.begin_attempt(self.key)
        work_dispatch.observe(42, 10, sender_id=42, text='Found it')
        with patch.object(work_cases, '_save', side_effect=OSError('interrupted')):
            self.fx.drive()
        self.assertEqual(self.fx.report(self.row)['state'], 'queued')
        self.assertEqual(self.fx.box.get(self.key)['state'], 'dead_letter')
        with self.assertRaises(ValueError):
            work_delivery.claim_transport(stale, delivery.runner, outbox=self.fx.box)
        self.assertTrue(work_dispatch._due(self.check_suppressed(prepared=True)))

    def test_after_atomic_admission_before_rpc_timeout_still_needs_ack(self):
        self.defer()
        claim = work_delivery.claim_transport

        def claim_first(*args, **kwargs):
            claim(*args, **kwargs)
            work_dispatch.observe(42, 10, sender_id=42, text='Found it')

        self.fx.timeout = True
        with patch.object(work_delivery, 'claim_transport', claim_first):
            self.fx.drive()
        box = telegram_outbox.TelegramOutbox(self.fx.box.root)
        with patch.multiple(delivery.runner, _DIRECT_OUTBOX=box, _DIRECT_OUTBOX_RECOVERY={}):
            self.fx.drive()
            self.assertEqual(self.fx.report(self.row)['state'], 'unknown')
            self.assertFalse(work_dispatch._due(self.fx.card(self.row)))
            box.mark_accepted(self.key, message_id=701)
            self.fx.drive()
        current = self.fx.card(self.row)
        self.assertTrue(work_dispatch._due(current))
        self.assertEqual(current['continuity']['notices'][self.key]['state'], 'accepted')
        self.assertEqual(self.fx.wire, [(42, 9, fixture.NOTICE)])

    def test_legacy_in_flight_without_durable_admission_fence_stays_unknown(self):
        self.defer()
        work_delivery._prepare(self.row, self.fx.box, delivery.runner)
        marker = self.fx.box.begin_attempt(self.key)
        work_cases.update(self.row['id'], lambda row: row['continuity']['report'].pop('durable_wire'))
        work_dispatch.observe(42, 10, sender_id=42, text='Found it')
        self.fx.drive()
        self.assertEqual(self.fx.box.get(self.key), marker)
        self.assertEqual(self.fx.report(self.row)['state'], 'unknown')
        self.assertFalse(work_dispatch._due(self.fx.card(self.row)))
        self.assertFalse(self.fx.wire)
