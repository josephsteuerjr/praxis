"""Isolated ordinary decisions, independently of clocks, model and transport."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from run_context import RunContext
import work_cases as cases
import work_store as store


class WorkCases(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for p in (patch.object(store, 'BASE', Path(temp.name)),
                  patch.dict('os.environ', PRAXIS_CONTINUITY='1')):
            p.start()
            self.addCleanup(p.stop)
        self.chat = RunContext.create(kind='chat_turn', goal='Two requests', scope='owner',
                                      principal_id='42', origin_chat_id='42',
                                      delivery_chat_id='42', origin_message_ids=[7])
        self.mine = RunContext.create(kind='task_window', scope='owner',
                                      principal_id='praxis:self', goal='One hour')
        self.args = dict(report_required=False, goal='Сверить\u2028смету', next_move='Прочитать лист 2')

    def accept(self, **args):
        return cases.execute(self.chat, 'accept', **(self.args | args))

    def test_explicit_decision_and_distinct_slots_not_chat_run_ownership(self):
        with patch.dict('os.environ', PRAXIS_CONTINUITY='0'):
            with self.assertRaises(ValueError):
                self.accept()
            self.assertEqual(store.task_ids(), [])
        first = self.accept(_call_id='one')
        second = self.accept(_call_id='two', slot='evening', wait_for='time',
                             when='2030-01-01T03:00:00+03:00')
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(second['continuity']['when'], 1893456000)
        self.assertEqual(first['continuity']['source']['call_id'], 'one')
        self.assertEqual(first['run_ids'], [])
        self.assertIsNone(store.for_run(self.chat.run_id))
        self.assertEqual(self.accept(_call_id='retry'), first)
        self.assertEqual(cases.execute(replace(self.chat, run_id='redelivery'), 'accept', **self.args), first)
        with self.assertRaises(ValueError):
            self.accept(goal='different')
        store.attach_run(first['id'], 'return')
        self.assertEqual(store.card(first['id'])['goal'], self.args['goal'])
        self.assertEqual({r['id'] for r in cases.rows()}, {first['id'], second['id']})

    def test_bad_input_never_arms_a_card(self):
        for args in ({'goal': ' '}, {'report_required': 1}, {'personal': True, 'report_required': True},
                     {'source': {}}, {'when': '2026-12-24T00:00Z'}, {'wait_for': 'time'},
                     {'wait_for': 'time', 'when': '2026-12-24T00:00'},
                     {'wait_for': 'message', 'reply_to': True}, {'wait_for': 'missing'}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.accept(**args)
        for ctx in (self.mine, replace(self.chat, principal_id='43'),
                    replace(self.chat, origin_message_ids=()), replace(self.chat, delivery_chat_id='99')):
            with self.assertRaises(ValueError):
                cases.execute(ctx, 'accept', **(self.args | dict(report_required=True)))
        self.assertEqual(cases.rows(), [])
        self.assertEqual(store.task_ids(), [])

    def test_personal_case_and_older_ordinary_work_stay_separate(self):
        legacy = store.open_card(goal='Legacy')
        own = cases.execute(self.mine, 'accept', personal=True, **self.args)
        self.assertEqual(own['continuity']['source']['chat_id'], '')
        self.assertEqual(cases.rows(), [own])
        for wid in (own['id'], legacy['id']):
            with self.assertRaises(ValueError):
                cases.execute(self.chat, 'show', work_id=wid)
        with self.assertRaises(ValueError):
            cases.update(legacy['id'], lambda row: row.clear())
        done = cases.execute(self.mine, 'finish', work_id=own['id'], revision=1, evidence='Sheet 2')
        self.assertEqual(done['status'], 'done')
        self.assertEqual(done['continuity']['report'], {})
        self.assertEqual(cases.rows(), [])

    def test_claim_supersession_cursor_and_exact_replay(self):
        wid = self.accept(wait_for='document', reply_to=7)['id']
        owner = replace(self.mine, work_id=wid)

        def claim(row):
            row.update(status='running')
            row['continuity'].update(claim={'run_id': owner.run_id}, event={'message_id': 9})

        cases.update(wid, claim)
        for rev in (1, True):
            with self.assertRaises(ValueError):
                cases.execute(owner, 'cancel', work_id=wid, revision=rev)
        correction = replace(self.chat, run_id='again', origin_message_ids=(11,))
        args = dict(work_id=wid, revision=2, wait_for='message', reason='changed', _call_id='new')
        result = cases.execute(correction, 'defer', **args)
        c = result['continuity']
        self.assertEqual((c['cursor'], c['event'], c['claim'], c['reply_to']), (11, {}, {}, 0))
        self.assertEqual(c['source']['message_ids'], [7])
        with self.assertRaises(ValueError):
            cases.boundary(owner, ('send_message', {'text':'old decision'}, 'old'))
        self.assertEqual(cases.execute(correction, 'defer', **args), result)
        with self.assertRaises(ValueError):
            cases.execute(correction, 'defer', **dict(args, revision=3, reason='reused call'))
        with self.assertRaises(ValueError):
            cases.execute(owner, 'finish', work_id=wid, revision=3, evidence='stale worker')
        cancel = cases.execute(correction, 'cancel', work_id=wid, revision=3)
        self.assertEqual(cancel['status'], 'cancelled')
        self.assertEqual(self.accept(wait_for='document', reply_to=7), cancel)
        self.assertEqual(cases.rows(), [])

    def test_delivery_is_not_completion_even_on_lost_commit_ack(self):
        row = self.accept(report_required=True)
        args = dict(work_id=row['id'], revision=1, evidence='Document observed')
        for extra in ({}, {'report_text': '🐍' * 1901}, {'evidence': '', 'report_text': 'yes'}):
            with self.assertRaises(ValueError):
                cases.execute(self.chat, 'finish', **(args | extra))
        append = store._append

        def lose_ack(wid, kind, **fields):
            if kind == 'committed':
                raise OSError('process died after TASK.md replacement')
            return append(wid, kind, **fields)

        with patch.object(store, '_append', lose_ack), self.assertRaises(OSError):
            cases.execute(self.chat, 'finish', report_text='yes', **args)
        self.assertEqual(store.recover()[0]['outcome'], 'committed_after_restart')
        retry = cases.execute(self.chat, 'finish', report_text='yes', **args)
        self.assertEqual((retry['status'], retry['revision']), ('verifying', 2))
        self.assertEqual(retry['continuity']['report'], {'state': 'ready', 'text': 'yes'})
        self.assertEqual(len(retry['evidence']), 1)
        with self.assertRaises(ValueError):
            cases.execute(self.chat, 'revise', work_id=row['id'], revision=2, next_move='erase draft')

    def test_forge_source_binding_is_temporary_and_result_cannot_rearm(self):
        pair = dict(wait_for='forge', forge_task='code-00001111', forge_agent='agent-abcdef01')
        with patch('forge.observe_focus_child', return_value={}) as observe, patch('forge.get', return_value={}):
            row = self.accept(**pair)
            self.assertEqual(observe.call_args.args[0]['run_ids'], [self.chat.run_id])
            self.assertEqual(row['run_ids'], [])
            cases.update(row['id'], lambda r: r['continuity'].update(event={'result_sha256': 'x'}))
            with self.assertRaises(ValueError):
                cases.execute(self.chat, 'defer', work_id=row['id'], revision=2, **pair)
            result = cases.execute(self.chat, 'revise', work_id=row['id'], revision=2,
                                   goal='New goal', wait_for='manual')
            self.assertEqual(result['continuity']['forge_task'], '')
            with self.assertRaises(ValueError):
                cases.execute(self.chat, 'defer', work_id=row['id'], revision=3, **pair)
