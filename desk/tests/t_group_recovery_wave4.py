"""Equivalent group handoffs on the shipped runner, not the server's epoch worker."""
import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from desk.tests import t_channel_turns_2612 as channels
from desk.tests.t_continuity_core import agent
import botapi
import mtproto
import runner
import telegram_inputs as inputs
import turn_pulse
from telegram_receipts import PartialDelivery, UnknownDelivery


class GroupRecovery(unittest.TestCase):
    setUp = channels.ChannelTurns.setUp
    configure = channels.ChannelTurns.configure
    archive = channels.ChannelTurns.archive
    ingest = channels.ChannelTurns.ingest
    room = channels.ChannelTurns.room

    def rearm(self):
        # Reload the queue. Two outer scheduler ticks, no duplicate wake.
        self.bot.inputs = inputs.PendingInputs(self.base)
        for _ in range(2):
            self.bot.inputs.last_tick = 0
            inputs.tick(runner)
        self.assertEqual(self.bot.pop_pending(), self.room)
        self.assertIsNone(self.bot.pop_pending())

    def test_unavailable_tape_does_not_admit_model_or_ack_original(self):
        self.ingest()
        key = self.room + ':82'
        original = self.bot.inputs.get(key)
        # A refused complete tape is a read failure on this path, not a
        # licence to call an auxiliary model or consume a stale epoch wake.
        life = Mock(botapi_archive_guard=Mock())
        with (patch.multiple(runner, _life=life, _set_busy=Mock(), _room_title=Mock(return_value='Topic')),
              patch.object(turn_pulse, 'TurnPulse'),
              patch.object(runner, '_group_source', side_effect=agent.frame_epoch.EpochUnavailable(
                  'too large', selection={})) as source,
              patch.object(agent, 'voice_turn_envelope') as voice,
              patch.object(agent.llm, 'chat') as model,
              patch.object(self.manager, 'create') as persist):
            runner.handle_bot(self.room)
            source.assert_called_once_with(self.room, True)
            persist.assert_not_called()
            voice.assert_not_called()
            model.assert_not_called()
        self.rearm()
        self.assertEqual(self.bot.inputs.get(key), original)
        self.assertEqual(original['input_text'], 'Original message')
        self.assertEqual(original['run_id'], '')

    def test_failed_run_creation_rearms_without_stealing_earlier_media(self):
        media = b'first document'
        self.bot.client.download_media.side_effect = lambda _, path: path.write_bytes(media)
        self.bot._ingest({'message': {'message_id': 81, 'caption': 'Which document?',
            'document': {'file_name': 'draft.txt', 'file_id': 'test-file', 'mime_type': 'text/plain'},
            'from': {'id': 18, 'first_name': 'Sender'}, 'date': 1699999999,
            'reply_to_message': {'from': {'id': 99}}, 'chat': {'id': -100300, 'type': 'supergroup'},
            'message_thread_id': 19, 'is_topic_message': True}})
        self.assertEqual(self.bot.pop_pending(), self.room)
        key = self.room + ':81'
        original = self.bot.inputs.get(key)
        batch = inputs.select(runner, self.room)
        ctx = agent.ChannelContext(chat_id=self.room, is_dm=False, principal_id='18',
            known=True, owner=False, addressed=True, **inputs.origin_fields(batch[0]))
        # Failure AFTER the queue wrote the intended run id, BEFORE a run exists.
        with (inputs.activation(runner, batch),
              patch.object(agent.run_manager, '_make_run_dir', side_effect=OSError('disk offline')) as create,
              patch.object(agent.llm, 'configured', return_value=True),
              patch.object(agent, '_voice') as voice):
            with self.assertRaises(agent.DurableExecutionError):
                agent.voice_turn_envelope(self.room, 'Which document?', ctx=ctx)
            create.assert_called_once()
            voice.assert_not_called()
        self.assertTrue(self.bot.inputs.get(key)['run_id'])
        self.rearm()
        self.assertEqual(self.bot.inputs.get(key)['run_id'], '')
        self.ingest()
        batch = inputs.select(runner, self.room)
        self.assertEqual([item['record']['message_id'] for item in batch], ['81', '82'])
        self.assertEqual(batch[0]['record']['nonce'], original['nonce'])
        self.assertEqual((self.base / batch[0]['record']['row']['media_path']).read_bytes(), media)
        with inputs.activation(runner, batch):
            run = agent._create_durable_run(ctx=ctx, kind='chat_turn', goal='Topic', conversation='Both')
        _, snapshot = agent._load_exact_run_channel(self.manager, run)
        self.assertEqual([s['message'] for s in snapshot['authority']['helene_telegram_inputs']], ['81', '82'])
        self.assertEqual({item['run_id'] for item in self.bot.inputs.items.values()}, {run.run_id})
        # Run creation alone cannot retire a captured input. Use the actual
        # checkpoint hook, then prove that the same queue stays empty on disk.
        with (agent.run_context.bind_run(run),
              patch.object(agent, 'OWNER_INPUT_DRAIN', runner._drain_owner_inputs, create=True)):
            self.assertTrue(agent._drain_owner_input('system', [], [], 1, None))
        self.assertEqual(inputs.PendingInputs(self.base).items, {})
        saved = inputs._checkpoint(agent, self.manager, run)
        for item in batch:
            self.assertTrue(inputs.included(item['record'], saved))

    def test_paragraph_before_full_code_span_is_not_a_blank_part(self):
        code = '`' + 'b' * 4094 + '`'
        text = 'a' * 4096 + '\n\n' + code
        parts = botapi._chunks(text, 4096)
        self.assertEqual(''.join(parts), text)
        self.assertEqual(parts[-1], code)
        self.assertTrue(all(p.strip() and len(p.encode('utf-16-le')) <= 8192 for p in parts))

    def test_long_direct_reply_and_uncertain_second_part_keep_the_exact_prefix(self):
        self.ingest()
        body = '🙂' * 1600 + '\n\n' + 'q' * 1900
        for failed in (False, True):
            sent = []
            first = 101 if failed else 91
            def send(method, **params):
                self.assertEqual(method, 'sendMessage')
                sent.append(params)
                if failed and len(sent) == 2:
                    raise TimeoutError('unknown second part')
                return {'message_id': first + len(sent) - 1, 'date': 1700000001}
            self.bot.client.call.side_effect = send
            def deliver(key):
                return self.bot.deliver_text(self.room, body, '82', run_id='test-' + str(first),
                                             delivery_key=key, authorize=lambda: None)
            if failed:
                for key in ('uncertain', 'another-key'):
                    with self.assertRaises(PartialDelivery) as lost:
                        deliver(key)
                    self.assertEqual(lost.exception.confirmed_prefix, ('101', 1, 2))
            else:
                deliver('full')
                deliver('full')  # recover the exact part receipts; no more effects
            self.assertEqual(len(sent), 2)
            self.assertEqual(''.join(p['text'] for p in sent), body)
            self.assertTrue(all(len(p['text'].encode('utf-16-le')) <= 8192 for p in sent))
            self.assertEqual(sent[0]['reply_parameters'], {'message_id': 82, 'allow_sending_without_reply': False})
            self.assertNotIn('reply_parameters', sent[1])
            self.assertEqual([p['message_thread_id'] for p in sent], [19, 19])
            rows = [r for r in self.archive(self.room) if r['outgoing'] and int(r['source_message_id']) >= first]
            self.assertEqual([r['text'] for r in rows], [p['text'] for p in sent[:1 if failed else 2]])

    def test_mtproto_preserves_paragraph_and_switches_from_quote_to_topic(self):
        self.ingest()
        target = SimpleNamespace(id=82, chat_id=-100300,
                                 reply_to=SimpleNamespace(forum_topic=True, reply_to_top_id=19))
        sender = AsyncMock(side_effect=[SimpleNamespace(id=91), SimpleNamespace(id=92)])
        client = self.bot.client = object.__new__(mtproto.MtprotoClient)
        client._run = lambda task, timeout: asyncio.run(task)
        client.client = SimpleNamespace(get_messages=AsyncMock(return_value=target), send_message=sender)
        body = 'a' * 3000 + '\n\n' + 'b' * 2000
        self.bot.deliver_text(self.room, body, '82', run_id='mt', delivery_key='mt', authorize=lambda: None)
        self.assertEqual([call.kwargs['reply_to'] for call in sender.await_args_list], [82, 19])
        self.assertEqual(''.join(call.args[1] for call in sender.await_args_list), body)
        self.assertEqual(''.join(r['text'] for r in self.archive(self.room) if r['outgoing']), body)

    def test_different_old_part_receipt_holds_instead_of_sending_again(self):
        self.ingest()
        body = 'x' * 3000 + '\n\n' + 'y' * 2000
        self.bot.client.call.side_effect = [{'message_id': 91}, {'message_id': 92}]
        def send():
            self.bot.deliver_text(self.room, body, run_id='old', delivery_key='old', authorize=lambda: None)
        with patch.object(botapi, '_chunks', return_value=body.split('\n\n')):
            send()
        with self.assertRaises(UnknownDelivery):
            send()
        self.assertEqual(self.bot.client.call.call_count, 2)

    def test_previous_core_without_splitter_keeps_utf16_and_separators(self):
        body = 'a' * 4095 + '🙂\n\nsecond'
        with patch.dict(sys.modules, telegram_text=None):
            self.assertEqual(botapi._chunks(body), ['a' * 4095, '🙂\n\nsecond'])
