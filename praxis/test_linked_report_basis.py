"""A private decision may use the accepted promise or a proven read, never a guessed return."""
import json
import unittest
from unittest.mock import patch

import agent
import run_manager
import test_work_reporting_2112 as reports
import work_lifecycle as work
from test_work_barrier_2112 import request
from test_work_continuation_1912 import _status, _tool
from test_work_pump_1612 import ROOT, _publish, _tick


class PrivateReportBasis(unittest.TestCase):
    def setup_case(self, *, empty=False):
        fx = self.fx = reports.Reporting()
        self.addCleanup(fx.doCleanups)
        if empty:
            # Do not create even the fixture's first worker or subscription.
            with patch.object(reports, '_publish', return_value=(None, {'key': None})):
                fx.setup_case(hand=False, current_contract=True)
        else:
            fx.setup_case(hand=False, current_contract=True)
        return fx

    def test_personal_research_needs_its_source_but_no_artificial_worker(self):
        import hashlib
        from work_return import _tool_blocks
        fx = reports.Reporting()
        self.addCleanup(fx.doCleanups)
        data = b'Approved source text'
        rule = dict(kind='research', sources=[dict(path='sample.py', sha256=hashlib.sha256(data).hexdigest())])
        with patch.object(reports, '_publish', return_value=(None, {'key': None})):
            fx.setup_case(hand=False, current_contract=True, research=rule)
        source = agent.BASE / 'sample.py'
        source.write_bytes(data)
        observe = lambda: _tool('coding_session', 'read', action='work', task_id=ROOT,
                                work=dict(action='observe', revision=1,
                                          observation=dict(criterion=1, path='sample.py', offset=0, limit=500)))
        def finish():
            result, = _tool_blocks(fx.calls[-1], 'read')
            self.assertIn('personal:', result)
            key = json.JSONDecoder().raw_decode(result)[0]['key']
            return fx.renewed('finish', results=[], checks=[dict(key=key, detail='read')], report_text='Read.')
        readers = [t for t in agent.WORKSHOP_TOOLS if t.get('name') == 'fs_read']
        with patch.object(agent, 'FORGE_TOOLS', agent.FORGE_TOOLS + readers):
            receipts = fx.window_steps(observe, finish, fx.report)
        self.assertEqual(work.view(fx.card())['phase'], 'done', receipts)
        self.assertEqual(len(fx.wire), 1)
        self.assertFalse(fx.card()['results'])
        import work_closing
        entry = next(e for e in fx.card()['history'] if e['action'] == 'finish')
        source.write_bytes(b'changed')
        with self.assertRaises(work.Conflict):
            work_closing.check_criteria(agent.BASE, fx.card(), agent._runs(), entry)

    def test_notice_then_resume_and_drop_before_any_presentation(self):
        fx = self.setup_case(empty=True)
        self.assertFalse(fx.card()['results'] or fx.card()['waits'])
        notice = lambda: fx.renewed('block', blocked_by='Need access', report_text='Please share access.')
        self.assertIn('[work]', fx.window_steps(notice, kind='wake')['later-block'])
        first = fx.window_steps(notice, fx.report)
        self.assertEqual(json.loads(first['report-2'])['state'], 'accepted', first)
        self.assertTrue(work.view(fx.card())['final_report_due'])
        fx.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
        final = fx.window_steps(lambda: fx.choose('resume'),
                                lambda: fx.choose('drop', body='No access. Stopped.'), fx.report)
        self.assertEqual(json.loads(final['report-3'])['state'], 'accepted', final)
        self.assertEqual(fx.card()['phase'], 'dropped')
        self.assertEqual([m[:3] for m in fx.wire], [(42, 14026, 'Please share access.'),
                                                   (42, 14026, 'No access. Stopped.')])
        self.assertNotEqual(fx.wire[0][3], fx.wire[1][3])

    def test_no_fallback_from_uncertain_acceptance_or_unsupported_finish(self):
        fx = self.setup_case(empty=True)
        before = fx.card()
        self.assertIn('[work]', fx.window_steps(lambda: fx.choose('finish'))['later-finish'])
        agent._runs().append_event(before['source_run'], 'tool_uncertain_error', call_id='accept')
        rc = fx.window_steps(lambda: fx.choose('drop', body='Stopped.'))
        self.assertIn('[work]', rc['later-drop'])
        self.assertEqual(fx.card(), before)
        self.assertFalse(fx.wire)

    def poll(self, fact):
        fx = self.fx
        rc = fx.window_steps(lambda: _tool('coding_agent', 'read', action='poll', task_id=ROOT,
                                          agent_id=fact['agent_id']), _status)
        self.assertIn('linked-result:', rc['read'])
        self.assertEqual(fx.card()['results'][fact['key']]['settled'], fx.rid)
        return fx.rid

    def finish(self, count):
        fx = self.fx
        fx.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
        rc = fx.window_steps(lambda: fx.choose('finish', body='Verified.'), fx.report)
        self.assertEqual(json.loads(rc['report-2'])['state'], 'accepted', rc)
        self.assertEqual(fx.card()['phase'], 'done')
        _tick()
        self.assertEqual(sum(e['action'] == 'reserve' for e in fx.card()['history']), count)
        self.assertEqual([w[:3] for w in fx.wire], [(42, 14026, 'Verified.')])

    def test_explicit_poll_without_subscription_can_prove_a_report(self):
        fx = self.setup_case(empty=True)
        _, fact = _publish(ROOT, 502)
        fx.keys = [fact['key']]
        self.poll(fact)
        item = fx.card()['results'][fact['key']]
        self.assertTrue(item['muted'] and not item['expected'])
        self.finish(0)

    def test_poll_only_satisfies_private_defer_without_an_extra_wake(self):
        fx = self.setup_case()
        fx.window_steps(lambda: fx.renewed('defer', resume_on=fx.fact['target']))
        self.assertEqual(work.last_decision(fx.card())['condition'], 'pending')
        self.poll(fx.fact)
        self.assertEqual(work.last_decision(fx.card())['condition'], 'met')
        self.finish(0)

    def linked_defer(self):
        fx = self.setup_case()
        member = request(502)
        wait = lambda: _tool('remind_self', 'wait', kind='wake', goal='Compare results',
                             after_forge_task=ROOT, after_forge_agent=member['agent_id'])
        defer = lambda: fx.renewed('defer', resume_on=next(iter(fx.card()['waits'])), results=[])
        fx.run_steps(_status, wait, defer, fx.end)
        self.assertFalse(fx.card()['claim'])
        self.assertEqual(work.last_decision(fx.card())['condition'], 'pending')
        _, fact = _publish(ROOT, 502)
        self.poll(fact)
        self.assertEqual(work.last_decision(fx.card())['condition'], 'met')
        return fx

    def test_poll_after_sealed_defer_can_finish_without_impossible_resume(self):
        self.linked_defer()
        self.finish(1)

    def test_release_key_rechecked_even_when_not_used_by_drop(self):
        fx = self.linked_defer()
        reader = fx.rid

        def corrupt():
            agent._runs().append_event(reader, 'tool_uncertain_error', call_id='read')
            return fx.report()

        with self.assertRaises(work.Conflict):
            fx.window_steps(lambda: fx.renewed('drop', results=[], report_text='Stopped.'), corrupt,
                            lambda: reports._say('early'))
        self.assertEqual(fx.card()['phase'], 'reporting')
        self.assertFalse(fx.wire)
