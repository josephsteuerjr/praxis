"""One interrupted chat, its accepted reply, and its own already-completed worker."""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pytest

import agent
import forge
import run_context
import run_manager
import run_read_recovery as recovery
import telegram_outbox
import work_lifecycle as linked
import work_receipts
import work_return
from core import events
from test_work_lifecycle_1612 import execution
from test_work_pump_1612 import ROOT, _pending, _publish, _tick, _write, pump


class _Source(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.patch = self.enterContext(pytest.MonkeyPatch.context())
        self.calls = pump.__wrapped__(self.base, self.patch)
        self.patch.setattr(work_return, '_next_scan', {})
        self.patch.setattr(work_return, '_SUPPLIED', {})
        self.patch.setenv('PRAXIS_WORK_LOOP', 'off')
        self.patch.setattr(agent.social, 'owner_id', lambda: '42')
        self.manager = agent._runs()
        self.source = self.manager.create(run_context.RunContext.create(
            kind='chat_turn', goal='Check a synthetic build', principal_id='42', scope='owner',
            origin_chat_id='42', delivery_chat_id='42', origin_message_ids=[7]), 'source context')
        self.rid = self.source.run_id
        self.manager.transition(self.rid, 'running')
        self.child = 'hand-' + hashlib.sha256(b'outer-python\x00request').hexdigest()

    def prepare_worker(self, *, awaited):
        # Already admitted on disk: a real linked start seal, tied to the durable
        # source rather than an unbound fixture that could return while it is active.
        ctx = replace(self.source, forge_task_id=ROOT)
        criteria = ['Read the worker receipt']
        choice = dict(action='accept', bounds='offline', next_move='Check the result')
        args = dict(action='start', goal=ctx.goal, success_criteria=criteria, work=choice)
        record = dict(id=ROOT, root='/offline', run_context=ctx.to_dict(), goal=ctx.goal,
                      success_criteria=criteria)
        linked.stamp(record, linked.accept(execution(ctx, 'coding_session', args, 'start'), ctx,
                                          None, goal=ctx.goal, criteria=criteria, choice=choice))
        _write(forge.TASKS_DIR / ROOT / 'task.json', record)
        self.assertTrue(linked.materialize(self.base, ROOT)['durable_source'])
        self.publication, self.fact = _publish(ROOT, 11, awaited=awaited)
        self.worker = forge.TASKS_DIR / ROOT / 'agents' / self.publication['payload']['agent_id']
        self.worker_files = self.worker_bytes()
        return args

    def record_projection(self):
        # Persist only the already-accepted transport projection and the tool's
        # outcome. The scenario begins after the wire, so there is no Telegram client.
        self.manager.store_result(
            self.rid, json.dumps(dict(schema='praxis.direct-outbox-projection.v1',
                                      key=f'telegram-outbox:{self.rid}:tool:reply-once',
                                      message_id=177, projection='projected:reply-once:177'), indent=2),
            call_id='reply-once', name='telegram-outbox-projection',
            media_type='application/json; charset=utf-8', event_kind='direct_outbox_projection', idempotent=True)
        self.manager.store_result(self.rid, 'Sent (message_id=177)', call_id='reply-once',
                                  name='reply', media_type='text/plain; charset=utf-8', idempotent=True)

    def worker_bytes(self):
        return {p.name: p.read_bytes() for p in self.worker.iterdir() if p.is_file()}

    @contextmanager
    def live_hand(self):
        catalog = {'coding_session': {'name': 'coding_session'}}
        channel = agent.ChannelContext(chat_id='42', owner=True, is_dm=True, principal_id='42')
        voice = agent._TURN_CHANNEL.set(channel)
        tools = agent._TOOL_CATALOG.set(catalog)
        try:
            with run_context.bind_run(self.manager.context(self.rid)):
                outer = dict(run_id=self.rid, call_id='outer-python', tool='python', args={})
                yield agent._AgentHandRuntime(outer)
        finally:
            agent._TOOL_CATALOG.reset(tools)
            agent._TURN_CHANNEL.reset(voice)

    def held_at_dispatch(self, *, effectful):
        # The old failure wrote its durable start before it could call the
        # implementation. The ambiguous control additionally reached the wire.
        self.manager.append_event(self.rid, 'hand_requested', call_id=self.child,
                                  parent_call_id='outer-python', tool='coding_session')
        args = {'action': 'finish', 'task_id': ROOT} if effectful else {'action': 'list'}
        self.manager.start_tool(self.rid, self.child, 'coding_session', args, side_effect=True)
        if effectful:
            self.manager.append_event(self.rid, 'tool_dispatch', call_id=self.child,
                                      tool='coding_session', args=args)

    def persist_end_before_terminal_transition(self):
        self.manager.store_result(self.rid, 'Python exited with failure', call_id='outer-python', name='python')
        self.complete_delivery()

    def complete_delivery(self):
        # Simulate the stop ONLY at the final reducer call. Production saves
        # the end-of-turn receipt via the normal chat delivery boundary.
        with patch.object(agent, 'run_delivery_finalize_recovered', return_value=False):
            self.assertFalse(agent.run_delivery_completed(
                self.rid, silent=True, silent_reason='turn-final text is a note; the reply hand already spoke'))
        self.recovery_cursor = len(self.manager.events(self.rid))
        self.assertEqual(agent.reply_hand_message_ids(self.rid), ['177'])

    def restart(self):
        self.manager = run_manager.RunManager(self.base)
        self.patch.setattr(agent, '_RUN_MANAGER', self.manager)
        self.patch.setattr(work_return, '_next_scan', {})
        self.patch.setattr(work_return, '_SUPPLIED', {})
        agent.recover_durable_state()

    def assert_no_replay(self):
        rows = self.manager.events(self.rid, strict=True)
        self.assertFalse([e for e in rows[self.recovery_cursor:] if e['kind'] in {
            'model_started', 'model_input', 'tool_started', 'tool_dispatch', 'direct_outbox_intent',
        }])
        self.assertEqual([e['call_id'] for e in rows if e['kind'] == 'direct_outbox_projection'], ['reply-once'])
        self.assertEqual(agent.reply_hand_message_ids(self.rid), ['177'])
        self.assertEqual(self.worker_bytes(), self.worker_files)

    def assert_returns_once(self):
        _tick()
        self.restart()
        _tick()
        _tick()
        (return_id, keys, frame), = self.calls
        self.assertNotEqual(return_id, self.rid)
        self.assertEqual(keys, (agent.forge_wake_key(self.publication),))
        self.assertIn(work_return.MARK, frame)
        self.assertIn(self.fact['key'], frame)
        self.assertEqual(set(self.manager.run_ids()), {self.rid, return_id})
        self.assertEqual(self.manager.manifest(return_id)['status'], 'done')
        row = linked.read(self.base, ROOT)
        self.assertEqual(row['source_run'], self.rid)
        self.assertEqual(row['results'][self.fact['key']]['settled'], return_id)
        self.assertEqual(len([e for e in row['history'] if e['action'] == 'reserve']), 1)
        self.assertNotIn(self.publication['dedup_key'], _pending())
        self.assertEqual(events.undelivered(), [])
        terminal, = [e for e in self.manager.events(self.rid) if e['kind'] == 'status_changed'
                     and e.get('to_status') in run_manager.TERMINAL_STATUSES]
        self.assertEqual((terminal['to_status'], terminal['details']['message_ids']), ('done', ['177']))
        self.assert_no_replay()

class InterruptedSourceReturn(_Source):
    def setUp(self):
        super().setUp()
        self.prepare_worker(awaited=True)
        self.manager.start_tool(self.rid, 'reply-once', 'reply', {'text': 'Already sent'},
                                side_effect=True, idempotency_key=f'turn-direct:{self.rid}:reply-once')
        self.record_projection()
        self.manager.start_tool(self.rid, 'outer-python', 'python', {}, side_effect=True)

    def test_new_predispatch_failure_does_not_create_outstanding_intent(self):
        with self.live_hand() as hand, patch.object(agent, '_tool_outbound_snapshot',
                                                     side_effect=OSError('local projection failed')), \
                patch.object(forge, 'list_tasks') as dispatched:
            with self.assertRaisesRegex(OSError, 'local projection failed'):
                hand.dispatch('request', 'coding_session', {'action': 'list'})
            dispatched.assert_not_called()
        rows = [e['kind'] for e in self.manager.events(self.rid) if e.get('call_id') == self.child]
        self.assertIn('hand_requested', rows)
        self.assertTrue({'tool_started', 'tool_dispatch', 'tool_result'}.isdisjoint(rows), rows)
        self.persist_end_before_terminal_transition()
        self.restart()
        self.assert_returns_once()

    def test_legacy_predispatch_failure_needs_exact_evidence_then_returns_once(self):
        self.held_at_dispatch(effectful=False)
        self.persist_end_before_terminal_transition()
        self.restart()
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'in_doubt')
        _tick()
        self.assertEqual(self.calls, [])
        self.manager.resolve_in_doubt(
            self.rid, self.child, 'not_applied', actor='operator:fixture',
            reason='fixture reproduces the failure before the call reached the implementation',
            evidence={'observed_boundary': 'predispatch projection raised before list entered'})
        self.restart()
        self.assert_returns_once()

    def test_after_dispatch_uncertainty_stays_in_doubt_and_cannot_replay_same_hand(self):
        self.held_at_dispatch(effectful=True)
        self.persist_end_before_terminal_transition()
        self.restart()
        with self.live_hand() as hand, patch.object(forge, 'finish') as replayed:
            refusal = hand.dispatch('request', 'coding_session', {'action': 'finish', 'task_id': ROOT})
            self.assertEqual((refusal['status'], refusal['call_id']), ('in_doubt', self.child))
            replayed.assert_not_called()
        _tick()
        self.restart()
        _tick()
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'in_doubt')
        self.assertEqual(set(self.manager.outstanding_tools(self.rid)), {self.child})
        self.assertEqual(set(self.manager.run_ids()), {self.rid})
        self.assertEqual(self.calls, [])
        self.assertIsNone(linked.read(self.base, ROOT)['claim'])
        self.assert_no_replay()


@unittest.skipUnless(os.name == 'posix', 'operator control requires descriptor-confined POSIX reads')
class OperatorReadRecovery(_Source):
    def record(self, name, call, args):
        self.manager.start_tool(self.rid, call, name, args, side_effect=True)
        self.manager.append_event(self.rid, 'tool_dispatch', tool=name, call_id=call,
                                  model_request=dict(tool=name, args=args))
        self.manager.store_result(self.rid, 'Recorded', call_id=call, name=name)

    def setUp(self):
        super().setUp()
        self.manager.start_tool(self.rid, 'outer-python', 'python', {}, side_effect=True)
        args = {'action': 'list'}
        self.manager.append_event_once(self.rid, 'hand_requested', 'hand-request:' + self.child,
            call_id=self.child, parent_call_id='outer-python', tool='coding_session',
            intent_sha256=hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest())
        self.manager.start_tool(self.rid, self.child, 'coding_session', args, side_effect=True)
        self.manager.store_result(self.rid, 'InDoubt', call_id='outer-python', name='python')
        self.record('coding_session', 'start', self.prepare_worker(awaited=False))
        uid = self.fact['unit_id']
        args = dict(kind='wake', goal='Inspect', after_forge_task=ROOT, after_forge_agent=uid)
        linked.wait(self.base, work_receipts.lookup(self.base, ROOT, uid),
                    execution(self.source, 'remind_self', args, 'wait'), self.source, goal='Inspect', available=True)
        self.record('remind_self', 'wait', args)
        key = f'telegram-outbox:{self.rid}:tool:reply-once'
        self.manager.start_tool(self.rid, 'reply-once', 'reply', {'text': 'Already sent'},
                                side_effect=True, idempotency_key=key)
        box = telegram_outbox.TelegramOutbox(self.base / 'memory/.state/telegram_outbox')
        self.outbox = box._event_path(telegram_outbox._entry_id(key))
        entry = box.prepare_text(key, peer_id=42, text='Already sent', run_id=self.rid,
                                 call_id='reply-once', purpose='tool:reply')
        origin = {k: self.source.to_dict()[k] for k in ('principal_id', 'scope', 'origin_chat_id',
                                                        'origin_message_ids', 'delivery_chat_id')}
        proof = dict(schema='praxis.direct-outbox-intent.v1', origin=origin,
                     entry=agent._direct_outbox_identity(entry, verify_file=False))
        self.manager.store_result(self.rid, json.dumps(proof), call_id='reply-once', name='telegram-outbox-intent',
                                  event_kind='direct_outbox_intent')
        box.begin_attempt(key)
        box.mark_accepted(key, message_id=177)
        self.record_projection()
        self.record('end_turn', 'end', {})
        self.complete_delivery()
        self.restart()
        _tick()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'in_doubt')
        self.args = self.base, self.rid, self.child, ROOT, self.fact['key']
        self.wal = self.manager.path(self.rid) / 'events.jsonl'
        original = self.wal.read_bytes()
        self.fingerprint = recovery.recover(*self.args)['fingerprint']
        self.assertEqual(original, self.wal.read_bytes())

    def apply(self):
        return recovery.recover(*self.args, apply=self.fingerprint, actor='operator:fixture', writers_stopped=True)

    def test_operator_settles_without_claiming_an_outcome(self):
        original = self.outbox.read_bytes()
        card = linked.read(self.base, ROOT)
        with self.assertRaises(ValueError):
            self.manager.resolve_in_doubt(self.rid, self.child, 'unknown', actor='operator:fixture',
                                          reason='not sufficient', evidence={'claim': 'read'})
        with self.assertRaises(recovery.Refused):
            recovery.recover(*self.args, apply=self.fingerprint, actor='operator:fixture')
        self.assertEqual(self.apply()['read_outcome'], 'unknown')
        with self.assertRaises(recovery.Refused):
            self.apply()
        self.assertEqual(linked.read(self.base, ROOT), card)
        self.assertFalse(self.manager.outstanding_tools(self.rid))
        receipt = self.manager.events(self.rid)[-1]
        self.assertEqual((receipt['call_id'], receipt['outcome'], receipt['replay'], receipt['requested_by']),
                         (self.child, 'unknown', False, 'operator:fixture'))
        self.assertEqual(receipt['fingerprint'], self.fingerprint)
        self.restart()
        self.assert_returns_once()
        self.assertEqual(original, self.outbox.read_bytes())

    def test_crash_after_append_never_exposes_a_resumable_or_failed_source(self):
        with patch.object(run_manager, '_atomic_json', side_effect=OSError('power lost')):
            with self.assertRaises(OSError):
                self.apply()
        self.assertEqual(json.loads((self.wal.parent / 'manifest.json').read_bytes())['status'], 'in_doubt')
        self.restart()
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'done')
        self.assertFalse(self.manager.outstanding_tools(self.rid))
        self.assert_returns_once()

    def test_partial_append_stays_unknown_and_cannot_be_applied_over(self):
        # A complete line can project done; an unterminated record cannot.
        partial = self.wal.read_bytes() + b'{"kind":"status_changed","control_action":"resolve_linked_read"'
        self.wal.write_bytes(partial)
        with self.assertRaisesRegex(run_manager.RunError, 'unterminated event JSON'):
            recovery.recover(*self.args)
        with self.assertRaisesRegex(run_manager.RunError, 'unterminated event JSON'):
            self.apply()
        self.assertEqual(self.wal.read_bytes(), partial)
        self.assertEqual(json.loads((self.wal.parent / 'manifest.json').read_bytes())['status'], 'in_doubt')

    def test_idle_cursor_change_and_cancel_each_refuse(self):
        self.manager.append_event(self.rid, 'resume_attempt_idle')
        with self.assertRaisesRegex(recovery.Refused, 'stale'):
            self.apply()
        self.fingerprint = recovery.recover(*self.args)['fingerprint']
        self.manager.request_cancel(self.rid, actor='operator:test')
        with self.assertRaises(recovery.Refused):
            self.apply()
        self.assertEqual(set(self.manager.outstanding_tools(self.rid)), {self.child})

    def test_changed_evidence_refuses_even_a_new_preview(self):
        rows = self.manager.events(self.rid, strict=True)
        projection = next(e for e in rows if e['kind'] == 'direct_outbox_projection')
        for path in (self.outbox, self.wal.parent / projection['result']['path'], self.worker / 'result.json'):
            original = path.read_bytes()
            path.write_bytes(original + b' ')
            with self.assertRaises(recovery.Refused):
                recovery.recover(*self.args)
            path.write_bytes(original)
        original = self.wal.read_bytes()
        for args in ({'action': 'finish'}, {'action': 'list', 'work': {}}, {'action': 'LIST'}):
            start = next(e for e in rows if e['kind'] == 'tool_started' and e['call_id'] == self.child)
            request = next(e for e in rows if e['kind'] == 'hand_requested')
            start['args'] = args
            request['intent_sha256'] = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
            self.wal.write_bytes(b''.join(json.dumps(e).encode() + b'\n' for e in rows))
            with self.assertRaisesRegex(recovery.Refused, 'exact list'):
                recovery.recover(*self.args)
        self.wal.write_bytes(original)
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'in_doubt')
        self.assert_no_replay()
