"""The public hand and its actual readers, without a model, clock job or transport."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

import agent
import llm
from run_context import RunContext, bind_run
import tasks
import test_work_overview_1612 as fx
import tool_offerings
import work_cases
import work_store


class Agenda(unittest.TestCase):
    def setUp(self):
        f = self.f = fx.Overview('test_empty_and_call_validation')
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.enterContext(patch.dict('os.environ', PRAXIS_CONTINUITY='1', PRAXIS_TOOLS_EN='on',
                                     PRAXIS_WORK_OVERVIEW='', PRAXIS_LINKED_WORK=''))
        self.enterContext(patch.object(work_store, 'BASE', f.base))
        self.enterContext(patch.object(agent, 'BASE', f.base))
        self.enterContext(patch.object(tasks, 'TASKS', f.memory / 'tasks.json'))
        self.me = RunContext.create(kind='task_window', scope='owner', principal_id='praxis:self', goal='mine')
        self.chat = RunContext.create(kind='chat_turn', scope='owner', principal_id='42', goal='two things',
                                      origin_chat_id='42', delivery_chat_id='42', origin_message_ids=[7])
        self.a = work_cases.execute(self.chat, 'accept', goal='Sheet', next_move='Check price',
                                    wait_for='document', reply_to=7, report_required=True)
        self.b = work_cases.execute(self.chat, 'accept', goal='Calendar', next_move='Read', slot='later',
                                    wait_for='time', when='2035-01-01T10:00:00+04:00', report_required=True)
        self.own = work_cases.execute(self.me, 'accept', goal='Book', next_move='Chapter 2',
                                      personal=True, wait_for='manual')

    def read(self, ctx, view='unified', **kwargs):
        with bind_run(ctx):
            return json.loads(agent.TOOL_IMPL['my_agenda'](view=view, **kwargs))

    def test_scoped_pages_compatibility_and_stale_cursor(self):
        tasks.add('note', 'Private schedule marker')
        with bind_run(self.me):
            legacy = agent.tool_my_agenda()
            self.assertEqual(agent.tool_my_agenda(view='schedule'), legacy)
            self.assertIn('Private schedule marker', legacy)
        page = self.read(self.chat, limit=1)
        self.assertEqual(page['total'], 2)
        self.assertEqual(page['counts'], {'waiting': 2})
        again = self.read(self.chat, limit=1)
        self.assertEqual(again['next'], page['next'])
        after = self.read(self.chat, cursor=page['next'])
        self.assertEqual(after['remaining'], 0)
        self.assertEqual({i['id'] for i in page['items'] + after['items']}, {self.a['id'], self.b['id']})
        for ctx in (replace(self.chat, principal_id='43'), replace(self.chat, scope='group'),
                    replace(self.chat, origin_chat_id='43')):
            self.assertEqual(self.read(ctx)['total'], 0)
            self.assertFalse(self.read(ctx, cursor=page['next'])['ok'])
            self.assertFalse(self.read(ctx, 'work', root=self.a['id'])['ok'])
        self.assertFalse(self.read(self.chat, 'work', root=self.own['id'])['ok'])
        self.assertFalse(self.read(None)['ok'])
        self.assertFalse(self.read(self.me, limit=True)['ok'])
        self.assertFalse(self.read(self.me, view='schedule', cursor='bad')['ok'])
        self.assertEqual([x['id'] for x in self.read(self.me, group='option')['items']], [self.own['id']])
        work_cases.execute(self.chat, 'revise', work_id=self.b['id'], revision=1, next_move='New calendar')
        self.assertIn('restart', self.read(self.chat, cursor=page['next'])['error'])
        with patch.dict('os.environ', PRAXIS_CONTINUITY='0'):
            self.assertFalse(self.read(self.me)['ok'])

    def test_public_schema_strict_nullable_and_pointer(self):
        channel = agent.ChannelContext(chat_id=None, principal_id='praxis:self', is_dm=True,
                                       owner=False, known=True, _scope_override='owner')
        catalog = {t['name']: t for t in agent.catalog_tools_for(channel, include_profile=False)}
        schema = llm._openai_strict_schema(catalog['my_agenda']['input_schema'])
        self.assertIn('unified', str(schema))
        self.assertIn('view?', agent._hand_signature(catalog['my_agenda']))
        raw = dict.fromkeys(schema['required']) | dict(view='unified', group='option')
        args = tool_offerings.dispatch_input('my_agenda', raw)
        self.assertEqual(self.read(self.me, **args)['items'][0]['goal'], 'Book')
        with patch.dict('os.environ', PRAXIS_CONTINUITY='0'):
            old = next(t for t in agent.catalog_tools_for(channel, include_profile=False) if t['name'] == 'my_agenda')
            self.assertEqual(old['input_schema']['properties'], {})

    def test_mixed_inventory_no_repair_no_duplicate_alarm(self):
        self.f.review()
        self.f.write('.state/telegram_followups.json', {'items': [{'status':'pending'}]})
        self.f.write('mailbox.json', {'1': {'status':'send_unknown', 'body':'MAIL BODY'}})
        self.f.write('.state/sleep.json', {'last_run_ts': 123})
        self.f.write('desires/events.jsonl', dict(schema='praxis.desire.event.v1', desire_id='desire-water',
                     state=dict(status='active', statement='Watercolour', next_move='Mix')))
        self.f.write('work/tasks/damaged/TASK.md', 'bad card with secret body')
        self.f.write('.panic', '')
        self.f.write('.outbox/events.jsonl', '{')
        old = work_store.open_card(goal='Open question')
        tasks.add('wake', 'Wake once', work_id=old['id'])
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.f.base.rglob('*')}
        before = snapshot()
        for _ in range(2):
            page = self.read(self.me, limit=50)
            self.assertTrue(page['ok'], page)
            self.assertTrue(page['partial'])
            self.assertIn('.panic', page['controls'])
            self.assertIn('maintenance', page['counts'])
            self.assertEqual(page['items'][0]['group'], 'stop')
            by_id = {it['id']: it for it in page['items']}
            self.assertEqual(by_id[old['id']]['alarms'], 1)
            self.assertFalse(any(it['kind'] == 'alarm' for it in page['items']))
            self.assertIn('Wake once', str(self.read(self.me, 'work', root=old['id'])))
            self.assertIn('Watercolour', str(page))
            self.assertIn('damaged', str(self.read(self.me, 'reconciliation')))
            self.assertIn(fx.ROOT, by_id)
            self.assertNotIn(fx.REVIEWER, by_id)
            self.assertNotIn('MAIL BODY', str(page))
            self.assertNotIn('secret body', str(page))
            self.assertNotIn('Watercolour', str(self.read(self.chat)))
        self.assertEqual(before, snapshot())

    def test_unknown_does_not_close_or_show_body(self):
        wid = self.a['id']
        work_cases.execute(self.chat, 'finish', revision=1, work_id=wid, evidence='read', report_text='hidden answer')
        work_cases.update(wid, lambda row: row['continuity']['report'].update(state='unknown'))
        page = self.read(self.me, 'reconciliation')
        item = next(it for it in page['items'] if it['id'] == wid)
        self.assertEqual((item['state'], item['report_state']), ('verifying', 'unknown'))
        self.assertNotIn('hidden answer', str(self.read(self.me, 'work', root=item['key'])))
        self.assertEqual(work_store.card(wid)['revision'], 3)

    def test_interrupted_mail_and_paused_predecessor(self):
        import scheduled_email
        import run_manager
        self.f.write('mailbox.json', {'one': {'status':'sending', 'body':'do not display'}})
        ledger = scheduled_email.ScheduledEmailLedger(self.f.memory / '.state/scheduled_email')
        job = dict(id='12345678', when='2020-01-02T00:00:00Z', kind='email', goal='do not display')
        key = ledger.prepare(job)['key']
        ledger.begin_attempt(key)
        ledger.reconcile(key, 'no confirmation')
        mgr = run_manager.RunManager(self.f.base)
        mgr.create(self.me, 'held')
        mgr.transition(self.me.run_id, 'running')
        mgr.transition(self.me.run_id, 'paused')
        old = work_store.open_card(goal='Open question', run_id=self.me.run_id)
        tasks.add('wake', 'Later', work_id=old['id'])
        page = self.read(self.me, 'reconciliation')
        self.assertEqual(page['facts']['mail']['sending'], 1)
        self.assertEqual({it['kind'] for it in page['items']}, {'mail','scheduled_email'})
        self.assertNotIn('do not display', str(page))
        alarm, = self.read(self.me, 'work', root=old['id'])['executions']
        self.assertEqual((alarm['group'], alarm['prior']), ('waiting', ['paused']))

    def test_self_and_wake_guidance_follow_enabled_contract(self):
        for build in (agent._task_window_frame, agent._wake_frame):
            self.assertIn('personal=true', build('connected'))
            self.assertIn('my_agenda(view="unified")', build('connected'))
            with patch.dict('os.environ', PRAXIS_CONTINUITY='0'):
                self.assertNotIn('personal=true', build('connected'))
                self.assertIn('remind_self', build('connected'))

    def test_prefix_does_not_invent_missing_predecessor_and_chat_detail_skips_scan(self):
        import run_manager, work_overview
        mgr = run_manager.RunManager(self.f.base)
        mgr.create(self.chat, 'sheet')
        mgr.transition(self.chat.run_id, 'running')
        mgr.transition(self.chat.run_id, 'done')
        wid = self.a['id']
        work_cases.execute(self.chat, 'revise', work_id=wid, revision=1, wait_for='ready')
        self.assertNotIn(wid, str(self.read(self.me, 'reconciliation', run_prefix='other')))
        with patch.object(work_overview._Files, 'ids', side_effect=AssertionError('unexpected inventory')):
            self.assertEqual(self.read(self.chat, 'work', root='case:'+wid)['root']['state'], 'ready')
            self.assertFalse(self.read(replace(self.chat, principal_id='77'), 'work', root=wid)['ok'])

    def test_linked_source_not_done_is_visible_as_a_return_blocker(self):
        import test_work_lifecycle_1612 as linked
        h = linked.Work()
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.ctx = h.manager.create(h.ctx, 'durable')
        rid = h.ctx.run_id
        h.manager.transition(rid, 'running')
        h.start()
        root = self.read(h.owner, 'work', root=linked.ROOT)['root']
        self.assertEqual((root['source_run'], root['prior'], root['group']), (rid, ['running'], 'waiting'))
        self.assertTrue(root['reconciliation_required'])
        self.assertFalse(root['work']['report_required'])
        h.manager.transition(rid, 'done')
        self.assertNotIn('prior', self.read(h.owner, 'work', root=linked.ROOT)['root'])

    def test_real_linked_reservation_joins_by_bundle_not_accepting_chat(self):
        import test_work_lifecycle_1612 as linked
        h = linked.Work()
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.start()
        h.record()
        claim = h.reserve()
        run = RunContext.create(kind='task_window', scope='owner', principal_id='praxis:self',
                                run_id=claim['run_id'], goal=claim['goal'])
        h.manager.create(run, 'bundle')
        h.manager.transition(run.run_id, 'running')
        h.manager.transition(run.run_id, 'in_doubt')
        result = self.read(h.owner, 'work', root=linked.ROOT)
        self.assertTrue(result['root']['reconciliation_required'])
        self.assertIn(run.run_id, [part['id'] for part in result['executions']])
        self.assertNotIn(claim['goal'], str(result))
