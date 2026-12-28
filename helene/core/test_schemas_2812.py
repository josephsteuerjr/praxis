"""Exercise the translated core, case and delegate contracts, not only their digests."""
import copy
import json
import os
import unittest
from unittest.mock import Mock, patch

import agent
import frame_language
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
