"""Local case offers on the provider wire, and literal decisions through TOOL_IMPL."""
import copy
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import agent
import frame_language
import llm
import run_context
import tool_language
import tool_offerings
import tool_report
import work_hand
import work_origin
import work_store


class LocalWorkHand(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(work_store, 'BASE', root))
        self.enterContext(patch.object(agent, 'BASE', root))
        self.enterContext(patch.dict(os.environ, PRAXIS_CONTINUITY='1', PRAXIS_LINKED_WORK='pilot-v2',
                                    PRAXIS_CHAT_REPLY_HAND='on', PRAXIS_TOOLS_POINTERS='off'))
        self.channel = agent.ChannelContext(owner=True, chat_id='window')
        current = run_context.RunContext.create(kind='chat_turn', goal='fixture', scope='owner',
            principal_id='unknown', origin_chat_id='window', delivery_chat_id='window')
        self.enterContext(run_context.bind_run(current))
        # The harness tests verify the actual window source. Here only that
        # binding is synthetic: use the real store, dispatcher arguments and card.
        source = dict(run_id=current.run_id, kind=current.kind, scope=current.scope,
                      principal_id=current.principal_id, chat_id='window', owner_stamp='synthetic',
                      ingress_id='note:20261226T104000000001Z', message_ids=[])
        self.enterContext(patch.object(work_origin, 'source', return_value=source))
        self.enterContext(patch.object(work_origin, 'verify', return_value=True))

    def offers(self):
        return [t for t in agent.offered_tools_for(self.channel) if t.get('name') in ('work', 'my_agenda')]

    def test_availability_follows_run_not_channel_and_restores_legacy_shape(self):
        for binding in (run_context.bind_run(None), patch.dict(os.environ, PRAXIS_CONTINUITY='0'),
                        patch.object(work_origin, 'source', side_effect=ValueError('case_source_unavailable'))):
            with binding:
                agenda, = self.offers()
                self.assertEqual(agenda['name'], 'my_agenda')
                self.assertEqual(agenda['input_schema']['properties'], {})
                self.assertNotIn(work_hand.hint(), agent._hands_contract_text())
                self.assertFalse(json.loads(work_hand.tool_work(action='accept'))['ok'])
        self.assertEqual(work_store.task_ids(include_cases=True), [])
        with patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='on'):
            self.assertCountEqual([t['name'] for t in self.offers()], ['work', 'my_agenda'])

    def test_native_and_strict_schemas_arrive_at_all_three_client_boundaries(self):
        class Captured(Exception):
            pass

        stop = Mock(side_effect=Captured)
        client = NS(base_url='https://fixture.invalid/v1', api_key='fixture', responses=NS(create=stop),
                    chat=NS(completions=NS(create=stop)), messages=NS(stream=stop))
        before = copy.deepcopy((work_hand.TOOL, work_hand.AGENDA))
        for language in frame_language.LANGUAGES:
            settings = {'lang': 'zh' if language != 'zh' else 'en', 'agent': {'frame_language': language}}
            with self.subTest(language=language), patch.object(frame_language, 'settings', return_value=settings):
                offers = self.offers()
                self.assertCountEqual([t['name'] for t in offers], ['work', 'my_agenda'])
                system = 'private owner channel\n' + agent._hands_contract_text()
                self.assertIn(frame_language.catalog(language)['work.local.hint'], system)
                for protocol in (llm._call_openai, llm._call_responses, llm._call_anthropic):
                    with self.assertRaises(Captured):
                        protocol(client, 'fixture-model', system=system, messages=[dict(role='user', content='go')],
                                 tools=offers, max_tokens=80, thinking=None)
                    request = stop.call_args.kwargs
                    if protocol is llm._call_openai:
                        self.assertEqual(request['messages'][0]['content'], system)
                    else:
                        self.assertEqual(request.get('instructions', request.get('system')), system)
                    wire = request['tools']
                    self.assertEqual(len(wire), 2)
                    for item in wire:
                        tool = item.get('function', item)
                        name = tool['name']
                        rule, = tool_language.native_registry()[name]
                        projected = next(t for t in offers if t['name'] == name)
                        self.assertTrue(tool['description'].startswith(frame_language.text(rule['descriptions'][0]['key'])))
                        original = projected['input_schema']
                        if protocol is llm._call_anthropic:
                            self.assertEqual(tool['input_schema'], original)
                            continue
                        if protocol is llm._call_responses:
                            self.assertIs(tool['strict'], True)
                        schema = tool['parameters']
                        self.assertIs(schema['additionalProperties'], False)
                        self.assertEqual(schema['required'], list(original['properties']))
                        for key, field in original['properties'].items():
                            expected = field if key == 'action' else {'anyOf': [field, {'type': 'null'}]}
                            self.assertEqual(schema['properties'][key], expected)
        self.assertEqual(before, (work_hand.TOOL, work_hand.AGENDA))

    def dispatch(self, call_id, **values):
        schema = llm._openai_strict_schema(work_hand.TOOL['input_schema'])
        wire = dict.fromkeys(schema['required']) | values
        args = tool_offerings.dispatch_input('work', wire)
        token = agent._TOOL_EXECUTION.set({'call_id': call_id, 'args': args, 'tool': 'work'})
        slot = tool_report.new()
        receipt = tool_report.attach(slot)
        try:
            result = json.loads(agent.TOOL_IMPL['work'](**args))
            self.assertEqual(slot['outcome'], 'ok' if result['ok'] else 'refused')
            return result
        finally:
            tool_report.detach(receipt)
            agent._TOOL_EXECUTION.reset(token)

    def test_strict_null_is_not_false_and_delivery_is_not_inferred(self):
        raw = 'Échéance {case} 中文: 42\n  Смета $&'
        fields = dict(action='accept', goal=raw, next_move=raw, wait_for='manual')
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                result = self.dispatch('missing', **fields)
                self.assertEqual(result, dict(ok=False, error='report_required',
                    hint=frame_language.catalog(language)['work.local.error.report_required']))
        self.assertFalse(work_store.task_ids(include_cases=True))
        row = self.dispatch('first', report_required=False, **fields)
        self.assertFalse(row['continuity']['report_required'])
        self.assertEqual(row['continuity']['source']['call_id'], 'first')
        self.assertEqual(row['goal'], raw)
        self.assertEqual(work_store.card(row['id'])['continuity']['next_move'], raw)
        self.assertEqual(self.dispatch('first', report_required=False, **fields), row)
        second = self.dispatch('second', report_required=True, slot='report', **fields)
        args = dict(action='finish', work_id=second['id'], revision=second['revision'], evidence=raw)
        self.assertEqual(self.dispatch('missing-report', **args)['error'], 'report_text')
        self.assertEqual(self.dispatch('too-long', **args, report_text='🐍' * 1901)['error'], 'invalid_report_text')
        with frame_language.use('zh'):
            sent = self.dispatch('finish', **args, report_text=raw)
        self.assertEqual(sent['status'], 'verifying')
        self.assertEqual(sent['continuity']['report'], {'state': 'ready', 'text': raw})
        self.assertEqual(self.dispatch('finish', **args, report_text=raw), sent)
        self.assertEqual(work_store.card(second['id'])['evidence'], [raw])

    def test_schema_excludes_donor_only_fields_and_rejects_dispatcher_overrides(self):
        props = work_hand.TOOL['input_schema']['properties']
        self.assertCountEqual(props['wait_for']['enum'], ('time', 'message', 'document', 'ready', 'manual'))
        self.assertCountEqual(props['time_rule']['enum'], ('either', 'both'))
        agenda = work_hand.AGENDA['input_schema']['properties']
        self.assertEqual(set(agenda), {'view', 'root', 'cursor', 'limit'})
        self.assertEqual(agenda['view']['enum'], ['work', 'runs'])
        import copy
        offered = copy.deepcopy({'work': work_hand.TOOL, 'my_agenda': work_hand.AGENDA})
        work_hand.extend_offer(offered)
        variant = offered['work']['input_schema']['properties']
        self.assertEqual(variant['wait_for']['enum'][-2:], ['forge', 'all'])
        self.assertEqual(variant['workers']['items']['required'], ['forge_task', 'forge_agent'])
        self.assertEqual(offered['my_agenda']['input_schema']['properties']['view']['enum'],
                         ['work', 'runs', 'unified', 'reconciliation'])
        for key in ('workers', 'forge_task', 'forge_agent'):
            self.assertIn(key, variant)
            self.assertNotIn(key, props)
            result = json.loads(work_hand.invoke('bound', action='accept', goal='test', next_move='read',
                                                report_required=False, **{key: 'other'}))
            self.assertEqual(result['error'], 'invalid_workers' if key == 'workers' else 'wait_for')
        for key in ('personal', 'reply_to', 'ctx', '_call_id', 'call_id'):
            self.assertNotIn(key, props)
            result = json.loads(work_hand.invoke('bound', action='accept', **{key: 'other'}))
            self.assertEqual(result['error'], 'fields')
        self.assertFalse(work_store.task_ids(include_cases=True))
