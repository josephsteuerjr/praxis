"""Real run snapshots, checkpoints and transport hooks. Synthetic peers only."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from desk.tests import t_channel_turns_2612 as turns
from desk.tests.t_continuity_core import agent
import botapi
import mtproto
import runner
import telegram_inputs as inputs
import telegram_media
from telegram_retry import DeliveryCancelled
from deskd import telegram_revisions


class ChannelEdits(unittest.TestCase):
    setUp = turns.ChannelTurns.setUp
    configure = turns.ChannelTurns.configure
    room = turns.ChannelTurns.room

    def feed(self, mid, text='current', *, edit=False, room=None):
        room = room or self.room
        msg = {'message_id':mid, 'text':text, 'date':1700000000,
               'from':{'id':18 if room == self.room else int(room), 'first_name':'Guest'},
               'chat':{'id':-100300, 'type':'supergroup'} if room == self.room
                      else {'id':int(room), 'type':'private'}}
        if room == self.room:
            msg.update(reply_to_message={'from':{'id':99}}, message_thread_id=19, is_topic_message=True)
        self.bot._ingest({'edited_message' if edit else 'message':msg})

    def start(self, room=None):
        room = room or self.room
        batch = inputs.select(runner, room)
        ctx = agent.ChannelContext(chat_id=room, principal_id=batch[0]['record']['sender_id'],
              owner=room=='42', known=True, addressed=True, is_dm=room!=self.room,
              **inputs.origin_fields(batch[0]))
        with inputs.activation(runner, batch):
            self.run = agent._create_durable_run(ctx=ctx,kind='chat_turn',goal='test',conversation='test')
        self.messages = []

    def collect(self):
        extra, ack = inputs.collect(runner, self.run, self.messages)
        self.messages.extend(extra)
        agent._persist_tool_loop_checkpoint(current=self.run, iteration=1, system=[],
                                            messages=self.messages, tools=[])
        ack()
        return extra

    def test_dm_and_legacy_group_do_not_block_the_next_id(self):
        for room in ('18', self.room):
            self.feed(41, 'old', room=room)
            old = self.bot.inputs.get(room+':41')
            old.pop('telegram_group')
            self.bot.inputs._save(old)
            self.feed(41, 'edited', edit=True, room=room)
            self.feed(42, room=room)
            self.start(room)
            self.assertEqual(self.run.origin_message_ids, (42,))
            self.assertIsNone(self.bot.inputs.get(room+':41'))
            self.assertEqual(len(self.collect()), 1)

    def test_pending_revision_holds_only_its_own_wake(self):
        self.feed(1)
        telegram_revisions.before(self.base, '99', self.room, 1, 1)
        self.feed(2)
        self.start()
        self.assertEqual(self.run.origin_message_ids, (2,))
        self.assertEqual(len(self.collect()), 1)
        self.assertFalse(self.bot.inputs.get(self.room+':1')['run_id'])
        self.assertTrue(self.adapter.deliver_telegram_text(self.run.run_id, self.room, 'independent'))

    def test_urgent_banner_only_from_selected_ids(self):
        self.feed(1, '! obsolete')
        self.feed(1, 'edited', edit=True)
        self.feed(2, '! valid')
        class Seen(Exception): pass
        turn = Mock(side_effect=Seen)
        with (patch.multiple(runner, _run_turn=turn, _room_title=Mock(return_value='Topic'),
                            _last_n=Mock(return_value=10), _telegram_media_refs=Mock(return_value=([],[])),
                            _set_busy=Mock()), patch.object(turns.turn_pulse, 'TurnPulse'),
              self.assertRaises(Seen)):
            runner.handle_bot(self.room)
        banner = turn.call_args.kwargs['priority_note']
        self.assertIn('valid', banner)
        self.assertNotIn('obsolete', banner)

    def test_changed_second_bound_id_holds_frozen_batch_not_future_input(self):
        self.feed(1)
        self.feed(2)
        self.start()
        self.feed(2, 'edited', edit=True)
        self.feed(3)
        with self.assertRaises(DeliveryCancelled):
            inputs.collect(runner, self.run, [])
        self.assertEqual([r['record']['message_id'] for r in inputs.select(runner, self.room)], ['3'])
        self.assertEqual(self.bot.inputs.get(self.room+':2')['run_id'], self.run.run_id)

    def test_second_id_after_checkpoint_ack_stops_recovery(self):
        self.feed(1)
        self.feed(2)
        self.start()
        self.assertEqual(len(self.collect()), 2)
        self.assertFalse(self.bot.inputs.items)
        self.adapter.prepare_telegram_text(self.run.run_id, self.room, 'stale')
        self.feed(2, 'changed', edit=True)
        self.manager.recover()
        self.adapter.deliver_pending_text()
        self.bot.client.call.assert_not_called()
        self.assertTrue(agent._delivery_evidence(self.run.run_id)['pending_text_chunks'])

    def test_edited_acknowledged_source_does_not_swallow_a_new_message(self):
        self.feed(1)
        self.start()
        self.collect()
        self.feed(1, 'edited', edit=True)
        self.feed(2)
        with self.assertRaises(DeliveryCancelled):
            inputs.collect(runner, self.run, self.messages)
        self.assertEqual([r['record']['message_id'] for r in inputs.select(runner, self.room)], ['2'])

    def test_late_id_after_ack_is_not_lost_on_restart(self):
        self.feed(1)
        self.start()
        self.collect()
        self.feed(2, 'late')
        self.assertEqual(len(self.collect()), 1)
        self.assertFalse(self.bot.inputs.items)
        self.adapter.prepare_telegram_text(self.run.run_id, self.room, 'stale')
        self.bot.rooms.delete('-100300', [2])
        self.manager.recover()
        self.adapter.deliver_pending_text()
        self.bot.client.call.assert_not_called()
        self.assertTrue(agent._delivery_evidence(self.run.run_id)['pending_text_chunks'])

    def test_direct_reply_revalidates_after_quote_preparation(self):
        self.feed(1)
        self.start()
        self.collect()
        send = Mock(return_value={'message_id':321})
        def prepare(client, params):
            self.feed(1, 'edited', edit=True)
            return send
        with (patch.dict(agent._TELETHON), patch.object(agent.run_context, 'current_run', return_value=self.run),
              patch.object(type(self.bot.client), 'prepare_message', prepare, create=True)):
            botapi.install(agent, self.desks, self.bot)
            with self.assertRaises(DeliveryCancelled):
                agent._TELETHON['reply'](self.room, 'stale')
        send.assert_not_called()

    def test_owner_private_batch_also_checked(self):
        self.feed(1, room='42')
        self.feed(2, room='42')
        self.start('42')
        self.collect()
        self.feed(2, 'edited', edit=True, room='42')
        self.assertFalse(self.adapter.deliver_telegram_text(self.run.run_id, '42', 'stale'))
        self.bot.client.call.assert_not_called()

    def test_replaced_document_and_preview_have_distinct_cache_keys(self):
        client = mtproto.MtprotoClient.__new__(mtproto.MtprotoClient)
        client._seq, client._media_root, client._media_thumbs = 0, self.base/'cache', {}
        async def download(msg, *, file, **opts):
            Path(file).write_bytes((('preview' if opts else 'file') + str(msg.document.id)).encode())
        client.client = NS(download_media=AsyncMock(side_effect=download))
        fake = NS(Channel=type('Channel', (), {}), MessageActionTopicCreate=type('Topic', (), {}))
        self.enterContext(patch.dict(sys.modules, {'telethon.tl.types':fake}))
        def event(version):
            doc = NS(id=version)
            return NS(chat_id=18, is_private=True, get_chat=AsyncMock(), get_sender=AsyncMock(return_value=None),
                      message=NS(id=7, date=None, sender_id=18, document=doc, media=doc, message='caption',
                                 file=NS(name='same.pdf',ext='.pdf',size=7)))
        first, second = event(101), event(102)
        def receive(ev):
            msg = asyncio.run(client._to_update(ev))['message']
            payload = telegram_media.persist(client, self.base, '18', msg)
            return msg, [(self.base / payload[key]) for key in ('media_path','media_preview_path')]
        old, paths = receive(first)
        _, new = receive(second)
        self.assertEqual([p.read_bytes() for p in paths+new], [b'file101', b'preview101', b'file102', b'preview102'])
        second.message.message='new caption'
        self.assertEqual(receive(second)[1], new)
        self.assertEqual(client.client.download_media.await_count, 4)
        client._media_thumbs.clear()
        old.pop('_media_local')
        client.client.get_messages = AsyncMock(return_value=second.message)
        client._run = lambda coro, **kw: asyncio.run(coro)
        with self.assertRaises(ValueError): client.download_media(old, self.base/'wrong')
        with self.assertRaises(ValueError): client.download_file(old['document']['thumbnail']['file_id'], self.base/'wrong')
        self.assertFalse((self.base/'wrong').exists())
