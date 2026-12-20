"""Offline transport checks at the native desktop boundary."""
from types import SimpleNamespace
import asyncio
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from localharness import botapi, mtproto


class Quoting(unittest.IsolatedAsyncioTestCase):
    async def test_old_quote_checked_before_sending(self):
        sender = object.__new__(mtproto.MtprotoClient)
        peer = -700
        message = SimpleNamespace(id=51, chat_id=peer, reply_to=SimpleNamespace(
            forum_topic=True, reply_to_top_id=8))
        sender.client = SimpleNamespace(get_messages=AsyncMock(return_value=message),
            send_message=AsyncMock(return_value=SimpleNamespace(id=88)))
        params = dict(chat_id=peer, message_thread_id=8, text="fixture",
                      reply_parameters={"message_id":51, "allow_sending_without_reply":False})
        await sender._send_message(params)
        self.assertEqual(sender.client.send_message.await_args.kwargs["reply_to"], 51)
        for other in (9, None):
            with self.assertRaises(ValueError):
                await sender._send_message(dict(params, message_thread_id=other))
        message.chat_id = -701
        with self.assertRaises(ValueError):
            await sender._send_message(params)
        sender.client.get_messages.return_value = None
        with self.assertRaises(ValueError):
            await sender._send_message(params)
        self.assertEqual(sender.client.send_message.await_count, 1)

    def test_room_guard_blocks_effect_after_reservation(self):
        transport = object.__new__(botapi.BotTransport)
        transport._send_guard = Mock()
        transport._guard_room = Mock(side_effect=RuntimeError("stop"))
        from telegram_receipts import UnknownDelivery
        transport.client = SimpleNamespace(_base="fixture")
        transport.me = {}
        send = Mock(return_value={"message_id": 123})
        with tempfile.TemporaryDirectory() as transport.tree:
            def one():
                return transport._once("test-id", "sendMessage", {}, send,
                                       preflight=lambda: transport._preflight("-700", 3))
            with self.assertRaisesRegex(RuntimeError, "stop"):
                one()
            send.assert_not_called()
            transport._guard_room = Mock()
            send.side_effect = TimeoutError("unconfirmed")
            with self.assertRaises(UnknownDelivery):
                one()
            send.side_effect = None
            with self.assertRaises(UnknownDelivery):
                one()
            send.assert_called_once()


class TelegramDelivery(unittest.TestCase):
    def setUp(self):
        import agent
        import owner_stop
        from pathlib import Path
        self.enterContext(patch.object(owner_stop, "paused", return_value=False))
        transport = self.transport = object.__new__(botapi.BotTransport)
        transport.tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        transport.agent = agent
        transport.me = {"id": 100}
        transport._stop = threading.Event()
        transport._before_send = Mock()
        transport.sent_now = []
        transport.rooms = botapi.Rooms(transport.tree, None, "test")
        transport.rooms.record = Mock()
        transport.contacts = SimpleNamespace(label=lambda *_: "fixture")
        transport.client = object.__new__(mtproto.MtprotoClient)
        transport.client._run = lambda task, timeout: asyncio.run(task)

    def test_stop_during_quote_and_refused_quote_are_retryable(self):
        from telegram_retry import DeliveryCancelled
        bot = self.transport
        sender = AsyncMock(return_value=SimpleNamespace(id=77))
        header = SimpleNamespace(forum_topic=True, reply_to_top_id=9)

        async def lookup(peer, ids):
            if blocked:
                bot._stop.set()
            return SimpleNamespace(id=ids, chat_id=peer, reply_to=header)

        bot.client.client = SimpleNamespace(get_messages=lookup, send_message=sender)

        def deliver():
            return bot.deliver_text("-700__topic__8", "fixture", "51", run_id="test",
                                    delivery_key="one", receipt_id=True)

        blocked = False
        self.assertIsInstance(deliver(), bot.agent.DirectSendRefusal)
        header.reply_to_top_id = 8
        blocked = True
        with self.assertRaises(DeliveryCancelled):
            deliver()
        sender.assert_not_called()
        blocked = False
        bot._stop.clear()
        self.assertEqual(deliver(), "77")
        self.assertEqual(deliver(), "77")
        sender.assert_awaited_once()
        self.assertEqual(sender.await_args.kwargs["reply_to"], 51)

    def test_unknown_receipt_fences_new_key_only_in_same_turn(self):
        from telegram_receipts import UnknownDelivery
        bot = self.transport
        call = Mock(side_effect=[TimeoutError("lost acceptance"), {"message_id": 61}, {"message_id": 62}])
        bot.client = SimpleNamespace(call=call)

        def deliver(key, text="fixture", run="turn"):
            return bot.deliver_text("101", text, run_id=run, delivery_key=key, receipt_id=True)

        for key in ("first", "first", "another"):
            with self.assertRaises(UnknownDelivery) as error:
                deliver(key)
            with patch.object(bot.agent.tool_report, "note") as note:
                bot.agent._direct_send_outcome("reply", error.exception)
                note.assert_called_once_with(outcome="in_doubt")
        call.assert_called_once()
        self.assertEqual(deliver("edited", "edited"), "61")
        self.assertEqual(deliver("later", run="new"), "62")
