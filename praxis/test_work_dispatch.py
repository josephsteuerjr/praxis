"""Continuity admission and recovery on real, reopened card and run stores."""
import asyncio
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import run_context
import run_manager
import work_cases
import work_dispatch as dispatch
import work_store


class Dispatch(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        for p in (patch.object(work_store, 'BASE', self.base), patch.dict('os.environ', PRAXIS_CONTINUITY='1')):
            p.start()
            self.addCleanup(p.stop)
        self.manager = run_manager.RunManager(self.base)
        self.source = run_context.RunContext.create(kind='chat_turn', goal='Two requests', scope='owner',
                                                    principal_id='42', origin_chat_id='42', origin_message_ids=[7])
        self.manager.create(self.source, 'trigger')
        self.manager.transition(self.source.run_id, 'running')
        self.manager.transition(self.source.run_id, 'done')
        self.calls = []
        self.status = 'done'
        self.runner = SimpleNamespace(_SHUTDOWN=asyncio.Event(), _task_window=self.window,
                                      agent=SimpleNamespace(_runs=lambda: self.manager,
                                                            llm=SimpleNamespace(configured=lambda: True)))

    def accept(self, **args):
        return work_cases.execute(self.source, 'accept', goal='Estimate', next_move='Check price', **args)['id']

    def tick(self):
        self.manager = run_manager.RunManager(self.base)
        asyncio.run(dispatch.tick(self.runner))

    async def window(self, goal, *, on_open, on_run, keep_transport, work_id, assigned_run_id):
        self.assertTrue(keep_transport)
        if not await on_open():
            return False
        ctx = run_context.RunContext.create(kind='task_window', goal=goal, principal_id='praxis:self',
                                            scope='owner', work_id=work_id, run_id=assigned_run_id)
        self.manager.create(ctx, 'private')
        self.manager.transition(ctx.run_id, 'running')
        row = work_store.attach_run(work_id, ctx.run_id)
        on_run(ctx.run_id)
        self.calls.append((ctx.run_id, dispatch.render(row)))
        if getattr(self, 'uncertain', False):
            self.manager.append_event(ctx.run_id, 'tool_uncertain_error', call_id='external')
        self.manager.transition(ctx.run_id, self.status)
        return True

    def test_exact_signal_and_cursor_survive_rearm(self):
        wid = self.accept(wait_for='message', reply_to=7)
        for chat, sender, mid, reply in [('41', 42, 8, 7), ('42', 41, 8, 7), ('42', 42, 7, 7), ('42', 42, 8, 6)]:
            dispatch.observe(chat, mid, sender_id=sender, reply_to=reply)
        self.tick()
        self.assertEqual(self.calls, [])
        dispatch.observe(42, 8, sender_id=42, reply_to=7, text='First')
        dispatch.observe(42, 8, sender_id=42, reply_to=7, text='Duplicate')
        row = work_store.card(wid)
        self.assertEqual(row['revision'], 2)
        self.assertEqual(row['continuity']['event']['text'], 'First')
        work_cases.execute(self.source, 'defer', work_id=wid, revision=2, wait_for='message')
        dispatch.observe(42, 8, sender_id=42, reply_to=7)
        self.tick()
        self.assertEqual(self.calls, [])
        dispatch.observe(42, 9, sender_id=42, text='Second')
        self.tick()
        self.tick()
        self.assertEqual(len(self.calls), 1)
        self.assertIn('Second', self.calls[0][1])
        self.assertEqual(work_store.card(wid)['status'], 'blocked')  # no decision

    def test_same_size_document_replaced_before_claim(self):
        wid = self.accept(wait_for='document')
        rel = 'workspace/inbox/private/price.txt'
        path = self.base / rel
        path.parent.mkdir(parents=True)
        path.write_bytes(b'42')
        doc = dict(path=rel, size=2, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        dispatch.observe(42, 8, sender_id=42, document=doc)
        path.write_bytes(b'41')
        with patch('workshop.BASE', self.base):
            self.tick()
        self.assertEqual(self.calls, [])
        self.assertEqual(work_store.card(wid)['status'], 'blocked')

    def test_prior_run_and_correction_before_open(self):
        wid = self.accept()
        prior = run_context.RunContext.create(kind='task_window', goal='prior', scope='owner',
                                              principal_id='praxis:self', work_id=wid)
        self.manager.create(prior, 'prior')
        self.manager.transition(prior.run_id, 'running')
        work_store.attach_run(wid, prior.run_id)
        self.tick()
        self.assertFalse(self.calls)
        self.manager.transition(prior.run_id, 'done')

        async def change(goal, **kw):
            work_cases.execute(self.source, 'revise', work_id=wid, revision=2, next_move='New price')
            with self.assertRaises(ValueError):
                await kw['on_open']()

        self.runner._task_window = change
        self.tick()
        self.runner._task_window = self.window
        self.tick()
        self.assertEqual(len(self.calls), 1)
        self.assertIn('New price', self.calls[0][1])
        self.assertNotIn('Check price', self.calls[0][1])

    def test_uncreated_reservation_and_partial_directory(self):
        wid = self.accept()
        rid = run_context.new_run_id()
        def reserve(row):
            row['continuity']['claim'] = dict(run_id=rid, revision=2)
            row['status'] = 'running'
        work_cases.update(wid, reserve)
        path = self.manager.root / '2026-01' / rid
        path.mkdir(parents=True)
        self.tick()
        self.assertFalse(self.calls)
        self.assertEqual(work_store.card(wid)['continuity']['claim']['run_id'], rid)
        path.rmdir()  # only proven absence allows a fresh reservation
        self.tick()
        self.tick()
        self.assertEqual(len(self.calls), 1)

    def test_pause_keeps_exact_owner_then_cancel_never_redials(self):
        wid = self.accept()
        self.status = 'paused'
        self.tick()
        self.tick()
        rid = self.calls[0][0]
        self.assertEqual(work_store.card(wid)['continuity']['claim']['run_id'], rid)
        self.manager.transition(rid, 'cancelled')
        self.tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(work_store.card(wid)['status'], 'blocked')

    def test_single_orientation_after_clean_failure(self):
        wid = self.accept()
        self.status = 'failed'
        self.tick()
        self.tick()
        self.tick()
        self.assertEqual(len(self.calls), 2)
        self.assertIn(self.calls[0][0], self.calls[1][1])
        self.assertIn('failed', self.calls[1][1])
        self.assertEqual(work_store.card(wid)['status'], 'blocked')

    def test_failed_after_uncertain_effect_is_not_replayed(self):
        wid = self.accept()
        self.uncertain = True
        self.status = 'failed'
        self.tick()
        self.tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(work_store.card(wid)['status'], 'blocked')

    def test_selected_worker_of_source_run_has_one_private_return(self):
        import forge
        tid, aid = 'code-a1234567', 'agent-12345678'
        acks = []
        self.runner._ack_focused_forge = acks.append
        with patch.object(forge, 'TASKS_DIR', self.base / 'forge'):
            unit = forge._unit_dir(tid, 'agents', aid)
            unit.mkdir(parents=True)
            forge._atomic_json(forge._task_dir(tid) / 'task.json', dict(id=tid, run_context=dict(
                scope='owner', run_id=self.source.run_id, forge_task_id=tid)))
            forge._atomic_json(unit / 'request.json', dict(id=aid))
            wid = self.accept(wait_for='forge', forge_task=tid, forge_agent=aid)
            self.assertEqual(dispatch.forge_pairs(), {(tid, aid)})
            self.tick()
            self.assertFalse(self.calls)
            forge._atomic_json(unit / 'result.json', dict(status='done', summary='not a decision'))
            self.tick()
            self.tick()
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(acks, [{'after_forge': [tid, aid]}])
            self.assertIn(hashlib.sha256((unit / 'result.json').read_bytes()).hexdigest(), self.calls[0][1])
            self.assertEqual(work_store.card(wid)['run_ids'], [self.calls[0][0]])

    def test_switches_and_competing_tick_during_reservation(self):
        self.accept()
        pause = self.base / 'memory/.control/autonomy-paused.json'
        pause.parent.mkdir(exist_ok=True)
        pause.write_text('{}')
        self.tick()
        self.assertFalse(self.calls)
        pause.unlink()

        async def compete(goal, **kw):
            self.assertTrue(await kw['on_open']())
            self.runner._task_window = self.window
            await dispatch.tick(self.runner)
            self.assertFalse(self.calls)
            return False

        self.runner._task_window = compete
        self.tick()
        self.tick()
        self.assertEqual(len(self.calls), 1)

    def interrupted(self, stage):
        wid = self.accept()
        rid = run_context.new_run_id()
        def reserve(row):
            row['continuity']['claim'] = dict(run_id=rid, revision=2)
            row['status'] = 'running'
        work_cases.update(wid, reserve)
        ctx = run_context.RunContext.create(kind='task_window', goal='return', scope='owner',
                                            principal_id='praxis:self', work_id=wid, run_id=rid)
        self.manager.create(ctx, 'pre-model')
        if stage != 'pending':
            self.manager.transition(rid, 'running')
            if stage == 'attached':
                work_store.attach_run(wid, rid)
            self.manager.recover(run_ids=[rid])
        self.tick()
        self.assertEqual(self.manager.manifest(rid)['status'], 'failed')
        self.assertEqual(len(self.calls), 1)
        self.assertIn(rid, self.calls[0][1])

    def test_interrupted_create(self):
        self.interrupted('pending')

    def test_interrupted_before_attach(self):
        self.interrupted('running')

    def test_interrupted_before_checkpoint(self):
        self.interrupted('attached')
