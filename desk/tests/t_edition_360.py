"""Offline transport checks at the native desktop boundary."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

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
        import tempfile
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
