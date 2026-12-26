"""One source conversation, not the private Forge inventory or a new executor."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import agenda_forge
from run_context import RunContext, bind_run
from run_manager import RunManager
from test_work_receipts_1612 import ROOT, save, change
import work_agenda
import work_cases
import work_lifecycle as life
import work_overview as ov
import work_store


def turn(chat='42', scope='owner', mid=7):
    return RunContext.create(kind='chat_turn', scope=scope, principal_id=chat,
                             origin_chat_id=chat, delivery_chat_id=chat,
                             origin_message_ids=[mid], goal='source text not for display')


class ForgeDM(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict('os.environ', PRAXIS_CONTINUITY='1', PRAXIS_LINKED_WORK='pilot-v2'))
        self.enterContext(patch.object(work_store, 'BASE', self.base))
        self.manager = RunManager(self.base)
        self.path = self.base / 'memory' / ov.FORGE / ROOT / 'task.json'
        self.card = self.base / 'memory/work/linked' / ROOT / 'TASK.md'
        self.later = turn(mid=9)

    def start(self, ctx=None, *, reporting=False, done=True):
        ctx = self.manager.create(ctx or turn(), 'private snapshot')
        self.manager.transition(ctx.run_id, 'running')
        self.origin = ctx = ctx.with_status('running')
        channel = SimpleNamespace(scope=ctx.scope, chat_id=ctx.origin_chat_id,
                                  origin_message_id=7, unattended_mail=False)
        choice = dict(action='accept', bounds='private bounds', next_move='read baseline',
                      report_required=bool(reporting))
        args = dict(action='start', goal='test the change', success_criteria=['private check'], work=choice)
        model = dict(tool='coding_session', args=args)
        execution = dict(model, run_id=ctx.run_id, call_id='open', model_request=model)
        proof = life.accept(execution, ctx, channel, goal=args['goal'], criteria=args['success_criteria'], choice=choice)
        if reporting is None:
            proof.pop('reporting_choice', None)  # pre-marker root with no recorded promise
        else:
            proof.update(reporting_choice=reporting)
        self.task = dict(id=ROOT, goal=args['goal'], status='active', origin_chat=ctx.origin_chat_id,
                         run_context=replace(ctx, forge_task_id=ROOT).to_dict(),
                         success_criteria=args['success_criteria'], root='/private/source')
        life.stamp(self.task, proof)
        save(self.path, self.task)
        self.row = life.materialize(self.base, ROOT)
        if done:
            self.manager.transition(ctx.run_id, 'done')

    def read(self, ctx=None, root=ROOT, **kw):
        return json.loads(work_agenda.read(self.base, ctx or self.later, view='work', root=root, **kw))

    def block(self):
        origin = dict(tool='coding_session', run_id='run-private', call_id='pause',
                      call_key=life.digest(['run-private', 'pause']))
        self.row['author_phase'] = 'blocked'
        life.register(self.base, self.row, origin, action='block', reason='needs another input',
                      next_move='check the reply', evidence_scope='authored decision only')

    def test_tool_detail_after_original_turn_no_writes_no_census(self):
        import agent
        self.start(done=False)
        self.assertEqual(self.read()['root']['group'], 'waiting')
        self.manager.transition(self.origin.run_id, 'done')
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.base.rglob('*') if p.is_file()}
        before = snapshot()
        with patch.object(agent, 'BASE', self.base), bind_run(self.later), \
             patch.object(ov._Files, 'ids', side_effect=AssertionError('unexpected scan')), \
             patch.object(life, 'materialize', side_effect=AssertionError('unexpected repair')):
            out = json.loads(agent.TOOL_IMPL['my_agenda'](view='work', root='forge:' + ROOT))
            self.assertEqual(out['root'], self.read()['root'])
            self.assertEqual(out['root']['source_state'], 'done')
            self.assertEqual(out['root']['state'], 'active')
            self.assertEqual(out['root']['work']['revision'], 1)
            self.assertIs(out['root']['work']['reporting_choice'], False)
            self.assertEqual(out['root']['reply_to'], 7)
            self.assertTrue(out['read_only'])
            self.assertIsNone(out['root']['units'])
            self.assertEqual(out['executions'], [])
            self.assertNotIn('private', str(out))
            self.assertNotIn(self.origin.run_id, str(out))
            self.assertFalse(life.admit(self.row, self.later))
        self.assertEqual(before, snapshot())

    def test_current_block_is_not_an_active_return_or_implicit_refusal(self):
        self.start(reporting=None)
        self.block()
        out = self.read()['root']
        self.assertEqual((out['state'], out['work']['revision']), ('blocked', 2))
        self.assertFalse(out['work']['automatic_return'])
        self.assertIsNone(out['work']['reporting_choice'])
        self.assertEqual(out['next_move'], 'check the reply')
        self.assertEqual(out['author_reason'], 'needs another input')
        save(self.path.parent / 'control.json', dict(action='stop', reason='secret control'))
        stopped = self.read()['root']
        self.assertEqual((stopped['group'], stopped['work']['author_phase']), ('stop', 'blocked'))
        self.assertNotIn('secret control', str(stopped))
        self.row['author_phase'] = 'active'
        life._save(self.base, self.row, 'event')  # no resume authorizing this stale projection
        self.assertFalse(self.read()['ok'])

    def test_contact_metadata_only_and_no_new_ordinary_or_inventory_visibility(self):
        self.start(turn('81', 'known'))
        self.block()
        other = turn('81', 'known', 100)
        out = self.read(other)
        self.assertEqual(out['root']['state'], 'blocked')
        for hidden in ('private', 'test the change', 'check the reply', 'needs another input', 'read baseline'):
            self.assertNotIn(hidden, str(out))
        own = work_cases.execute(other, 'accept', goal='ordinary', next_move='check', wait_for='manual', report_required=False)
        self.assertEqual(self.read(other, 'case:' + own['id'])['root']['goal'], 'ordinary')
        self.assertFalse(self.read(root=own['id'])['ok'])
        for mode in ('unified', 'reconciliation'):
            page = json.loads(work_agenda.read(self.base, other, view=mode))
            self.assertTrue(page['ok'])
            self.assertNotIn(ROOT, str(page))

    def test_owed_report_is_neither_delivery_nor_return(self):
        self.start(turn('81', 'family'), reporting=True)
        child = self.read(turn('81', 'family', 10))['root']['work']
        self.assertEqual(child['report'], 'owed')
        self.assertIs(child['reporting_choice'], True)
        self.assertEqual(child['waiting_count'], 0)
        self.assertFalse(child['reserved'])

    def test_ordinary_interim_notice_still_owes_the_final_answer(self):
        card = work_cases.execute(self.later, 'accept', goal='ordinary', next_move='check',
                                  wait_for='manual', report_required=True)
        def interim(row):
            row.update(status='verifying')
            row['continuity']['report'] = dict(state='queued', notice_revision=2, text='private draft')
        work_cases.update(card['id'], interim)
        item = self.read(root=card['id'])['root']
        self.assertEqual((item['report_state'], item['report_kind']), ('queued', 'blocker'))
        self.assertTrue(item['final_report_due'])
        self.assertNotIn('private draft', str(item))

    def test_matching_unknown_dm_is_not_a_trusted_source(self):
        self.start(turn(scope='unknown'))
        self.assertFalse(self.read(turn(scope='unknown', mid=100))['ok'])

    def test_cross_origin_and_malformed_selectors_indistinguishable_from_missing(self):
        self.start()
        missing = self.read(root='code-aabbccdd')
        self.assertFalse(missing['ok'])
        for ctx in (turn('43'), turn(scope='known'), turn(scope='unknown'), turn('42__topic__2'),
                    turn('-1001__topic__2', 'group'), replace(self.later, principal_id='43'),
                    replace(self.later, kind='wake'), replace(self.later, delivery_chat_id='43'),
                    replace(self.later, delivery_chat_id=None)):
            self.assertEqual(self.read(ctx), missing)
        for root in ('case:' + ROOT, 'forge:../' + ROOT, ROOT + '/..', 'linked-' + ROOT, ['forge:' + ROOT]):
            self.assertEqual(self.read(root=root), missing)
        self.assertEqual(self.read(cursor='bad'), missing)
        with patch.dict('os.environ', PRAXIS_CONTINUITY='0'):
            self.assertEqual(self.read(), missing)

    def test_no_fallback_on_stale_or_spoofed_provenance(self):
        self.start()
        self.assertTrue(self.read()['ok'])
        missing = self.read(root='code-aaaaaaaa')
        for fields in (dict(goal='stale'), dict(origin_chat='43'), dict(linked_work=None),
                       dict(run_context=dict(self.task['run_context'], principal_id='43'))):
            save(self.path, dict(self.task, **fields))
            self.assertEqual(self.read(), missing)
        save(self.path, self.task)
        manifest = self.manager.path(self.origin.run_id) / 'manifest.json'
        saved = json.loads(manifest.read_bytes())
        change(manifest, context=dict(saved['context'], principal_id='43'))
        self.assertEqual(self.read(), missing)
        save(manifest, saved)
        self.row['address']['topic'] = 12
        life._save(self.base, self.row, 'damaged')  # valid card hash, wrong address
        self.assertEqual(self.read(), missing)
        self.card.unlink()
        self.assertEqual(self.read(), missing)
        self.assertFalse(self.card.exists())

    def test_consistent_topic_spoof_in_proof_and_card_still_not_a_dm(self):
        self.start()
        proof = self.task.pop('linked_work')
        proof.pop('seal')
        proof['address']['topic'] = 12
        life.stamp(self.task, proof)
        save(self.path, self.task)
        self.card.unlink()
        life.materialize(self.base, ROOT)
        self.assertIsNone(agenda_forge.linked_summary(ov._Files(self.base), ROOT, dm=self.later))
        self.assertFalse(self.read()['ok'])
