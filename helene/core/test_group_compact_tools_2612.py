"""A group recap is read in full and saved only for this attested ingress."""
import contextlib
from dataclasses import replace
import json
import os
from types import SimpleNamespace
import unittest
from unittest import mock

import agent
import frame_language
import tool_language
import tool_offerings
import tool_profile
import tool_report


GROUP = agent.ChannelContext(chat_id='-1001777', room_id='-1001777', is_dm=False,
                             telegram_group_source='telegram', origin_message_id=12)
TOPIC = replace(GROUP, chat_id='-1001777__topic__19', owner=True)
DESK = replace(TOPIC, room_id=TOPIC.chat_id, telegram_group_source='botapi:4321')
DM = agent.ChannelContext(chat_id='42', owner=True)
NEW = {'compact_prepare', 'compact_write'}
RAW = '  {author} 🐍\nВопрос? 中文 \r\n  '


@contextlib.contextmanager
def channel(ctx, *, read=False):
    turn = agent._TURN_CHANNEL.set(ctx)
    execution = agent._TOOL_EXECUTION.set({'_compact_read': read})
    report = tool_report.new()
    token = tool_report.attach(report)
    try:
        yield report
    finally:
        tool_report.detach(token)
        agent._TOOL_EXECUTION.reset(execution)
        agent._TURN_CHANNEL.reset(turn)


class GroupCompactTools(unittest.TestCase):
    def test_native_also_under_legacy_and_authored_pointer_profiles(self):
        ledger = tool_profile.Ledger(True, b'', (), {})
        with mock.patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='on', PRAXIS_TOOL_PROFILE_OVERRIDE='pointers'), \
                mock.patch.object(agent, 'NATIVE_HAND_NAMES', agent._NATIVE_CORE):
            for ctx in (GROUP, TOPIC, DESK, replace(DESK, chat_id='-1001777__topic__1', room_id=None)):
                with self.subTest(ctx=ctx):
                    names = tool_offerings.local_function_names(agent.offered_tools_for(ctx))
                    self.assertTrue(NEW <= names)
                    plan = agent._tool_offering_plan(ctx, ledger=ledger)
                    if ctx.owner:
                        self.assertEqual(plan.profile['mode'], 'pointers')
                        self.assertTrue(NEW <= set(plan.profile['pinned_names']))
                        self.assertTrue(NEW <= tool_offerings.local_function_names(agent.offered_tools_for(ctx, plan)))
                        self.assertNotIn('memory_compact', plan.profile['pointer_text'])
                    else:
                        self.assertIsNone(plan)  # no grant of profile editing to other speakers
                    with agent._bind_tool_catalog(ctx, plan=plan):
                        self.assertNotIn('memory_compact', agent._catalog_for_turn())
                        self.assertTrue(NEW <= agent._catalog_for_turn().keys())
                        self.assertFalse(agent._unwrap_dispatch({'name': 'call', 'input': {'name': 'memory_compact'}})[1])
                    self.assertNotIn('memory_compact', agent._hands_contract_text(ctx))
                    for name in NEW:
                        self.assertIn(name, agent._hands_contract_text(ctx))
        self.assertIn('memory_compact', tool_offerings.local_function_names(agent.catalog_tools_for(DM)))
        self.assertNotIn('compact_prepare', agent._hands_contract_text(DM))
        with channel(DESK):
            self.assertEqual(json.loads(agent.tool_memory_compact('prepare'))['reason'], 'group_compact_tools_required')

    def test_wrong_or_unattested_ingress_never_reaches_storage(self):
        wrong = (DM, replace(GROUP, telegram_group_source=''), replace(GROUP, telegram_group_source='botapi:0'),
                 replace(TOPIC, telegram_group_source='botapi:01'), replace(TOPIC, chat_id='matrix:-1001777'),
                 replace(TOPIC, origin_message_id=None), replace(TOPIC, room_id='-1001778'),
                 replace(TOPIC, _scope_override='owner'), replace(DESK, is_dm=True),
                 replace(DESK, room_id='-1001777__topic__18'))
        with mock.patch.object(agent.memory_life, 'group_compact_prepare') as prepare, \
                mock.patch.object(agent.memory_life, 'group_compact_write') as write:
            for ctx in wrong:
                with self.subTest(ctx=ctx), channel(ctx, read=True):
                    self.assertFalse(NEW & tool_offerings.local_function_names(agent.catalog_tools_for(ctx)))
                    with agent._bind_tool_catalog(ctx, list(agent._GROUP_COMPACT_TOOLS)):
                        self.assertFalse(NEW & agent._catalog_for_turn().keys())
                    self.assertEqual(json.loads(agent.tool_compact_prepare(1, 2))['reason'], 'ordinary_telegram_group_required')
                    self.assertEqual(json.loads(agent.tool_compact_write('token', RAW))['reason'], 'ordinary_telegram_group_required')
            with channel(GROUP):
                with mock.patch.object(agent, '_current_run_kind', return_value='task_window'):
                    self.assertFalse(agent._ordinary_telegram_group(GROUP))
                for lo, hi in ((True, 3), (1, False), ('1', 3), (0, 3), (4, 3)):
                    self.assertEqual(json.loads(agent.tool_compact_prepare(lo, hi))['reason'], 'invalid_message_bounds')
                self.assertEqual(json.loads(agent.tool_compact_write('token', '  '))['reason'], 'snapshot_and_text_required')
            prepare.assert_not_called()
            write.assert_not_called()

    def test_shared_turn_does_not_name_another_journal(self):
        failure = dict(ok=False, reason='compact_evidence_unavailable', folded=0, retained_text=RAW,
                       evidence_issue=dict(day='2000-01-01', line=42, reason='nul_gap'), next_step='memory_check')
        with channel(DESK, read=True), mock.patch.object(agent.memory_life, 'group_compact_write', return_value=failure):
            reply = json.loads(agent.TOOL_IMPL['compact_write']('snapshot', RAW))
        self.assertNotIn('evidence_issue', reply)
        self.assertEqual(reply['retained_text'], RAW)
        self.assertEqual(reply['next_step'], 'private_owner_check')

    def test_frame_language_changes_help_not_arguments_or_receipts(self):
        draft = {'ok': True, 'snapshot': 'secret-draft', 'count': 1, 'messages': [{'line': RAW * 400}]}
        saved = {'ok': True, 'folded': 1, 'compact_id': 'saved', 'remaining': 5}
        for ui, language in zip(('zh', 'en', 'fr', 'ru'), ('ru', 'fr', 'zh', 'en')):
            with self.subTest(frame=language), mock.patch.object(frame_language, 'settings', return_value={
                    'lang': ui, 'agent': {'frame_language': language}}), \
                    mock.patch.object(agent.memory_life, 'group_compact_prepare', return_value=draft) as prepare, \
                    mock.patch.object(agent.memory_life, 'group_compact_write', return_value=dict(saved, recap=RAW, source_ids=['id'])) as write:
                schemas = {t.get('name'): t for t in agent.catalog_tools_for(DESK)}
                for name, keys in [('compact_prepare', ['from_id', 'to_id']), ('compact_write', ['snapshot', 'text'])]:
                    self.assertEqual(schemas[name]['description'], frame_language.catalog(language)[f'schema.tool.{name}.description'])
                    self.assertEqual(schemas[name]['input_schema']['required'], keys)
                    self.assertEqual(list(schemas[name]['input_schema']['properties']), keys)
                    self.assertEqual(agent._hand_purpose(schemas[name]), frame_language.text(tool_language.registry()[name]['purpose']))
                with channel(DESK) as receipt, mock.patch.object(agent.frame_epoch, 'max_chars', return_value=50000):
                    output = agent.TOOL_IMPL['compact_prepare'](7, 7)
                    self.assertEqual(receipt['outcome'], 'ok')
                    self.assertEqual(json.loads(output), draft)
                    prepare.assert_called_once_with(DESK.chat_id, 7, 7, botapi_account='4321')
                    refusal = json.loads(agent.tool_compact_write('secret-draft', RAW))
                    self.assertEqual(receipt['outcome'], 'refused')
                    self.assertEqual(refusal['hint'], frame_language.text('memory.group.prepare_first'))
                    write.assert_not_called()
                with channel(DESK, read=True) as receipt:
                    self.assertEqual(json.loads(agent.TOOL_IMPL['compact_write']('secret-draft', RAW)), saved)
                    self.assertEqual(receipt['outcome'], 'ok')
                    write.assert_called_once_with(DESK.chat_id, 'secret-draft', RAW, botapi_account='4321')
                with channel(TOPIC), mock.patch.object(agent.frame_epoch, 'max_chars', return_value=len(output)-1):
                    short = json.loads(agent.tool_compact_prepare(7, 7))
                    self.assertEqual(short['reason'], 'range_too_large')
                    self.assertNotIn('snapshot', short)
                    prepare.assert_called_with(TOPIC.chat_id, 7, 7)
                budget = agent._tool_inline_chars('compact_prepare', output)
                self.assertGreater(budget, 4000)
                ref = {'inline': agent.run_manager.RunManager._inline_text(output, budget)}
                self.assertFalse(ref['inline']['truncated'])
                self.assertEqual(json.loads(agent._result_for_model(ref).partition('\n')[0]), draft)
                self.assertEqual(agent._tool_inline_chars('other', output), 4000)
                for name in NEW:
                    trace = agent._tool_trace_line(name, {'text': RAW, 'snapshot': 'secret-draft'}, output)
                    self.assertNotIn('secret-draft', trace)
                    self.assertNotIn('{author}', trace)
        self.assertFalse(agent._tool_has_side_effect('compact_prepare', {}))
        self.assertTrue(agent._tool_has_side_effect('compact_write', {}))

    def test_read_requires_complete_prior_result_in_this_run_not_sibling_or_quoted_history(self):
        request = dict(role='assistant', content=[dict(type='tool_use', name='compact_prepare', id='a')])
        raw = json.dumps(dict(snapshot='x', count=1, messages=[dict(line=RAW)], ok=True))
        result = dict(type='tool_result', tool_use_id='a', content=raw + '\n[ResultRef run=this]')
        response = dict(role='user', content=[result])
        self.assertTrue(agent._compact_read([request, response], 'x'))
        self.assertFalse(agent._compact_read([request], 'x'))
        self.assertFalse(agent._compact_read([request, response], 'other'))
        for change in (dict(tool_use_id='b'), dict(content=raw[:-4]), dict(is_error=True),
                       dict(content=json.dumps(dict(snapshot='x', ok=True, count=1, messages='x')))):
            self.assertFalse(agent._compact_read([request, dict(role='user', content=[dict(result, **change)])], 'x'))
        with mock.patch.object(agent.run_context, 'current_run', return_value=SimpleNamespace(run_id='this')), \
                mock.patch.object(agent, '_runs') as runs:
            runs.return_value.iter_events.return_value = []
            self.assertFalse(agent._compact_read([request, response], 'x'))
            ref = {'inline': {'truncated': False, 'head': raw}}
            runs.return_value.iter_events.return_value = [dict(kind='tool_result', name='compact_prepare', call_id='a', result=ref)]
            self.assertTrue(agent._compact_read([request, response], 'x'))
            pointer = dict(role='assistant', content=[dict(type='tool_use', name='call', id='a', input={'name': 'compact_prepare'})])
            self.assertTrue(agent._compact_read([pointer, response], 'x'))
            ref['inline']['truncated'] = True
            self.assertFalse(agent._compact_read([request, response], 'x'))
