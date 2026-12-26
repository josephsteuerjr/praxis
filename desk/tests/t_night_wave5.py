"""Hélène night cycle and real ingress queues. Synthetic profile, no live provider."""
import contextvars
import json
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

from desk.tests import t_queue_wave4 as queues
from localharness import night_choice
import agent
import llm
import night_memory
import runner
import service_turns
import sleep
import telegram_inputs as incoming


class Night(unittest.TestCase):
    keep = queues.QueueProgress.keep
    make_bot = queues.QueueProgress.make_bot
    feed = queues.QueueProgress.feed
    transcribe = queues.QueueProgress.transcribe
    persist = queues.QueueProgress.persist
    bound = queues.QueueProgress.bound
    drain = queues.QueueProgress.drain
    store = queues.QueueProgress.store

    def setUp(self):
        queues.QueueProgress.setUp(self)
        config = self.root / 'helene.json'
        config.write_text(json.dumps({'agent': {'frame_language': 'fr'}, 'language': 'en'}), encoding='utf8')
        self.keep(patch.dict(os.environ, PRAXIS_SLEEP_CYCLE='on', PRAXIS_NIGHT_HANDOVER='ask',
                             HELENE_CONFIG=str(config)))
        self.choices = night_choice.Choices()
        self.vote = self.keep(patch.object(llm, 'chat', return_value=llm.LLMResponse(text='TAKE')))
        self.window = self.keep(patch.object(runner, '_handle_note'))
        self.telegram = self.keep(patch.object(runner, 'handle_bot'))

    def step(self):
        return runner._night_handover('identity', choices=self.choices)

    def note(self, key='a', message='never in vote'):
        path = self.inbox / (key+'.md')
        path.write_text(message, encoding='utf8')
        return path

    def test_no_candidate_no_cost_and_default_stays_off(self):
        self.assertFalse(self.step())
        self.bot._enqueue('11')  # no durable record
        self.assertFalse(self.step())
        path = self.note()
        with patch.object(runner, '_seal_claim', return_value=(None, 'pending')):
            self.assertFalse(self.step())
        del os.environ['PRAXIS_NIGHT_HANDOVER']
        self.assertFalse(self.step())
        self.vote.assert_not_called()
        self.assertTrue(path.exists())

    def test_stay_then_exact_telegram_vote_in_frame_language_without_queue_contents(self):
        path = self.note()
        self.feed(1, 'never in vote', room=11)
        observed = []
        def vote(*args, **kwargs):
            observed.append((args, kwargs, llm._SINGLE_PROVIDER_ATTEMPT.get()))
            return llm.LLMResponse(text='STAY' if len(observed)==1 else 'TAKE')
        self.vote.side_effect = vote
        batch = []
        self.telegram.side_effect = lambda room: batch.extend(incoming.select(runner, room))
        self.assertFalse(self.step())
        self.assertTrue(self.step())
        self.assertFalse(self.step())
        self.assertEqual(len(observed), 2)
        self.assertTrue(path.exists())
        self.window.assert_not_called()
        self.assertEqual([incoming.identity(b['record']) for b in batch], ['11:1'])
        self.assertEqual(set(self.bot.inputs.items), {'11:1'})  # selection isn't an ACK
        self.assertIsNone(incoming.NIGHT_NOMINEE.get())
        for args, call, single in observed:
            self.assertEqual(args, ('voice',))
            self.assertTrue(single)
            self.assertFalse(call['allow_fallback'])
            self.assertFalse(call.get('tools'))
            self.assertEqual(call['max_tokens'], 128)
            self.assertEqual(call['system'], agent.frame_language.catalog('fr')['sleep.handover.choice'])
            self.assertNotIn('never in vote', str(call))
        self.assertIn('Source : owner_dm', observed[1][1]['messages'][0]['content'])

    def test_incomplete_votes_never_admit_and_are_not_repeated(self):
        for i, reply in enumerate([llm.LLMResponse(text='TAKE', final_seen=False),
                  llm.LLMResponse(text='TAKE', stop_reason='max_tokens'),
                  llm.LLMResponse(text='TAKE', blocks=[{'type':'tool_use_fragment'}]),
                  llm.LLMResponse(text='TAKE please')]):
            self.vote.return_value = reply
            path = self.note(f'{i}__to__window-{i:08x}')
            for _ in range(2):
                self.assertFalse(self.step())
            self.assertTrue(path.exists())
            self.assertEqual(self.vote.call_count, i+1)
        self.window.assert_not_called()

    def test_queue_replacement_during_choice_is_not_permission_for_a_new_input(self):
        self.feed(1, 'first', room=11)
        def replace(*args, **kwargs):
            self.bot.inputs.discard_unbound()
            self.feed(2, 'second', room=11)
            return llm.LLMResponse(text='TAKE')
        self.vote.side_effect = replace
        self.assertFalse(self.step())
        self.telegram.assert_not_called()
        self.assertEqual(self.bot.pop_pending(), '11')
        self.assertEqual(set(self.bot.inputs.items), {'11:2'})

    def test_deferred_window_head_holds_same_room_not_other_conversations(self):
        head = self.note('a')
        correction = self.note('b')
        other = self.note('c__to__window-12345678')
        self.vote.side_effect = [llm.LLMResponse(text='STAY'),llm.LLMResponse(text='TAKE')]
        self.assertFalse(self.step())
        self.assertTrue(self.step())
        self.assertFalse(self.step())
        self.assertEqual(self.vote.call_count, 2)
        self.assertEqual(self.window.call_args.args[0].name, other.name)
        self.assertTrue(head.exists() and correction.exists())

    def test_pending_seal_does_not_let_a_correction_overtake_stay(self):
        head = self.note('a')
        correction = self.note('b')
        other = self.note('c__to__window-12345678')
        self.vote.side_effect = [llm.LLMResponse(text='STAY'), llm.LLMResponse(text='TAKE')]
        self.assertFalse(self.step())
        with patch.object(runner, '_seal_claim', side_effect=lambda path, **kw:
                          (None, 'pending') if path == head else (True, 'ok')):
            self.assertTrue(self.step())
        self.assertEqual(self.window.call_args.args[0].name, other.name)
        self.assertTrue(head.exists() and correction.exists())

    def test_window_change_while_voting_holds_both_versions(self):
        path = self.note()
        def replace(*args, **kwargs):
            path.write_text('changed', encoding='utf8')
            return llm.LLMResponse(text='TAKE')
        self.vote.side_effect = replace
        self.assertFalse(self.step())
        self.assertFalse(self.step())
        self.vote.assert_called_once()
        self.window.assert_not_called()
        self.assertEqual(path.read_text(encoding='utf8'), 'changed')

    def test_admission_revoked_before_voice_and_vote_does_not_repeat(self):
        self.feed(1, room=22, sender=22, voice=True)
        def revoke(*args, **kwargs):
            self.bot.refresh_admission({'allow_from':'owner', 'owner_id':'11'})
            return llm.LLMResponse(text='TAKE')
        self.vote.side_effect = revoke
        self.assertFalse(self.step())
        self.assertFalse(self.step())
        self.vote.assert_called_once()
        self.assertEqual(self.calls, [])
        self.telegram.assert_not_called()
        self.assertEqual(self.bot.pop_pending(), '22')

    def test_cap_counts_only_nominations_not_idle_stages(self):
        with patch.object(night_choice, 'MAX_CHOICES', 2):
            self.assertFalse(self.step())
            self.assertFalse(self.step())
            for key in ['a','b','c']:
                self.note(key)
            self.assertTrue(self.step())
            self.assertTrue(self.step())
            self.assertFalse(self.step())
        self.assertEqual(self.vote.call_count, 2)
        self.assertTrue((self.inbox/'c.md').exists())

    def test_stay_leaves_voice_and_telegram_rank_intact(self):
        self.feed(1, room=11, voice=True)
        self.feed(2, 'second', sender=22, room=22)
        self.vote.return_value = llm.LLMResponse(text='STAY')
        for _ in range(4):
            self.assertFalse(self.step())
        self.assertEqual(self.vote.call_count, 2)
        self.assertEqual(self.calls, [])
        self.assertEqual([self.bot.pop_pending(),self.bot.pop_pending()], ['11','22'])

    def test_pause_while_choosing_retains_input(self):
        path = self.note()
        def pause(*args, **kwargs):
            runner._restart_wanted[0] = True
            return llm.LLMResponse(text='TAKE')
        self.vote.side_effect = pause
        with self.assertRaises(sleep.NightInterrupted):
            self.step()
        self.window.assert_not_called()
        self.assertTrue(path.exists())

    def test_vote_timeout_ignores_late_take_and_stops_further_charges(self):
        release, settled = threading.Event(), threading.Event()
        started = threading.Event()
        def delayed(*args, **kwargs):
            started.set()
            release.wait(5)
            return llm.LLMResponse(text='TAKE')
        self.vote.side_effect = delayed
        self.note()
        settle = llm.settle_call
        def finished(ident):
            settle(ident)
            settled.set()
        try:
            clock = Mock(time=time.time, monotonic=lambda: 60.0 if started.is_set() else 0.0)
            with patch.object(night_choice, 'time', clock), patch.object(llm, 'settle_call', finished):
                self.assertFalse(self.step())
        finally:
            release.set()
        self.assertTrue(settled.wait(3))
        self.note('b')
        self.assertFalse(self.step())
        self.vote.assert_called_once()
        self.window.assert_not_called()

    def test_mid_audit_arrival_runs_before_next_model_and_resumes_same_stack(self):
        # Real scheduled cycle, real audit loop/receipts and filesystem queue.
        # Inject a waiting note in the FIRST model operation, not between stages.
        audit = []
        private = contextvars.ContextVar('private', default='chat')
        token = private.set('night')
        self.addCleanup(private.reset, token)
        def question(*args, **kwargs):
            audit.append('model')
            if len(audit) == 1:
                self.note()
                self.entered = time.monotonic()
            else:
                runner._restart_wanted[0] = True
            return {'verdict':'ok'}
        def reply(*args):
            self.wait_ms = (time.monotonic()-self.entered)*1000
            audit.append((private.get(), service_turns.checkpoint('night', 'not_a_real_stage')))
        self.window.side_effect = reply
        self.keep(patch.multiple(sleep, STATE_PATH=self.root/'night.json', due=Mock(return_value=True),
                                 _journal=Mock()))
        self.keep(patch.multiple(sleep.appetite, background_hold=Mock(return_value=None),
                                 usage_delta=Mock(return_value={}), sleep_depth=Mock(return_value='light')))
        self.keep(patch.multiple(night_memory, RECEIPTS_PATH=self.root/'night-receipts',
                  GNOME_VERDICTS_PATH=self.root/'verdicts', resolve_fold_offers=Mock(return_value={}),
                  recent_compacts=Mock(return_value=[{'id':'one'}, {'id':'two'}, {'id':'three'}]),
                  _memory_life=Mock(return_value=Mock(iter_events=Mock(return_value=[]),
                                                     compact_text=Mock(return_value='summary'))),
                  _gnome_ask=question))
        with (patch.multiple(runner,_LAST_ACTIVITY=[0],_brain_ready=Mock(return_value=True)),
              self.assertLogs(sleep.log,level='INFO') as logs):
            runner._sleep_due()
        self.assertEqual(audit, ['model',('chat',False),'model'])
        self.vote.assert_called_once()
        self.assertEqual(private.get(), 'night')
        self.assertFalse(service_turns.checkpoint('night','outside'))
        self.assertEqual(sleep._state_load()['last_error'], 'interrupted: compact_audit')
        self.assertEqual([r['status'] for r in night_memory.receipts()], ['ok','cancelled'])
        self.assertEqual(len(night_memory._read_jsonl(night_memory.GNOME_VERDICTS_PATH)), 2)
        self.assertTrue(any('stage=compact_audit work_ms=' in row and 'offer_ms=' in row
                            and 'reserved=True' in row for row in logs.output))
        print(f'night audit: intake_ms={self.wait_ms:.2f} model_operations_before_intake=1')
