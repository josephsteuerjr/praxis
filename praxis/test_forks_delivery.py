"""A model output is evidence, not authority to start a stale Telegram send."""
import copy
import os
import sys
import unittest
from dataclasses import replace
from unittest.mock import patch

import forks_freshness
import run_manager
import run_resume
import test_forks_fifo as fifo
from test_forks_frame import agent, ROOM, OLD, NEW


@unittest.skipUnless(sys.platform == 'linux', 'POSIX Store lease')
class Delivery(unittest.TestCase):
    def setUp(self):
        self.live = fifo.ActiveRefresh()
        self.addCleanup(self.live.doCleanups)
        self.live.setUp()
        self.manager = self.live.manager
        self.flow = self.live.flow
        self.path = self.live.case.path
        self.requests = []
        self.enterContext(patch.dict(os.environ, PRAXIS_CHAT_REPLY_HAND='off'))
        self.enterContext(patch.object(agent.llm, 'chat', self.provider))

    def provider(self, role, **kw):
        self.requests.append(copy.deepcopy(kw))
        self.rid = agent.run_context.current_run().run_id
        return agent.llm.LLMResponse(text='fresh' if len(self.requests) > 1 else 'old draft')

    def draft(self):
        turn = self.live.turn()
        self.assertFalse(turn.failed or turn.deferred)
        self.assertEqual(turn.run_id, self.rid)
        self.assertEqual(turn.text, 'old draft')
        self.assertFalse(self.starts())
        return turn

    def starts(self):
        return [r for r in self.manager.iter_events(self.rid, strict=True)
                if r['kind'] == 'tool_started' and r['tool'] == 'telegram.deliver']

    def start(self, text, **kwargs):
        return agent.run_delivery_started(self.rid, chat_id=ROOM, text_chars=len(text),
                                          media_count=0, **kwargs)

    def recover(self):
        self.manager.recover(run_ids=[self.rid])
        plan = run_resume.plan_resume(self.manager, self.rid)
        self.assertEqual(plan.kind, 'authored_output', plan.reason)
        return agent.resume_durable_run(self.rid)

    def test_inflight_edit_reselects_before_guard(self):
        def edit(role, **kw):
            response = self.provider(role, **kw)
            if len(self.requests) == 1:
                self.flow._edit(3, NEW)
            return response

        with patch.object(agent.llm, 'chat', edit):
            turn = self.live.turn()
        self.assertEqual(turn.text, 'fresh')
        first, second = map(str, self.requests)
        self.assertIn(OLD, first)
        self.assertIn(NEW, second)
        self.assertNotIn(OLD, second)
        self.assertNotIn('old draft', second)
        self.assertEqual(self.requests[0]['tools'], self.requests[1]['tools'])
        self.assertTrue(self.start(turn.text))
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(agent._outbound_guard_input(self.rid, draft=turn.text)['draft'], 'fresh')

    def test_late_edit_after_live_envelope_blocks_first_intent(self):
        turn = self.draft()
        self.flow._edit(3, NEW)
        with self.assertRaisesRegex(agent.DurableExecutionError, 'frame retired'):
            self.start(turn.text)
        self.assertFalse(self.starts())
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'blocked')
        self.assertEqual(len(self.requests), 1)

    def test_competing_identical_start_gains_transport_ownership_during_proof_read(self):
        turn = self.draft()
        read = run_resume.read_full_json_result
        winner = []

        def competing(*args, **kw):
            saved = read(*args, **kw)
            with patch.object(run_resume, 'read_full_json_result', read):
                winner.append(self.start(turn.text))
            self.flow._edit(3, NEW)
            return saved

        with patch.object(run_resume, 'read_full_json_result', competing):
            intent = self.start(turn.text)
        self.assertEqual(winner, [intent])
        self.assertEqual(self.starts(), winner)
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'running')

    def test_saved_guard_is_not_delivery_authority_on_resume(self):
        self.draft()
        self.path.write_bytes(b'ChangedAfterGuard')
        report = self.recover()
        self.assertEqual(report['status'], 'failed', report)
        self.assertFalse(self.starts())
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'blocked')
        self.assertEqual(agent.resume_durable_run(self.rid)['plan_kind'], 'blocked')
        self.assertEqual(len(self.requests), 1)

    def test_unavailable_profile_holds_until_exact_original_returns(self):
        self.draft()
        original = self.path.read_bytes()
        self.path.write_bytes(b'\xff')
        self.assertEqual(self.recover()['status'], 'failed')
        self.assertFalse(self.starts())
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'paused')
        self.path.write_bytes(original)
        report = agent.resume_durable_run(self.rid)
        self.assertEqual(report['status'], 'completed', report)
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(len(self.requests), 1)

    def test_existing_transport_intent_is_not_reauthorized_or_rewritten(self):
        turn = self.draft()
        self.flow._msg(9, 'later arrival')
        self.assertEqual(self.recover()['status'], 'completed')
        intent, = self.starts()
        self.flow._edit(3, NEW)
        self.path.write_bytes(b'\xff')
        with patch.object(forks_freshness, 'stale', side_effect=AssertionError('re-authorized')):
            self.assertEqual(agent.run_delivery_started(self.rid, **intent['args']), intent)
            with self.assertRaises(run_manager.RunConflict):
                self.start('different')
            self.manager.recover(run_ids=[self.rid])
            self.assertEqual(agent.resume_durable_run(self.rid)['plan_kind'], 'transport_owned')
        self.assertEqual(self.starts(), [intent])
        self.assertEqual(intent['args']['text_plan']['chunks'][0]['text'], turn.text)
        self.assertEqual(len(self.requests), 1)

    def test_refused_silence_and_cancel_never_count_as_decisions(self):
        self.draft()
        model_input = next(row for row in self.manager.iter_events(self.rid) if row['kind'] == 'model_input')
        saved = run_resume.read_full_json_result(self.manager, self.rid, model_input['result'])
        runtime = agent._AgentResumeRuntime.__new__(agent._AgentResumeRuntime)
        runtime.manager, runtime.plan = self.manager, self.manager.context(self.rid)
        self.flow._edit(3, NEW)
        with forks_freshness.bind(agent.ChannelContext(chat_id=ROOM, is_dm=False), saved=saved):
            forks_freshness.refuse_pending(self.manager, self.rid, 'a', 'stay_silent', {})
            self.assertEqual(runtime._silence_from_wal(), {})
            self.manager.start_tool(self.rid, 'b', 'stay_silent', {'reason': 'quiet'}, side_effect=False)
            self.manager.store_result(self.rid, 'ok', call_id='b', name='stay_silent')
            forks_freshness.refuse_pending(self.manager, self.rid, 'c', 'stay_silent', {'cancel': True})
            self.assertEqual(runtime._silence_from_wal()['why'], 'quiet')
            with patch.object(self.manager, 'store_result', side_effect=fifo.fresh.Crash), \
                    self.assertRaises(fifo.fresh.Crash):
                forks_freshness.refuse_pending(self.manager, self.rid, 'd', 'stay_silent', {'cancel': True})
            self.assertEqual(runtime._silence_from_wal()['why'], 'quiet')

    def test_reply_mechanics_follow_saved_hands_not_process_switch(self):
        ctx = agent.ChannelContext(chat_id=ROOM, is_dm=False, reply_targets=((3, 'Lee', ''),))
        for enabled in [True, False]:
            with patch.object(agent.work_loop, 'reply_hand_enabled', return_value=not enabled):
                prompt = agent._presence_frame(ctx, by_hand=enabled)
                self.assertEqual('`reply_to`' in prompt, enabled)
                self.assertEqual('ОТВЕТ->#<id>' in prompt, not enabled)

    def test_refused_cancel_on_crash_does_not_bypass_silence_but_new_cancel_works(self):
        def speak(role, **kw):
            response = self.provider(role, **kw)
            index = len(self.requests)
            if index == 1:
                return fifo.fresh.call('stay_silent', 'choose', reason='quiet')
            if index == 2:
                self.flow._edit(3, NEW)
                return fifo.fresh.call('stay_silent', 'retired', cancel=True)
            if index == 3:
                self.assertEqual(agent._TURN_SILENCE.get()['why'], 'quiet')
                self.assertIn('stay_silent(cancel=True)', agent.tool_reply('not authorized'))
                return fifo.fresh.call('stay_silent', 'real-cancel', cancel=True)
            self.assertFalse(agent._TURN_SILENCE.get().get('chosen'))
            return response

        save = self.manager.store_result

        def stop(*args, **kw):
            result = save(*args, **kw)
            if kw.get('event_kind') == 'run_checkpoint' and len(self.requests) == 2:
                raise fifo.fresh.Crash
            return result

        with patch.object(agent.llm, 'chat', speak), patch.object(agent, 'tool_journal'):
            with patch.object(self.manager, 'store_result', stop), self.assertRaises(fifo.fresh.Crash):
                self.live.turn()
            self.addCleanup(agent.work_loop.release, self.rid)
            self.manager.recover(run_ids=[self.rid])
            report = agent.resume_durable_run(self.rid)
        self.assertEqual(report['plan_kind'], 'continue_checkpoint', report)
        self.assertEqual(report['status'], 'completed', report)
        self.assertEqual(len(self.requests), 4)
        self.assertNotIn(OLD, str(self.requests[2]))
        self.assertIn(NEW, str(self.requests[2]))
        receipt, = self.starts()
        self.assertEqual(receipt['args']['text_plan']['chunks'][0]['text'], 'fresh')
        self.assertIsNone(agent._TURN_SILENCE.get())

    def test_mixed_delivery_keeps_staged_file_without_authorizing_background_io(self):
        spool = agent.media.MediaSpool(fifo.ml.BASE / 'spool')
        self.enterContext(patch.object(agent, '_media_spool', return_value=spool))

        def provider(role, **kw):
            reply = self.provider(role, **kw)
            if len(self.requests) == 1:
                return fifo.fresh.call('send_file', 'stage', path='sample.txt')
            return reply

        def stage(path):
            item = spool.resolve_outbound_bytes(b'example', kind='document', filename=path,
                                                target_chat_id=ROOM, scope='group', reply_to_message_id=3)
            agent._TURN_OUTBOUND.get().append(replace(item, run_id=self.rid))
            return 'prepared'

        with patch.object(agent.llm, 'chat', provider), patch.dict(agent.TOOL_IMPL, send_file=stage):
            turn = self.live.turn()
        item, = turn.outbound
        self.assertEqual(turn.text, 'fresh')
        spool.enqueue(item)
        self.flow._edit(3, NEW)
        with self.assertRaisesRegex(agent.DurableExecutionError, 'frame retired'):
            agent.run_delivery_started(self.rid, chat_id=ROOM, text_chars=len(turn.text),
                                       media_count=1, media_queue_ids=[item.queue_id])
        self.assertFalse(self.starts())
        self.assertFalse(agent.run_telegram_delivery_may_send(
            self.rid, ROOM, queue_id=item.queue_id, scope='group'))
        self.assertEqual([i.queue_id for i in spool.pending()], [item.queue_id])
        self.assertEqual(item.path.read_bytes(), b'example')
