"""A reminder cannot accidentally stand in for a human commitment."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import agent
import run_context
import test_work_strict_1912 as strict
import work_cases
import work_hand
import work_lifecycle as work
import work_store


class ReportingChoice(unittest.TestCase):
    def setUp(self):
        self.fx = strict.StrictWork('test_strict_starts_preserve_independent_wire_and_replay')
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.h = h = self.fx.h
        self.enterContext(patch.object(work_store, 'BASE', h.base))
        self.enterContext(patch.dict('os.environ', PRAXIS_CONTINUITY='1'))
        self.ctx = h.manager.create(replace(h.ctx, kind='chat_turn', scope='owner',
                                            origin_chat_id='4321', delivery_chat_id='4321'), 'DM')
        h.manager.transition(self.ctx.run_id, 'running')

    def test_old_shape_and_strict_null_cannot_start_new_linked_dm_work(self):
        raw = self.fx.start_wire()
        self.assertIsNone(raw['work']['report_required'])
        self.assertIn('report_required', self.fx.invoke(self.ctx, 'coding_session', raw, 'null'))
        old = dict(raw, work=dict(self.h.start_args['work']))
        self.assertIn('report_required', self.fx.invoke(self.ctx, 'coding_session', old, 'old'))
        self.assertIsNone(self.h.row())
        self.assertFalse(list(self.h.memory.rglob('intent.json')))
        raw['work']['report_required'] = False
        for resume in (False, True):
            receipt = self.fx.invoke(self.ctx, 'coding_session', raw, 'new', resume=resume)
            self.assertIs(json.loads(receipt.splitlines()[-1])['work']['reporting_choice'], False)
            self.assertIs(self.h.row()['reporting_choice'], False)
            self.assertIsNone(self.h.row()['report'])
            self.assertEqual(self.h.row()['revision'], 1)

    def test_frozen_pre_upgrade_offer_still_converts_on_resume(self):
        import copy
        import llm
        tool = copy.deepcopy(next(t for t in self.fx.tools if t['name'] == 'coding_session'))
        fields = tool['input_schema']['properties']['work']['properties']
        del fields['blocked_by']
        fields.pop('automatic_return', None)  # also absent in that pre-upgrade offer
        tool = json.loads(json.dumps(tool))  # checkpoint boundary
        old = llm.tools_to_openai([tool])[0]['function']['parameters']
        short, extended, empty = old['properties']['work']['anyOf']
        self.assertEqual(short['properties']['action']['enum'], fields['action']['enum'])
        self.assertEqual(extended['required'][:5], ['report_required', 'report_text', 'cancel_reason',
                                                  'resume_barrier', 'action'])
        self.assertNotIn('blocked_by', extended['properties'])
        self.assertEqual(empty, {'type': 'null'})

    def test_choice_on_wire_and_persisted_promise(self):
        variants = self.fx.schema['coding_session']['properties']['work']['anyOf'][:-1]
        for action, field in [('accept', 'report_required'), ('block', 'blocked_by')]:
            offered = [v for v in variants if action in v['properties']['action']['enum']]
            self.assertTrue(offered)
            self.assertTrue(all(field in v['required'] for v in offered))
        raw = self.fx.start_wire()
        raw['work']['report_required'] = True
        out = self.fx.invoke(self.ctx, 'coding_session', raw, 'report')
        self.assertIs(json.loads(out.splitlines()[-1])['work']['reporting_choice'], True)
        row = self.h.row()
        self.assertEqual(row['report']['delivery']['state'], 'owed')
        self.assertEqual(row['report']['promise']['address']['reply_to'], 42)
        self.assertTrue(work.view(row)['report_required'])

    def test_ordinary_choice_missing_null_false_and_true(self):
        with run_context.bind_run(self.ctx):
            def offer(call, **kw):
                return json.loads(work_hand.invoke(call, action='accept', goal='Check', next_move='Read', **kw))
            for k, kwargs in enumerate(({}, dict(report_required=None), dict(report_required=0))):
                self.assertFalse(offer(str(k), **kwargs)['ok'])
            self.assertFalse(work_cases.rows())
            for value in (False, True):
                result = offer(str(value), slot=str(value), report_required=value)
                self.assertTrue(result['ok'], result)
                saved = work_store.card(result['id'])['continuity']
                self.assertIs(saved['reporting_choice'], value)
                self.assertIs(saved['report_required'], value)
