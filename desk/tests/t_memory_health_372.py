"""Private journal tools on the installed window/Telegram authority and actual dispatcher."""
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent
import frame_language
import memory_health
import memory_life
import run_context
from run_manager import RunManager
import tool_language
import tool_report
from localharness import alarm_clock, continuity, owner_circle


WINDOW = agent.ChannelContext(chat_id='window', owner=True, addressed=True)
TELEGRAM = replace(WINDOW, chat_id='42', principal_id='42', origin_message_id=7)
TOOLS = {'memory_check', 'memory_repair'}


class MemoryHealthTools(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / 'helene.json'
        self.config.write_text('{"owner":{"name":"Offline"}}', encoding='utf8')
        self.manager = RunManager(self.root)
        self.enterContext(patch.dict(os.environ, PRAXIS_TEST='1', PRAXIS_OWNER_ID='', PRAXIS_TOOLS_POINTERS='off'))
        self.enterContext(patch.object(agent, '_RUN_MANAGER', self.manager))
        self.enterContext(patch.object(agent, '_helene_continuity', None, create=True))
        for obj, attr in ((agent, '_create_durable_run'), (agent, 'resume_durable_run'),
                          (agent, '_is_human_owner'), (agent.run_snapshot, 'write'),
                          (agent._AgentResumeRuntime, '_validate_current_authority')):
            self.enterContext(patch.object(obj, attr, getattr(obj, attr)))
        self.owner_spoke = True
        self.adapter = continuity.Continuity(agent, None, self.config, lambda *args: None)
        self.adapter.install()
        self.adapter.alarm_clock = alarm_clock.AlarmClock(self.adapter, None)
        self.assertTrue(owner_circle.install_owner_identity(agent, lambda: self.owner_spoke))
        memory = self.root / 'memory'
        self.enterContext(patch.multiple(memory_life, MEM_DIR=memory, EVENTS_DIR=memory/'life/events',
                                         _EVENTS_CACHE={}, _EVENT_LOOKUPS={}))
        memory_life.append_event('note', text='private 全文 {raw}', ts=1)
        self.path = memory_life._event_file(1)
        self.clean = self.path.read_bytes()
        self.path.write_bytes(self.clean[:-1])

    @contextmanager
    def turn(self, ctx, kind='chat_turn'):
        run = agent._create_durable_run(ctx=ctx, kind=kind, goal='test', conversation='offline', history=[])
        token = agent._TURN_CHANNEL.set(ctx)
        try:
            with run_context.bind_run(run):
                yield run
        finally:
            agent._TURN_CHANNEL.reset(token)

    def test_window_without_telegram_via_offline_model_and_durable_receipts(self):
        from test_agent_read_admission_230 import sdk_fixture, response
        outputs = []

        def create(**kw):
            if len(kw['messages']) > 1:
                text = next(b['content'] for b in kw['messages'][-1]['content'] if b['type'] == 'tool_result')
                self.assertNotIn('private 全文', text)
                outputs.append(json.JSONDecoder().raw_decode(text)[0])
            index = len(outputs)
            if index == 4:
                return response()
            args = {} if not index else {'day': self.path.stem}
            if index >= 2:
                args.update(action='apply' if index == 2 else 'undo', token=outputs[-1]['token'])
            self.assertEqual(self.path.read_bytes(), self.clean if index == 3 else self.clean[:-1])
            return response(call=dict(name='memory_repair' if index else 'memory_check',
                                      id=f'offline-{index}', input=args))

        with self.turn(WINDOW) as run, sdk_fixture(self.root, create), agent._bind_tool_catalog(WINDOW):
            with patch.object(agent.capabilities, 'describe', return_value='fixture'):
                self.assertIn(frame_language.text('memory.health.private'), agent.tool_my_capabilities())
            tools = [t for t in agent.offered_tools_for(WINDOW) if t.get('name') in TOOLS]
            self.assertEqual(len(tools), 2)
            agent._terminal_tool_loop(system='synthetic', messages=[dict(role='user', content='inspect')],
                                      tools=tools, max_iters=6)
        self.assertEqual([o['status'] for o in outputs], ['damaged', 'preview', 'applied', 'undone'])
        self.assertEqual(self.path.read_bytes(), self.clean[:-1])
        events = list(self.manager.iter_events(run.run_id))
        self.assertEqual([e['side_effect'] for e in events if e['kind'] == 'tool_started'],
                         [False, False, True, True])
        self.assertEqual([e['metadata']['outcome'] for e in events if e['kind'] == 'tool_result'],
                         ['ok', 'ok', 'confirmed', 'confirmed'])

    def test_private_telegram_and_localized_pointer_do_not_take_paths_or_replay_tokens(self):
        self.config.write_text('{"telegram":{"owner_id":"42"}}', encoding='utf8')
        with self.turn(TELEGRAM), patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='on'):
            for ui, language in zip(('zh', 'en', 'fr', 'ru'), ('ru', 'fr', 'zh', 'en')):
                with self.subTest(frame=language), patch.object(frame_language, 'settings', return_value={
                        'lang': ui, 'agent': {'frame_language': language}}), agent._bind_tool_catalog(TELEGRAM):
                    for name in TOOLS:
                        schema = json.loads(agent.tool_describe(name))
                        self.assertEqual(schema['description'], frame_language.catalog(language)[f'schema.tool.{name}.description'])
                        self.assertEqual(agent._hand_purpose(schema), frame_language.text(tool_language.registry()[name]['purpose']))
                        self.assertIn(name, agent._hands_contract_text(TELEGRAM))
                        self.assertFalse(schema['input_schema']['additionalProperties'])
                    args = {'day': self.path.stem, 'action': 'preview'}
                    preview = json.loads(agent.tool_call('memory_repair', json.dumps(args)))
                    self.assertEqual(preview['status'], 'preview')
                    self.assertNotIn(preview['token'], agent._tool_trace_line('memory_repair', args, json.dumps(preview)))
                    bad = json.loads(agent.tool_memory_repair(day='../1970-01-01'))
                    self.assertEqual(bad['reason'], 'invalid_day')
                    self.assertEqual(self.path.read_bytes(), self.clean[:-1])
            with patch.object(memory_health, 'repair', return_value=dict(ok=False, status='unverified', changed=True)):
                report = tool_report.new()
                token = tool_report.attach(report)
                try:
                    agent.tool_memory_repair(day=self.path.stem, action='apply', token=preview['token'])
                    self.assertEqual(report['outcome'], 'in_doubt')
                finally:
                    tool_report.detach(token)
            self.config.write_text('{"telegram":{"owner_id":"99"}}', encoding='utf8')
            with patch.object(memory_health, 'repair') as backend:
                denial = agent.tool_memory_repair(day=self.path.stem, action='apply', token=preview['token'])
                self.assertEqual(json.loads(denial)['reason'], 'private_owner_turn_required')
                backend.assert_not_called()

    def test_no_trust_from_scope_stale_catalog_or_system_trigger(self):
        with patch.object(memory_health, 'check') as check, patch.object(memory_health, 'repair') as repair:
            self.assertEqual(json.loads(agent.tool_memory_check())['status'], 'refused')
            for ctx, spoke, kind in ((WINDOW, False, 'chat_turn'), (WINDOW, True, 'task_window'),
                    (replace(WINDOW, owner=False, _scope_override='owner'), True, 'chat_turn'),
                    (replace(WINDOW, is_dm=False, chat_id='-10099'), True, 'chat_turn'),
                    (replace(WINDOW, owner=False, principal_id=agent.PRAXIS_SELF_PRINCIPAL,
                             _scope_override='owner'), False, 'chat_turn')):
                self.owner_spoke = spoke
                with self.subTest(ctx=ctx, kind=kind), self.turn(ctx, kind), \
                        agent._bind_tool_catalog(ctx, list(agent._MEMORY_HEALTH_TOOLS)):
                    self.assertFalse(TOOLS & {t.get('name') for t in agent.catalog_tools_for(ctx)})
                    self.assertFalse(TOOLS & agent._catalog_for_turn().keys())
                    self.assertNotIn('memory_repair', agent._hands_contract_text(ctx))
                    for name in TOOLS:
                        report = tool_report.new()
                        token = tool_report.attach(report)
                        try:
                            args = {} if name == 'memory_check' else dict(day=self.path.stem, action='apply', token='0'*64)
                            data = json.loads(agent.TOOL_IMPL[name](**args))
                            self.assertEqual((data['reason'], report['outcome']), ('private_owner_turn_required', 'refused'))
                        finally:
                            tool_report.detach(token)
            check.assert_not_called()
            repair.assert_not_called()
