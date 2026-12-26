"""Private Forge follow-up through the clock, window, journal and disk outbox."""
import asyncio
import unittest

import agent
import forge
import mtproto_runner as runner
import run_context
import tasks
import test_work_reporting_2112 as linked
import work_reporting
from test_work_continuation_1912 import _tool
from test_work_pump_1612 import ROOT, _write


class LinkedWindow(unittest.TestCase):
    def setUp(self):
        fx = self.fx = linked.Reporting()
        self.addCleanup(fx.doCleanups)
        fx.old_result(False)
        fx.window_steps(lambda: fx.choose('resume'))
        self.online = True
        self.lines = []

        async def disconnect():
            self.online = False
            self.lines.append('closed')

        async def connect():
            self.online = True
            self.lines.append('open')

        fx.patch.setattr(runner, '_self_id', None)
        fx.patch.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
        fx.patch.setattr(runner.client, 'disconnect', disconnect, raising=False)
        fx.patch.setattr(runner.client, 'connect', connect, raising=False)
        fx.patch.setattr(runner.client, 'is_connected', lambda: self.online)
        fx.patch.setattr(agent, '_mailbox_evidence', lambda: '')
        fx.patch.setattr(agent, '_mailbox_frame_block', lambda: '')

    def schedule(self, **change):
        args = dict(kind='linked_window', target=ROOT, goal='Review the saved result', when='in 0m')
        return self.fx.window_steps(lambda: _tool('remind_self', 'schedule', **(args | change)))['schedule']

    def tick(self, *steps):
        self.fx.calls = []
        self.fx.steps = steps
        asyncio.run(runner._fire_due_tasks())

    def finish(self):
        return self.fx.choose('finish', body=linked.BODY)

    def test_retreat_holds_before_intent_then_explicit_live_window_delivers_once(self):
        fx = self.fx
        tasks.add('window', 'Review in solitude')
        self.tick(self.finish, fx.report, fx.end, fx.end)
        self.assertEqual(self.lines, ['closed', 'open'])
        delivery = fx.card()['report']['delivery']
        self.assertEqual((delivery['state'], delivery['error']), ('ready', 'held_before_intent'))
        self.assertIsNone(fx.box.get(delivery['idempotency_key']))
        self.tick()
        self.assertFalse(fx.wire or fx.calls)
        self.assertIn('[linked_window]', self.schedule())
        alarm, = tasks.due()
        self.tick(fx.report, fx.end)
        self.assertEqual(self.lines, ['closed', 'open'])
        ctx = agent._runs().context(fx.rid)
        self.assertTrue(work_reporting.private(ctx))
        self.assertEqual(ctx.goal, f'linked-window:{ROOT} Review the saved result')
        self.assertEqual(work_reporting.state(fx.card()), 'accepted')
        self.assertFalse(asyncio.run(runner._fire_task(alarm)))
        self.assertEqual(fx.wire, [(42, 14026, linked.BODY, delivery['idempotency_key'])])

    def test_withdraw_stale_draft_after_later_poll(self):
        from test_work_pump_1612 import _publish
        from test_work_continuation_1912 import _status
        fx = self.fx
        tasks.add('window', 'Review in solitude')
        self.tick(self.finish, fx.report, fx.end, fx.end)
        self.assertEqual(work_reporting.state(fx.card()), 'ready')
        _, fact = _publish(ROOT, 502)
        fx.window_steps(lambda: _tool('coding_agent', 'read', action='poll', task_id=ROOT,
                                      agent_id=fact['agent_id']), _status)
        self.assertEqual(fx.card()['results'][fact['key']]['settled'], fx.rid)
        reply = fx.window_steps(lambda: fx.report(cancel_reason='Superseded'))
        self.assertEqual(work_reporting.state(fx.card()), 'refused', reply)
        self.assertFalse(fx.wire)

    def test_live_decision_and_ambiguous_rpc_are_not_replayed(self):
        fx = self.fx
        self.assertIn('[linked_window]', self.schedule())
        fx.stage = 'timeout'
        self.tick(self.finish, fx.report, fx.end)
        self.assertEqual(work_reporting.state(fx.card()), 'unknown')
        self.assertFalse(tasks.list_open() or self.lines)
        self.assertEqual(len(fx.wire), 1)
        fx.stage = ''
        self.tick()
        self.assertFalse(fx.calls)
        self.assertIn('[linked_window]', self.schedule())
        self.tick(fx.report, fx.end)
        self.assertTrue(fx.calls)
        self.assertEqual(work_reporting.state(fx.card()), 'unknown')
        self.assertEqual(len(fx.wire), 1)

    def test_firing_rechecks_line_control_current_occurrence_and_cancellation(self):
        for change in ({'target': 'unknown'}, {'when': 'daily 12:00'}, {'work_id': ROOT}):
            self.assertIn('[work]', self.schedule(**change))
        self.assertFalse(tasks.list_open())
        self.assertIn('[linked_window]', self.schedule())
        alarm, = tasks.due()
        self.online = False
        self.tick()
        self.assertEqual(tasks.due(), [alarm])
        self.online = True
        control = forge.TASKS_DIR / ROOT / 'control.json'
        _write(control, {'action': 'stop'})
        self.tick()
        self.assertEqual(tasks.due(), [alarm])
        _write(control, {'action': 'resume'})
        self.assertFalse(asyncio.run(runner._fire_task(dict(alarm, goal=alarm['goal'] + ' stale'))))
        self.assertTrue(tasks.cancel(alarm['id']))
        self.assertFalse(asyncio.run(runner._fire_task(alarm)))
        self.assertFalse(self.fx.calls or self.fx.wire)

    def test_switch_and_visibility(self):
        self.fx.patch.setenv('PRAXIS_FORGE_EVENTS', '0')
        self.assertIn('[work]', self.schedule())
        self.assertFalse(tasks.list_open())
        self.fx.patch.setenv('PRAXIS_FORGE_EVENTS', '1')
        self.assertIn('[linked_window]', self.schedule())
        from types import SimpleNamespace
        from unittest.mock import patch
        incomplete = SimpleNamespace(scope='owner', principal_id='praxis:self')
        with patch.object(run_context, 'current_run', return_value=incomplete), patch.dict(
                'os.environ', PRAXIS_LINKED_WORK='', PRAXIS_CONTINUITY=''):
            self.assertNotIn('linked-window:', agent.tool_my_agenda())
        wake = run_context.RunContext.create(kind='wake', principal_id='praxis:self', scope='owner', goal='Review')
        with run_context.bind_run(wake):
            self.assertIn('linked-window:', agent.tool_my_agenda())
        for scope in ('known', 'owner', 'group'):
            ctx = run_context.RunContext.create(kind='chat_turn', principal_id='42', scope=scope,
                      origin_chat_id='42', delivery_chat_id='42', goal='Not a private window')
            with run_context.bind_run(ctx):
                self.assertNotIn('Review the saved result', agent.tool_my_agenda())
                self.assertNotIn('linked-window:', agent.tool_my_agenda(view='schedule'))

    def test_owner_line_between_scheduling_and_opening_reaches_model(self):
        from core import notices
        fx = self.fx
        fx.patch.setattr(notices, 'STATE_FILE', agent.BASE / 'memory/.state/notices.json')
        fx.patch.setattr(notices, 'pending_alarm_ids', agent._pending_alarm_ids)
        fx.patch.setenv('PRAXIS_NOTICES', 'on')
        self.assertIn('[linked_window]', self.schedule())
        notice = notices.note_owner_line('RECHECK-438', chat_id=42, message_id=19001)
        self.assertIn(tasks.due()[0]['id'], notice['for_alarms'])
        self.tick(fx.end)
        self.assertIn('RECHECK-438', str(fx.calls[0]))

    def test_pause_in_model_callback_survives_return(self):
        self.assertIn('[linked_window]', self.schedule())
        def pause():
            agent._runs().request_pause(self.fx.rid, actor='owner', reason='manual')
            return self.finish()
        self.tick(pause)
        self.assertEqual(agent._runs().manifest(self.fx.rid)['status'], 'paused')
        self.assertFalse(self.fx.wire or tasks.list_open())

    def test_restart_after_run_creation_releases_no_second_alarm(self):
        self.assertIn('[linked_window]', self.schedule())
        alarm, = tasks.due()
        ctx = run_context.RunContext.create(kind='task_window', goal=alarm['goal'],
                                            principal_id='praxis:self', scope='owner')
        self.assertTrue(tasks.claim_open(alarm['id'], alarm['kind'], run_id=ctx.run_id, linked_alarm=alarm))
        agent._runs().create(ctx, 'own work')
        self.assertEqual(runner._release_stale_task_claims(), [])
        self.assertFalse(tasks.list_open())
        self.assertFalse(asyncio.run(runner._fire_task(alarm)))
