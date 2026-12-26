"""A blocker is not a final result. Use the real cards, private returns and disk outbox."""
import json
import unittest
from unittest.mock import patch

import agent
import run_context
import run_manager
import telegram_outbox
import test_work_delivery as ordinary
import test_work_reporting_2112 as linked
import work_cases
import work_delivery
import work_dispatch
import work_lifecycle as life
import work_reporting


NOTICE = 'I need the missing attachment before I can compare the two drafts.'
FINAL = 'I checked both drafts. Only the heading differs.'


class OrdinaryNotice(unittest.TestCase):
    def setUp(self):
        fx = self.fx = ordinary.WorkDelivery()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.ctx = run_context.RunContext.create(kind='chat_turn', goal='Compare', principal_id='42',
            scope='owner', origin_chat_id=42, delivery_chat_id=42, origin_message_ids=[9])
        fx.manager.create(self.ctx, 'DM')
        fx.manager.transition(self.ctx.run_id, 'running')
        fx.manager.transition(self.ctx.run_id, 'done')
        self.row = work_cases.execute(self.ctx, 'accept', goal='Compare', next_move='Read both', report_required=True)
        self.notice = dict(work_id=self.row['id'], revision=self.row['revision'], wait_for='message',
                           reason='Missing attachment', report_text=NOTICE, _call_id='notice')

    def test_reply_before_ack_and_old_receipt_after_final(self):
        fx = self.fx
        row = work_cases.execute(self.ctx, 'defer', **self.notice)
        self.assertEqual(row['status'], 'verifying')
        self.assertTrue(row['continuity']['report_required'])
        self.assertFalse(work_dispatch._due(row))
        # The first qualifying response can arrive during transport.
        wire = ordinary.runner.client.send_message

        async def early_reply(*args, **kw):
            result = await wire(*args, **kw)
            work_dispatch.observe(42, 10, sender_id=42, text='Here is the other one.')
            self.assertFalse(work_dispatch._due(fx.card(row)))
            return result

        with patch.object(ordinary.runner.client, 'send_message', early_reply):
            fx.drive()
        current = fx.card(row)
        self.assertEqual(current['status'], 'waiting')
        self.assertEqual(current['continuity']['event']['message_id'], 10)
        self.assertTrue(work_dispatch._due(current))
        self.assertTrue(current['continuity']['report_required'])
        self.assertEqual(current['continuity']['report'], {})
        key, = current['continuity']['notices']
        entry = fx.box.get(key)
        self.assertEqual(current['continuity']['notices'][key]['receipt'], entry['receipt'])
        self.assertEqual(work_cases.execute(self.ctx, 'defer', **self.notice), current)
        self.assertNotEqual(key, fx.key(row))
        work_cases.execute(self.ctx, 'finish', work_id=row['id'], revision=current['revision'],
                           evidence='both files', report_text=FINAL)
        self.assertTrue(work_delivery.reconcile(entry, fx.box))
        self.assertEqual(fx.report(row)['state'], 'ready')
        fx.drive()
        self.assertTrue(work_delivery.reconcile(entry, fx.box))
        self.assertEqual(fx.card(row)['status'], 'done')
        self.assertEqual(fx.report(row)['outbox_key'], fx.key(row))
        self.assertEqual(fx.wire, [(42, 9, NOTICE), (42, 9, FINAL)])

    def test_unknown_notice_only_reconciles_and_never_closes_case(self):
        fx = self.fx
        row = work_cases.execute(self.ctx, 'defer', **self.notice)
        fx.timeout = True
        fx.drive()
        report = fx.report(row)
        self.assertEqual(report['state'], 'unknown')
        box = telegram_outbox.TelegramOutbox(fx.box.root)
        box.recover()
        with patch.object(ordinary.runner, '_DIRECT_OUTBOX', box):
            fx.drive()
            self.assertFalse(work_dispatch._due(fx.card(row)))
            box.mark_accepted(report['outbox_key'], message_id=701)
            fx.drive()
        self.assertEqual(fx.wire, [(42, 9, NOTICE)])
        self.assertEqual(fx.card(row)['status'], 'waiting')
        self.assertTrue(fx.card(row)['continuity']['report_required'])

    def test_no_implicit_send_or_authority(self):
        other = work_cases.execute(self.ctx, 'accept', goal='Read', next_move='Read', slot='b', report_required=False)
        for changes in ({'work_id': other['id']}, {'reason': ''}, {'report_text': 'x' * 3801}):
            with self.assertRaises(ValueError):
                work_cases.execute(self.ctx, 'defer', **(self.notice | changes))
        work_cases.execute(self.ctx, 'defer', **(self.notice | {'report_text': None}))
        self.fx.drive()
        self.assertEqual(self.fx.wire, [])
        self.assertTrue(self.fx.card(self.row)['continuity']['report_required'])


class LinkedNotice(unittest.TestCase):
    def setUp(self):
        self.fx = linked.Reporting()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setup_case(hand=False, current_contract=True)

    def block(self):
        # Bind the successful result to the notice, then revalidate it at finish.
        answer = self.fx.decision(text=NOTICE)
        answer.blocks[0]['input']['work'].update(blocked_by='Missing attachment')
        return answer

    def test_own_obstacle_can_be_corrected_before_committing_a_pause(self):
        fx = self.fx
        before = fx.card()
        self.assertIs(life.view(before)['reporting_choice'], True)
        for dep in (None, '  ', False):
            call = fx.renewed('block', blocked_by=dep, next_move='I will re-run the critic')
            receipts = fx.window_steps(lambda: call)
            self.assertIn('blocked_by', receipts['later-block'])
            self.assertEqual(fx.card(), before)
        self.assertEqual(fx.wire, [])

    def test_notice_then_restart_resume_and_final_with_distinct_keys(self):
        fx = self.fx
        fx.run_steps(self.block, fx.report, fx.end)
        blocked = fx.card()
        view = life.view(blocked)
        self.assertEqual(view['phase'], 'blocked')
        self.assertFalse(view['automatic_return'])
        self.assertEqual(view['blocked_by'], 'Missing attachment')
        self.assertEqual(view['report_kind'], 'blocker')
        self.assertEqual(view['report_state'], 'accepted')
        self.assertTrue(view['final_report_due'])
        first = blocked['report']
        first_key = first['delivery']['idempotency_key']
        fx.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
        self.assertIn('[work]', fx.window_steps(lambda: fx.choose('drop'))['later-drop'])
        self.assertEqual(fx.card(), blocked)
        fx.window_steps(lambda: fx.choose('resume'))
        row = fx.card()
        self.assertEqual(work_reporting.state(row), 'owed')
        self.assertIsNone(row['report']['decision_revision'])
        self.assertIsNone(row['report']['draft'])
        self.assertIn(first, [e.get('report_snapshot') for e in row['history']])
        self.assertTrue(work_reporting.reconcile(agent.BASE, fx.box.get(first_key)))
        self.assertEqual(fx.card(), row)
        receipts = fx.window_steps(lambda: fx.renewed('finish', results=fx.keys, report_text=FINAL), fx.report)
        self.assertTrue(receipts['report-2'].startswith('{'), receipts)
        self.assertEqual(json.loads(receipts['report-2'])['state'], 'accepted')
        self.assertEqual(fx.card()['phase'], 'done')
        self.assertEqual([w[:3] for w in fx.wire], [(42, 14026, NOTICE), (42, 14026, FINAL)])
        self.assertNotEqual(fx.wire[0][3], fx.wire[1][3])

    def test_explicit_withdrawal_declines_notice_only(self):
        fx = self.fx
        fx.run_steps(self.block, lambda: fx.report(cancel_reason='Already notified in chat'), fx.end)
        self.assertEqual(work_reporting.state(fx.card()), 'refused')
        self.assertTrue(life.view(fx.card())['final_report_due'])
        fx.window_steps(lambda: fx.choose('resume'))
        self.assertEqual(work_reporting.state(fx.card()), 'owed')
        self.assertFalse(fx.wire)
