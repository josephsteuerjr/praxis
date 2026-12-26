"""Direct poll evidence survives a pause; a sealed close survives a publication."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pytest

import agent
from core import events
import forge
import run_manager
import work_lifecycle as work
import work_loop
import work_return
import test_work_closing_r16 as closing
import test_work_receipts_1612 as reviews
import test_work_reporting_2112 as reports
from test_work_barrier_2112 import card, choose, request
from test_work_continuation_1912 import _tool
from test_work_lifecycle_1612 import bound, turn
from test_work_pump_1612 import ROOT, _pending, _publish, _tick, pump


class PollRecovery(unittest.TestCase):
    def reporting(self):
        fx = reports.Reporting()
        self.addCleanup(fx.doCleanups)
        fx.setup_case(hand=False, current_contract=True)
        return fx

    def test_new_wait_in_response_to_unexpected_poll_does_not_promise_second_showing(self):
        fx = self.reporting()
        fx.run_steps(fx.end)
        _, fact = _publish(ROOT, 502)
        uid = fact['agent_id']
        got = fx.window_steps(
            lambda: _tool('coding_agent', 'read', task_id=ROOT, agent_id=uid, action='poll'),
            lambda: _tool('remind_self', 'wait', after_forge_task=ROOT, after_forge_agent=uid,
                          kind='wake', goal='inspect'))
        self.assertIn('linked-result:', got['read'])
        receipt = json.loads(got['wait'])
        self.assertEqual((receipt['wake_armed'], receipt['wake_state']), (False, 'already_presented'))
        item = fx.card()['results'][fact['key']]
        self.assertEqual(item['settled'], fx.rid)
        self.assertTrue(item['expected'] and not item['muted'] and not work.eligible(item))
        _tick()
        self.assertFalse(_pending())
        self.assertEqual(sum(e['action'] == 'reserve' for e in fx.card()['history']), 1)

    def test_three_blocked_reviews_read_privately_can_finish_without_another_wake(self):
        fx = self.reporting()

        def block():
            answer = fx.decision(text='Please confirm the scope.')
            answer.blocks[0]['input']['work'].update(blocked_by='Scope confirmation', results=[])
            return answer

        fx.run_steps(block, fx.report, fx.end)
        self.assertEqual(fx.card()['phase'], 'blocked')
        reads = []
        for n in (1, 2, 3):
            child, rid = f'code-{n:08x}', f'review-{n:016x}'
            paths = SimpleNamespace(child=forge.TASKS_DIR / child, review=forge.TASKS_DIR / ROOT / 'reviews' / rid)
            with patch.multiple(reviews, ROOT=ROOT, RID=rid, CHILD=child):
                event = reviews.ReceiptTest.review_event(paths)
            wait = fx.window_steps(lambda: _tool('remind_self', 'wait', kind='wake', goal='read review',
                                   after_forge_task=child, after_forge_agent=reviews.CRITICS[0]))
            self.assertEqual(json.loads(wait['wait'])['wake_state'], 'paused')
            events.emit(event['kind'], event['source'], event['payload'], dedup_key=event['dedup_key'])
            reads.append(lambda rid=rid: _tool('coding_review', rid, action='status', task_id=ROOT, review_id=rid))
        _tick()
        self.assertFalse(_pending())
        got = fx.window_steps(*reads)
        self.assertEqual(sum('linked-result:' in result for result in got.values()), 3, got)
        _tick()
        items = {k: i for k, i in fx.card()['results'].items() if i['fact']['kind'] == 'review'}
        self.assertEqual(len(items), 3)
        self.assertTrue(all(i['paused'] and i['muted'] and i['settled'] == fx.rid for i in items.values()))
        fx.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
        fx.window_steps(lambda: fx.choose('resume'))
        _tick()
        row = fx.card()
        for key, old in items.items():
            current = row['results'][key]
            self.assertEqual(current['shown'], old['shown'])
            self.assertFalse(current['paused'] or current['muted'] or work.eligible(current))
            self.assertTrue(work_return.presentation_valid(agent._runs(), row, key))
        got = fx.window_steps(lambda: fx.choose('finish', body=reports.BODY), fx.report)
        self.assertEqual(json.loads(got['report-2'])['state'], 'accepted', got)
        _tick()
        self.assertEqual(fx.card()['phase'], 'done')
        self.assertEqual(sum(e['action'] == 'reserve' for e in fx.card()['history']), 1)
        self.assertEqual([w[:3] for w in fx.wire], [(42, 14026, 'Please confirm the scope.'), (42, 14026, reports.BODY)])

    def test_publication_before_recovery_does_not_break_sealed_defer(self):
        mp = self.enterContext(pytest.MonkeyPatch.context())
        calls = pump.__wrapped__(Path(self.enterContext(TemporaryDirectory())), mp)
        work.materialize(agent.BASE, ROOT)
        owner = turn(None)
        member = request(502)
        args = dict(kind='wake', goal='next result', after_forge_task=ROOT, after_forge_agent=member['agent_id'])
        with bound(owner, 'remind_self', args, 'wait'):
            target = json.loads(agent.tool_remind_self(**args))['target']
        original_model = agent.llm.chat
        spoken, _, _, _ = closing._setup(mp, 'defer', interrupt='decision_checkpoint')
        model = agent.llm.chat

        def defer(*a, **kw):
            answer = model(*a, **kw)
            if len(spoken) == 1:
                answer.blocks[0]['input']['work']['resume_on'] = target
            return answer

        mp.setattr(agent.llm, 'chat', defer)
        with self.assertRaises(closing.Crash):
            _tick()
        rid, = spoken
        work_loop.release(rid)
        manager = run_manager.RunManager(agent.BASE)
        mp.setattr(agent, '_RUN_MANAGER', manager)
        manager.transition(rid, 'paused', expected='running', reason='process restarted; no uncertain side effect observed')
        before = card()
        self.assertEqual(before['claim']['close_only']['action'], 'defer')
        event, fact = _publish(ROOT, 502)
        _tick()
        self.assertIn(event['dedup_key'], _pending())
        self.assertIn('close the previous return', choose(owner, 'resume'))
        self.assertEqual(card(), before)
        agent.resume_durable_run(rid)
        self.assertEqual(manager.manifest(rid)['status'], 'done')
        self.assertEqual(spoken, [rid, rid])
        mp.setenv('PRAXIS_CHAT_REPLY_HAND', 'off')
        mp.setattr(agent.llm, 'chat', original_model)
        _tick()
        _tick()
        self.assertFalse(_pending())
        self.assertEqual(len(calls), 1)
        self.assertIn(fact['key'], calls[0][2])
        self.assertEqual(card()['results'][fact['key']]['settled'], calls[0][0])
        self.assertEqual(work.last_decision(card())['condition'], 'met')
