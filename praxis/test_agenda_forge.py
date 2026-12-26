"""Offline Forge and signed linked cards; no live poll, bootstrap or delivery."""
import json
import unittest
from unittest.mock import patch

import agenda_forge
import test_work_overview_1612 as sample
from test_work_overview_1612 import NOW, ROOT, REVIEWER, STAND, SECRET
from test_work_receipts_1612 import save, change
import work_barrier
import work_lifecycle as life
import work_overview as ov
import work_receipts
import work_reporting


def origin(call, tool='coding_session'):
    return dict(tool=tool, run_id='fixture', call_id=call, call_key=life.digest(['fixture', call]))


class ForgeInventory(unittest.TestCase):
    def setUp(self):
        self.h = sample.Overview()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.base = self.h.base
        self.root = self.h.memory / ov.FORGE / ROOT
        self.enterContext(patch.dict('os.environ', PRAXIS_LINKED_WORK='pilot-v2'))

    def read(self, **kw):
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.h.memory.rglob('*') if p.is_file()}
        before = snapshot()
        self.fs = ov._Files(self.base, **kw)
        with patch.object(life, 'materialize', side_effect=AssertionError), \
             patch.object(work_receipts, 'recover', side_effect=AssertionError), \
             patch.object(work_receipts, 'review_status', side_effect=AssertionError):
            items = agenda_forge.collect(self.fs, NOW)
        self.assertEqual(before, snapshot())
        text = json.dumps(items, ensure_ascii=False, allow_nan=False)
        for fragment in ('Личное', 'ignore other', 'fixture', '/stand', '/offline', 'report_text'):
            self.assertNotIn(fragment, text)
        return {i['id']: i for i in items}

    def linked(self, report=False):
        source = origin('open')
        context = dict(forge_task_id=ROOT, run_id='fixture', scope='owner', origin_chat_id='42',
                       delivery_chat_id='42', origin_message_ids=[7])
        task = dict(id=ROOT, status='active', goal=SECRET, success_criteria=[SECRET],
                    root='/offline', run_context=context)
        address = dict(scope='owner', chat='42', delivery_chat='42', messages=[7])
        proof = dict(schema=life.SCHEMA, origin=source, address=address, bounds=SECRET,
                     durable_source=True, goal=SECRET, criteria=[SECRET], next_move=SECRET)
        if report:
            proof['promise'] = dict(required=True, address=address, created_run='fixture',
                                    created_call='open', source_revision=1)
        life.stamp(task, proof)
        save(self.root / 'task.json', task)
        return life.materialize(self.base, ROOT)

    def test_old_lost_urgent_and_corrupt_are_not_completed(self):
        self.h.task(status='lost', created='2020-01-02T00:00:00Z', priority='urgent')
        self.h.task('hcode-aaaa1111', status='done')
        self.h.task('wcode-aaaa1111', status='done', finish_unknowns=[SECRET])
        self.h.task(STAND, status=[SECRET])
        items = self.read()
        self.assertEqual({ROOT, STAND, 'wcode-aaaa1111'}, set(items))
        self.assertEqual('lost', items[ROOT]['state'])
        self.assertTrue(items[ROOT]['at'].startswith('2020-'))
        self.assertEqual({'reconciliation'}, {i['group'] for i in items.values()})
        self.assertIn('forge.identity', self.fs.problems)

    def test_verified_family_no_vote_or_inferred_closure(self):
        self.h.review()
        change(self.root / 'task.json', status='done')
        items = self.read()
        self.assertEqual([ROOT], list(items))
        self.assertEqual('reconciliation', items[ROOT]['group'])
        self.assertEqual([REVIEWER, STAND], items[ROOT]['linked'])
        steps = items[ROOT]['executions']
        self.assertIn((STAND, 'verify', 'verify-01010101'), [(e['task'], e['kind'], e['id']) for e in steps])
        self.assertNotIn('verdict', steps[0])
        self.h.review(digest='b')
        items = self.read()
        self.assertEqual({ROOT, REVIEWER}, set(items))
        self.assertTrue(all(i['group'] == 'reconciliation' for i in items.values()))
        self.assertNotIn(REVIEWER, items[ROOT]['linked'])

    def test_control_and_bad_worker_identity(self):
        self.h.task()
        self.h.unit(agent_id='agent-ffffffff')
        self.assertEqual('reconciliation', self.read()[ROOT]['group'])
        save(self.root / 'control.json', {'action': 'pause', 'reason': SECRET})
        held = self.read()[ROOT]
        self.assertEqual(('stop', 'pause', True), (held['group'], held['state'], held['reconciliation_required']))

    def test_corrupt_missing_and_changed_start_never_materialize(self):
        self.linked()
        path = self.h.memory / 'work/linked' / ROOT / 'TASK.md'
        self.assertEqual('continue', self.read()[ROOT]['group'])
        change(self.root / 'task.json', goal='changed')
        self.assertTrue(self.read()[ROOT]['work']['invalid'])
        path.write_text('broken', encoding='utf-8')
        self.assertEqual('reconciliation', self.read()[ROOT]['group'])
        path.unlink()
        self.assertEqual('reconciliation', self.read()[ROOT]['group'])
        self.assertFalse(path.exists())

    def test_partial_barrier_does_not_make_a_decision_due(self):
        row = self.linked()
        actor = origin('join', 'remind_self')
        targets = []
        for uid in ('agent-00000001', 'agent-00000002'):
            path = self.root / 'agents' / uid
            save(path / 'request.json', dict(id=uid, task_id=ROOT, role='worker', root='/offline',
                                            status='running', created=NOW.isoformat()))
            fact = work_receipts.lookup(self.base, ROOT, uid)
            targets.append(fact['target'])
            row['waits'][fact['target']] = fact
        targets.sort()
        bid = work_barrier._identity(ROOT, targets, actor)
        row['return_barrier'] = dict(schema=work_barrier.SCHEMA, id=bid, root=ROOT, kind='all',
            targets=targets, goal=SECRET, created_revision=2, ready_revision=None,
            created_run=actor['run_id'], created_call=actor['call_id'])
        for fact in row['waits'].values():
            fact.update(barrier_id=bid, wait_goal=SECRET)
        life.register(self.base, row, actor, action='wait_all', barrier_id=bid, targets=targets,
                      wait_goal=SECRET, state='pending', received=[], missing=targets,
                      route='forge_event', timer_created=False)
        for index, uid in enumerate(('agent-00000001', 'agent-00000002'), 1):
            path = self.root / 'agents' / uid
            sha = save(path / 'result.json', dict(status='done', finished=NOW.isoformat(),
                       role='worker', result=SECRET, generation='a'*32))
            assignment = work_receipts.lookup(self.base, ROOT, uid)['revision']
            save(path / 'checkpoint.json', dict(task_id=ROOT, unit_id=uid, next_boundary='settled',
                 request_sha256=assignment, result_sha256=sha, generation='a'*32))
            life.observe(self.base, work_receipts.recover(self.base, ROOT, uid))
            item = self.read()[ROOT]
            b = item['work']['return_barrier']
            self.assertEqual((index, 2), (b['received'], b['targets']))
            self.assertEqual('waiting' if index == 1 else 'decision', item['group'])
            self.assertEqual(None if index == 1 else 4, b['ready_revision'])

    def test_reporting_survives_terminal_marker_unknown_never_implies_send(self):
        row = self.linked(report=True)
        actor = origin('drop')
        row['author_phase'] = 'dropped'
        row['report'].update(decision_revision=2, decision_call_key=actor['call_key'])
        work_reporting.draft(row, SECRET)
        life.register(self.base, row, actor, action='drop', report_required=True,
                      evidence_scope='authored decision only')
        change(self.root / 'task.json', status='abandoned')
        self.assertEqual('decision', self.read()[ROOT]['group'])
        row['report']['delivery'].update(state='unknown', run_id='fixture', call_id='send')
        life._save(self.base, row, 'report', report_state='unknown')
        item = self.read()[ROOT]
        self.assertEqual(('reconciliation', 'unknown', 2),
                         (item['group'], item['work']['report'], item['work']['decision']))

    def test_plan_and_deferred_results_are_distinct_from_no_workers(self):
        self.h.task(status='lost')
        self.h.unit()
        save(self.root / 'swarm.json', dict(version=2, nodes=[
            dict(id='first', status='awaiting_acceptance', brief=SECRET),
            dict(id='next', status='pending', deps=['first'])]))
        fs = ov._Files(self.base)
        item, = agenda_forge.collect(fs, NOW, selected=set())
        self.assertIsNone(item['units'])
        self.assertTrue(item['units_deferred'])
        self.assertEqual(item['swarm']['waiting_for_inputs'], 1)
        self.assertNotIn(SECRET, str(item))
        detail, = agenda_forge.collect(fs, NOW, selected=set(), detail='forge:'+ROOT)
        self.assertTrue(detail['units'])
        self.assertNotIn('units_deferred', detail)

    def test_nested_walk_obeys_shared_budget(self):
        self.h.task()
        self.h.unit()
        self.assertEqual('reconciliation', self.read(entry_budget=1)[ROOT]['group'])
        self.assertIn('agents.overflow', self.fs.problems)
