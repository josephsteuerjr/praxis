"""Offline FIRST vs canonical on the edition's actual source and model boundary."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import agent
import context_policy
import frame_continuation as fc
import frame_dossiers
import frame_epoch
import frame_layout


def row(mid, text, own=False):
    return dict(id=f'event-{mid}', source_id=str(mid), line=text, direction='out' if own else 'in')


class CanonicalGroups(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.object(context_policy, 'PATH', root / 'policy.json'))
        self.enterContext(patch.dict(os.environ, PRAXIS_FRAME_CONTINUATION='on', PRAXIS_KEAT='off',
                                     PRAXIS_KEAT_CAPTURE='off', PRAXIS_FRAME_SHADOW='off',
                                     PRAXIS_FRAME_MEASURE='off', PRAXIS_FRAME_V6='off'))
        frame_layout.begin()
        self.addCleanup(frame_layout.reset)
        self.ctx = agent.ChannelContext(chat_id='-100811__topic__5', room_id='-100811',
                                        is_dm=False, principal_id='102')
        self.source = dict(chat=self.ctx.chat_id, source=str(root), generation={'frontier': []},
                           admission={'owner': 'one'}, cache_root=str(root / 'cache'),
                           rows=[row(1, '  earlier  '), row(2, '  accepted  ', True), row(3, 'first')])

    def policy(self, mode):
        value = dict(context_policy.LEGACY, schema=context_policy.SCHEMA, continuation_mode=mode)
        context_policy.PATH.write_text(json.dumps(value), encoding='utf-8')

    def plan(self, evidence, *, authored_group=False, mark=''):
        history, text = fc.dialogue(self.source['rows'], exact=self.source.get('exact_dialogue', False))
        with fc.bind_source(self.source, lambda: copy.deepcopy(self.source)):
            history, text = fc.admit_bound(self.ctx, history, text)
            messages = copy.deepcopy(history) + [dict(role='user', content=f'{evidence}\n{text}')]
            if mark:
                messages[0]['content'] = mark + messages[0]['content']
            return fc.prepare(ctx=self.ctx, history=history, user_msg=text, messages=messages,
                              system='test', tools=[], model_key='synthetic', prefix_messages=[],
                              hands=False, render=frame_layout.tape, authored_group=authored_group)

    def send(self, plan):
        with fc.bind(plan):
            fc.dispatch(system='test', messages=plan.messages, tools=[])
            fc.observe(system='test', messages=plan.messages, tools=[])

    def test_switch_both_ways_and_decline_unproved_policy(self):
        context_policy.PATH.write_text('{', encoding='utf-8')
        first = self.plan('old evidence')
        self.assertEqual(first.schema, fc.SCHEMA)
        self.send(first)
        self.source['rows'] += [row(4, 'answer', True), row(5, 'next')]
        self.policy('canonical')
        clean = self.plan('current evidence')
        self.assertEqual(clean.reason, 'continuation_policy_changed')
        self.assertNotIn('old evidence', str(clean.messages))
        self.send(clean)
        self.policy('legacy')
        self.source['rows'] += [row(6, 'another answer', True), row(7, 'last')]
        rollback = self.plan('just now')
        self.assertEqual(rollback.reason, 'continuation_policy_changed')
        self.assertNotIn('current evidence', str(rollback.messages))
        self.send(rollback)
        self.send(first)  # an old wake is still behind the latest source
        self.assertEqual(fc._load(first.path)['messages'], rollback.messages)

    def test_marked_groups_never_reuse_earlier_boundaries_even_without_policy(self):
        self.source['exact_dialogue'] = True
        first = self.plan('proposal A', authored_group=True, mark='MARK A ')
        self.assertEqual(first.schema, fc.CANONICAL_SCHEMA)
        self.assertEqual(first.messages[0]['content'], 'MARK A   earlier  ')
        self.assertEqual(first.messages[1]['content'], '  accepted  ')
        first.messages += [dict(role='user', content='late FIFO')]
        self.send(first)
        checkpoint = fc._load(first.path)
        self.assertNotIn('messages', checkpoint)
        self.assertEqual(checkpoint['prefix_hashes'], [fc._sha(m) for m in first.messages[:2]])
        self.source['rows'].append(row(4, 'late FIFO'))
        second = self.plan('proposal B', authored_group=True, mark='MARK B ')
        self.assertEqual(second.reused, 0)
        self.assertIn('MARK B', str(second.messages))
        self.assertNotIn('MARK A', str(second.messages))
        self.assertNotIn('proposal A', str(second.messages))
        self.assertEqual(str(second.messages).count('late FIFO'), 1)
        self.assertEqual(second.messages[-1]['content'], 'proposal B\nfirst\nlate FIFO')

    def test_owner_dm_retains_first_and_admission_survives_switch_to_group(self):
        self.policy('canonical')
        group = self.ctx
        self.ctx = agent.replace(group, is_dm=True, owner=True)
        first = self.plan('owner-only')
        self.assertEqual(first.schema, fc.SCHEMA)
        self.send(first)
        self.source['rows'] += [row(4, 'private reply', True), row(5, 'private input')]
        again = self.plan('new private packet')
        self.assertEqual(again.messages[:len(first.messages)], first.messages)
        self.send(again)
        self.ctx = group
        self.source['exact_dialogue'] = True
        self.source['rows'].append(row(6, 'public input'))
        public = self.plan('public packet')
        self.assertEqual(public.schema, fc.CANONICAL_SCHEMA)
        self.assertEqual(public.messages, [dict(role='user', content='public packet\npublic input')])

    def test_reopen_and_revoke_dossier_with_real_bounds_shape(self):
        self.source['generation']['bounds'] = (250, 400, 500, 0)
        path = Path(self.source['source']) / 'person.md'
        path.write_text('version', encoding='utf-8')
        with fc.bind_source(self.source, lambda: copy.deepcopy(self.source)):
            frame_dossiers.collect('person.md', 'remembered version')
            args = dict(ctx=self.ctx, messages=[dict(role='user', content='now')], private_in_rooms=False)
            first = frame_dossiers.project(**args, additions=frame_layout.snapshot()['dossier_additions'])
            self.assertIn('remembered version', str(first))
            self.assertEqual(first, frame_dossiers.project(**args, additions=[]))
            path.unlink()
            self.assertEqual(frame_dossiers.project(**args, additions=[]), args['messages'])
            self.assertIn('person.md', frame_layout.snapshot()['dossier_revocations'])

    def test_desk_group_voice_with_owner_only_keat_and_bound_tape(self):
        # Same selector as Desk boot.keat_knobs; no real capture ledger or account.
        self.enterContext(patch.dict(os.environ, PRAXIS_KEAT='serve', PRAXIS_KEAT_CAPTURE='on',
                                     PRAXIS_KEAT_PAIRS='[["owner","42"]]'))
        self.ctx = agent.replace(self.ctx, origin_message_id=3, telegram_group_source='botapi:77')
        with fc.bind_source(dict(self.source, chat='42'), lambda: None):
            self.assertFalse(fc.source_bound())
        self.source.update(desk_group=True, exact_dialogue=True)
        with fc.bind_source(self.source, lambda: None):
            self.assertTrue(fc.source_bound())
            for pairs in ('invalid', '[["group","-100811"],["owner","42"]]'):
                with patch.dict(os.environ, PRAXIS_KEAT_PAIRS=pairs):
                    self.assertFalse(fc.source_bound())
        observed = []

        def loop(**kw):
            observed.append((copy.deepcopy(kw['messages']), fc.receipt()))
            return agent._model_call(kw['system'], kw['messages'], kw['tools']).text

        response = types.SimpleNamespace(stop_reason='end_turn', text='draft', blocks=[],
                                         framework=agent.llm._config()['roles']['voice']['framework'],
                                         model='synthetic')
        with patch.object(agent.llm, 'chat', return_value=response), \
                patch.object(agent.llm, '_resolve_model', return_value='synthetic'), \
                patch.object(agent, '_current_run_kind', return_value='chat_turn'), \
                patch.object(agent, '_terminal_tool_loop', side_effect=loop), \
                patch.object(agent, 'offered_tools_for', return_value=[]), \
                patch.object(agent, '_build_prompt_parts') as builder:
            for turn in range(2):
                builder.return_value = ('persona', '', f'PACKET/{turn}')
                rows = self.source['rows']
                tape = dict(desk=True, chat=self.ctx.chat_id, botapi_account='77',
                            rows=[dict(self=r['direction']=='out', line=r['line'], role_line=r['line'],
                                       source={'id': r['id']}) for r in rows],
                            compact_ids={r['source_id']: r['id'] for r in rows})
                history, current = fc.dialogue(rows, exact=True)
                with frame_epoch.bind(self.ctx.chat_id, None, tape=tape), \
                        fc.bind_source(self.source, lambda: copy.deepcopy(self.source)):
                    agent._voice_impl(current, history, 'speaker', ctx=self.ctx)
                rows.extend([row(4, 'received', True), row(5, 'again')])
                self.ctx = agent.replace(self.ctx, origin_message_id=5)
        for messages, receipt in observed:
            self.assertEqual(receipt['schema'], fc.CANONICAL_SCHEMA)
            self.assertIn('#1   earlier', str(messages))
            self.assertEqual(str(messages).count('PACKET/'), 1)
        self.assertIn('#5 again', str(observed[1][0]))
        self.assertNotIn('PACKET/0', str(observed[1][0]))

    def test_eight_voice_turns_with_changing_evidence(self):
        # Pick the same private installation, source IDs, model and data for both runs.
        initial = copy.deepcopy(self.source['rows'])
        observations = {}
        for mode in ('legacy', 'canonical'):
            self.source['rows'] = copy.deepcopy(initial)
            self.policy(mode)
            calls = []

            def chat(*args, **kw):
                calls.append((copy.deepcopy(kw['messages']), fc.receipt()))
                return types.SimpleNamespace(stop_reason='end_turn', text='unaccepted draft', blocks=[],
                                             framework=agent.llm._config()['roles']['voice']['framework'],
                                             model='synthetic')

            with patch.object(agent.llm, 'chat', side_effect=chat), \
                    patch.object(agent.llm, '_resolve_model', return_value='synthetic'), \
                    patch.object(agent, '_work_loop_continue', return_value=False), \
                    patch.object(agent, '_system', return_value='fixed system'), \
                    patch.object(agent, '_build_prompt_parts') as builder:
                for turn in range(8):
                    builder.return_value = ('persona', '', f'STATE/{turn}\n' + 'x' * 4096)
                    history, current = fc.dialogue(self.source['rows'])
                    with fc.bind_source(self.source, lambda: copy.deepcopy(self.source)):
                        agent._voice_impl(current, history, 'speaker', ctx=self.ctx, tools_override=[], max_iters=1)
                    messages, receipt = calls[-1]
                    self.assertIn(f'STATE/{turn}', messages[-1]['content'])
                    self.assertEqual(str(messages).count('STATE/'), 1 if mode == 'canonical' else turn + 1)
                    self.assertNotIn('unaccepted draft', str(messages))
                    self.assertEqual(str(messages).count('first'), 1)
                    for i in range(turn):
                        self.assertEqual(str(messages).count(f'delivered/{i}'), 1)
                    if turn:
                        self.assertGreater(receipt['reused_messages'], 0)
                    if mode == 'canonical':
                        self.assertEqual(receipt['reuse_basis'], 'exact_common_canonical_prefix')
                        self.assertEqual(messages[:-1], frame_layout.tape(history, hands=False))
                    self.source['rows'] += [row(4 + 2*turn, f'delivered/{turn}', True),
                                            row(5 + 2*turn, f'pending/{turn}')]
            self.assertEqual(len(calls), 8)
            observations[mode] = [receipt['input_utf8_bytes'] for _, receipt in calls]
        self.assertEqual(observations['canonical'][0], observations['legacy'][0])
        self.assertLess(observations['canonical'][-1], observations['legacy'][-1] - 7*4096)


if __name__ == '__main__':
    unittest.main()
