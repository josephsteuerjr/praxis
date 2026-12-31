"""Exercise the translated core, case and delegate contracts, not only their digests."""
import copy
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import activity_service
import agent
import forks_navigation
import forks_runtime
import frame_language
import run_context
import test_forge_worker_durability_2610 as durability
import tool_language
import tool_offerings
import work_hand
from test_general_tool_language_1511 import stock


class ToolContracts(unittest.TestCase):
    def test_localized_calls_keep_query_and_evidence_exact(self):
        query = dict(task_id='code-12345678', action='list', list_sha256='7' * 64, offset=3, limit=7)
        verdict = '复查 {literal} — проверено ?'
        receipt = {'status': 'running', 'detail': verdict}
        for language in frame_language.LANGUAGES:
            with self.subTest(language=language), frame_language.use(language), \
                    patch.object(agent.forge, 'agent', return_value=verdict) as listing, \
                    patch.object(agent.selfdev, 'run_tests', return_value=receipt) as run, \
                    patch.object(agent.selfdev, 'submit', return_value=verdict) as submit:
                offered = {t['name']: t for t in agent.catalog_tools_for(agent.ChannelContext(owner=True))}
                for name in ('coding_agent', 'proposal', 'coding_review', 'project'):
                    source = stock()[name]
                    self.assertEqual(tool_language.sources()[name]['raw'], tool_language.fingerprint(source))
                    self.assertEqual(offered[name], tool_language.apply([source])[0])
                self.assertIn('list_sha256', offered['coding_agent']['description'])
                self.assertIn('review_leads', offered['coding_review']['description'])
                self.assertIn('insufficient', offered['coding_review']['description'])
                self.assertIn('target_old', offered['coding_review']['input_schema']['properties']['paths']['description'])
                self.assertIn('id=...', offered['project']['description'])
                fields = offered['proposal']['input_schema']['properties']
                self.assertEqual(fields['skip_tests']['type'], 'boolean')
                self.assertNotIn('review_id', offered['proposal']['input_schema']['required'])
                self.assertEqual(agent.TOOL_IMPL['coding_agent'](**query), verdict)
                self.assertEqual(listing.call_args.args, (query['task_id'],))
                for key in ('list_sha256', 'offset', 'limit'):
                    self.assertEqual(listing.call_args.kwargs[key], query[key])
                proposal = agent.TOOL_IMPL['proposal']
                self.assertEqual(json.loads(proposal(action='test', id='selected')), receipt)
                submit.assert_not_called()
                values = dict(action='submit', id='selected', title=verdict, review=verdict)
                with self.assertRaises(agent.catalog_families.PreflightRefusal):
                    proposal(**values, skip_tests='false')
                submit.assert_not_called()
                for skip in (None, False, True):
                    args = tool_offerings.dispatch_input('proposal', dict(values, skip_tests=skip))
                    self.assertEqual(proposal(**args), verdict)
                    self.assertIs(submit.call_args.kwargs['skip_tests'], skip is True)
                    self.assertEqual(submit.call_args.kwargs['review'], verdict)
                    self.assertEqual(submit.call_args.kwargs['review_id'], '')
                run.assert_called_once_with('selected')

    def test_linked_alarm_is_a_localized_turn_variant_only(self):
        original = copy.deepcopy(agent.REMIND_SELF_TOOL)
        for language in frame_language.LANGUAGES:
            settings = {'lang': 'en' if language != 'en' else 'ru', 'agent': {'frame_language': language}}
            with self.subTest(language=language), patch.object(frame_language, 'settings', return_value=settings), \
                    patch.dict(os.environ, PRAXIS_CONTINUITY='1', PRAXIS_LINKED_WORK='pilot-v2',
                               PRAXIS_WORK_EXIT='decision-v1'):
                tools = agent.catalog_tools_for(agent.ChannelContext(owner=True))
                reminder = next(t for t in tools if t.get('name') == 'remind_self')
                self.assertIn(frame_language.text('work.linked.alarm'), reminder['description'])
                kind = reminder['input_schema']['properties']['kind']
                self.assertIn('linked_window', kind['enum'])
                self.assertIn('linked_window', kind['description'])
                work, = tool_language.apply([work_hand.TOOL])
                self.assertEqual(work['input_schema']['properties']['next_move']['description'],
                                 frame_language.text('native.schema.local_work.next_move'))
        self.assertEqual(agent.REMIND_SELF_TOOL, original)
        self.assertNotIn('linked_window', original['input_schema']['properties']['kind']['enum'])

    def test_actual_worker_pages_only_with_admitted_variant(self):
        case = durability.WorkerDurability()
        case.setUp()
        self.addCleanup(case.doCleanups)
        for i, language in enumerate(frame_language.LANGUAGES):
            for paged in (False, True):
                packet = {'schema': 1, 'sources': []}
                if paged:
                    packet['delegate_pages'] = 1
                path, request = case.make_request(f'agent-{i}-{int(paged)}', worker_context=packet)
                action = case.response('delegate', 1)
                payload = dict(agent_id='agent-child', kind='result', result_sha256='3' * 64, offset=55, limit=70)
                action.blocks[0]['input'] = dict(action='payload', **payload)
                case.responses = [action, case.response(text='ok')] if paged else [case.response(text='ok')]
                delegate = case.worker.forge.agent = Mock(return_value='{"text":"原文 {x} — текст"}')
                with self.subTest(language=language, paged=paged), frame_language.use(language):
                    self.assertEqual(case.run_worker(path=path, request=request), 0)
                    offered = next(t for t in case.calls[-1]['tools'] if t['name'] == 'delegate')
                    fields = offered['input_schema']['properties']
                    self.assertEqual('payload' in fields['action']['enum'], paged)
                    self.assertEqual('list_sha256' in fields, paged)
                    if paged:
                        self.assertEqual(offered['description'], frame_language.text('worker.schema.paged.tool'))
                        delegate.assert_called_once_with('code-test', 'payload', _parent_request_path=str(path.resolve()), **payload)
                        self.assertIn('原文 {x} — текст', str(case.calls[-1]['messages']))
                    else:
                        delegate.assert_not_called()
                        self.assertEqual(offered, tool_language.apply([case.worker.CONTEXT_DELEGATE_TOOL])[0])


class LookupOffers(unittest.TestCase):
    window = agent.ChannelContext(chat_id='window', owner=True, addressed=True)
    telegram = replace(window, chat_id='42', principal_id='42', origin_message_id=7)
    group = replace(telegram, chat_id='-10077', is_dm=False, telegram_group_source='botapi:77')
    desk = agent.ChannelContext(principal_id=agent.PRAXIS_SELF_PRINCIPAL, _scope_override='owner')

    def setUp(self):
        self.client = Mock()
        self.clock = Mock()
        self.clock.admits_owner.return_value = True
        self.service = self.enterContext(patch.object(activity_service, 'current', return_value=self.client))
        self.life = self.enterContext(patch.object(forks_runtime, 'active', return_value=object()))
        self.enterContext(patch.object(agent, '_helene_continuity', SimpleNamespace(alarm_clock=self.clock), create=True))
        self.enterContext(patch.object(agent, '_is_human_owner', return_value=True))
        self.enterContext(patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off'))

    @contextmanager
    def turn(self, ctx, kind='chat_turn', **changes):
        current = run_context.RunContext.create(kind=kind, goal='synthetic', scope=ctx.scope,
            principal_id=ctx.principal_id or 'unknown', origin_chat_id=ctx.chat_id, delivery_chat_id=ctx.chat_id)
        token = agent._TURN_CHANNEL.set(ctx)
        try:
            with run_context.bind_run(replace(current, **changes)):
                yield current
        finally:
            agent._TURN_CHANNEL.reset(token)

    def assert_offers(self, ctx, expected):
        all_names = {'memory_link', 'activity_sql', 'memory_navigate'}
        stale = [forks_navigation.TOOL, forks_navigation.LINK, activity_service.TOOL]
        offered = {t.get('name') for t in agent.offered_tools_for(ctx)}
        self.assertEqual(offered & all_names, expected)
        with agent._bind_tool_catalog(ctx, override=stale):
            self.assertEqual(agent._catalog_for_turn().keys() & all_names, expected)
            self.assertEqual({name for name in all_names if name in agent._hands_contract_text(ctx)}, expected)
            if 'activity_sql' not in expected:
                self.assertFalse(json.loads(agent.TOOL_IMPL['activity_sql']('status'))['ok'])
                self.client.ask.assert_not_called()

    def test_self_requires_an_actual_private_window_and_services_are_independent(self):
        for kind in ('wake', 'task_window', 'coding_window'):
            with self.subTest(kind=kind), self.turn(self.desk, kind):
                self.assert_offers(self.desk, {'activity_sql', 'memory_navigate'})
        with self.turn(self.desk, 'task_window', hourly_pulse_id='pulse_123456789abc'):
            self.assert_offers(self.desk, {'activity_sql', 'memory_navigate'})
            self.life.return_value = None
            self.assert_offers(self.desk, {'activity_sql'})
            self.life.return_value = object()
        for changes in ({'origin_chat_id': '42'}, {'delivery_chat_id': '42'}, {'principal_id': '42'},
                        {'scope': 'group'}):
            with self.subTest(changes=changes), self.turn(self.desk, 'wake', **changes):
                self.assert_offers(self.desk, set())
        for ctx in (self.group, replace(self.group, owner=False), replace(self.telegram, owner=False)):
            with self.turn(ctx) as current:
                self.assert_offers(ctx, {'activity_sql', 'memory_navigate', 'memory_link'})
                with agent._bind_tool_catalog(ctx), run_context.bind_run(replace(current, principal_id='99')):
                    self.assertFalse(json.loads(agent.tool_activity_sql('status'))['ok'])
        with self.turn(self.window):
            self.life.return_value = None
            self.assert_offers(self.window, {'activity_sql'})
            self.service.return_value = None
            self.assert_offers(self.window, set())
            self.life.return_value = object()
            self.assert_offers(self.window, {'memory_navigate', 'memory_link'})

    def test_owner_catalog_and_pointer_keep_literal_arguments_and_recheck_authority(self):
        literal = "SELECT '中文 {literal} — пример'"
        for ctx in (self.window, self.telegram):
            for ui, language in zip(('zh', 'en', 'fr', 'ru'), ('ru', 'fr', 'zh', 'en')):
                with self.subTest(chat=ctx.chat_id, frame=language), self.turn(ctx) as run, \
                        patch.object(frame_language, 'settings', return_value={'lang': ui, 'agent': {'frame_language': language}}), \
                        patch.object(agent.mailer, 'configured', return_value=True), agent._bind_tool_catalog(ctx):
                    catalog = agent._catalog_for_turn()
                    with patch.object(agent.capabilities, 'describe', return_value='fixture'):
                        snapshot = agent.tool_my_capabilities()
                    for name in ('activity_sql', 'memory_navigate', 'memory_link'):
                        tool = json.loads(agent.tool_describe(name))
                        self.assertEqual(tool, catalog[name])
                        self.assertEqual(tool['description'], frame_language.catalog(language)[f'schema.tool.{name}.description'])
                        self.assertIn(frame_language.text(f'hands.lookup.{name}'), agent._hands_contract_text(ctx))
                        self.assertIn(frame_language.text(f'hands.lookup.{name}'), snapshot)
                        self.assertIn(agent._hand_purpose(tool), agent.hands_pointer_text([tool], frozenset()))
                    self.assertIn('#index', catalog['mail_read']['description'])
                    self.assertIn('#index', catalog['mail_read']['input_schema']['properties']['hash']['description'])
                    self.client.ask.reset_mock()
                    self.client.ask.return_value = dict(ok=True, rows=[[literal]])
                    self.assertEqual(json.loads(agent.tool_activity_sql('sql', literal))['rows'], [[literal]])
                    with run_context.bind_run(replace(run, delivery_chat_id='other')):
                        self.assertFalse(json.loads(agent.tool_activity_sql('sql', literal))['ok'])
                    self.client.ask.assert_called_once()
        ctx = self.desk
        for language in ('ru', 'en', 'fr', 'zh'):
            with self.turn(ctx, 'task_window', hourly_pulse_id='pulse_123456789abc') as run, \
                    frame_language.use(language), agent._bind_tool_catalog(ctx):
                tool = agent._catalog_for_turn()['activity_sql']
                self.assertEqual(tool['description'], frame_language.catalog(language)['schema.tool.activity_sql.description'])
                self.assertIn(frame_language.text('hands.lookup.activity_sql'), agent._hands_contract_text(ctx))
                args = dict(action='sql', query=literal, version='v.1', row_start=3, limit=1, offset=4)
                self.client.ask.reset_mock()
                self.client.ask.return_value = dict(ok=True, rows=[[literal]])
                with patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='on'):
                    page = json.loads(agent.tool_call('activity_sql', json.dumps(args)))
                self.assertEqual(page['rows'], [[literal]])
                self.client.ask.assert_called_once_with(**args, current_run=run.run_id)
                with run_context.bind_run(replace(run, origin_chat_id='42')):
                    self.assertFalse(json.loads(agent.tool_activity_sql(**args))['ok'])
                self.client.ask.assert_called_once()
