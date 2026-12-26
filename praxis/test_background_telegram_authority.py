"""Background delivery authorization over synthetic on-disk contexts and queues."""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import ANY, AsyncMock, Mock, patch

import agent
import media
import run_manager
from test_telegram_topics import runner


class BackgroundTelegramAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.manager = run_manager.RunManager(self.base)
        self.media_root = self.base / "media"
        self.spool = media.MediaSpool(self.media_root, ttl_seconds=60)
        self.route = "100"
        self.resolve = AsyncMock(return_value=100)
        self.send_text = AsyncMock(return_value=(types.SimpleNamespace(id=234), 1))
        self.send_media = AsyncMock(return_value={"message_id": 456, "random_id": 2, "accepted_at": time.time()})
        self.real_send_media = runner._send_turn_media
        self.failed = Mock()
        self.alert = Mock()
        self.enterContext(patch.multiple(agent, _RUN_MANAGER=self.manager, run_delivery_failed=self.failed))
        self.enterContext(patch.multiple(
            runner, _meta={}, _TEXT_SENDING=set(), _MEDIA_SENDING=set(),
            _MEDIA_ACCEPTED={}, _MEDIA_TOMBSTONES_SETTLED=set(), _MEDIA_SPOOL=self.spool,
            _resolve_entity=self.resolve, _send_message_idempotent=self.send_text,
            _send_turn_media=self.send_media, _buf_push_admitted=AsyncMock(),
        ))
        self.enterContext(patch.object(runner.unanswered, "resolve"))
        self.enterContext(patch.object(runner.owner_delivery, "LEDGER", self.alert))

    def create(self, label, *, kind="chat_turn", mail=False, route="100"):
        channel = agent.ChannelContext(
            chat_id=route, room_id=route,
            principal_id=agent.PRAXIS_SELF_PRINCIPAL if mail else "100",
            origin_text=agent._MAIL_EVENT_ORIGIN if mail else "synthetic input",
            is_dm=bool(route), owner=True, known=True,
            unattended_mail=mail and route is not None, _scope_override="owner",
        )
        return agent._create_durable_run(
            ctx=channel, kind=kind, goal=label, conversation="synthetic",
            run_id=f"run-telegram-recovery-{label}",
        ).run_id

    def stage(self, run_id, *, route="100", old=False):
        source = self.base / "attachment.txt"
        source.write_text("synthetic attachment", encoding="utf-8")
        item = self.spool.resolve_outbound(source, kind="document", target_chat_id=route, scope="owner")
        if old:
            with patch.object(media.time, "time", return_value=time.time() - 120):
                return self.spool.enqueue(replace(item, run_id=run_id))
        return self.spool.enqueue(replace(item, run_id=run_id))

    def intent(self, run_id, *, item=None, text=(), route="100", include_media=True):
        plan = None
        if text:
            plan = {
                "schema": agent._TELEGRAM_TEXT_PLAN_SCHEMA,
                "conversation_id": route, "peer_id": route, "topic_id": None,
                "chunks": [{"index": i, "text": chunk, "delivery_key": f"run:{run_id}:chunk:{i}"}
                           for i, chunk in enumerate(text)],
            }
        ids = [item.queue_id] if item is not None and include_media else []
        agent.run_delivery_started(run_id, chat_id=route, text_chars=sum(map(len, text)),
                                   media_count=len(ids), media_queue_ids=ids, text_plan=plan)

    async def run_clocks(self):
        # Open a second spool view to exercise record rehydration, not the original RAM item.
        reopened = media.MediaSpool(self.media_root, ttl_seconds=60)
        with patch.object(runner, "_MEDIA_SPOOL", reopened):
            await runner._text_outbox_once()
            await runner._media_cleanup_once()

    def assert_no_transport(self):
        self.resolve.assert_not_awaited()
        self.send_text.assert_not_awaited()
        self.send_media.assert_not_awaited()
        self.failed.assert_not_called()
        self.alert.emit.assert_not_called()

    async def test_media_recovery_clock_waits_for_live_handoff_then_sends_once(self):
        main, side = runner._split_clock_jobs(runner._clock_jobs())
        self.assertNotIn("media", main)
        period, tick = side["media"]
        self.assertEqual(period, 60.0)
        self.assertIs(tick, runner._media_cleanup_once)
        run_id = self.create("foreground-owner")
        item = self.stage(run_id)
        self.intent(run_id, item=item)
        with patch.object(runner, "_MEDIA_HANDOFFS", {run_id}):
            await tick()
            self.assert_no_transport()
            self.assertEqual(len(self.spool.pending()), 1)
        with patch.object(runner, "_MEDIA_SENDING", {item.queue_id}):
            await tick()
            self.assert_no_transport()
        await tick()
        self.send_media.assert_awaited_once()
        self.assertFalse(self.spool.pending())
        await tick()
        self.send_media.assert_awaited_once()

    async def test_media_recovery_waits_for_text_before_and_during_replay(self):
        run_id = self.create("replay-order")
        item = self.stage(run_id)
        self.intent(run_id, item=item, text=("pending",))
        await runner._media_cleanup_once()
        self.assert_no_transport()

        async def send(*args, **kwargs):
            self.assertIn(run_id, runner._TEXT_SENDING)
            await runner._media_cleanup_once()
            self.send_media.assert_not_awaited()
            return types.SimpleNamespace(id=234), 1

        self.send_text.side_effect = send
        await runner._text_outbox_once()
        self.send_text.assert_awaited_once()
        self.assertNotIn(run_id, runner._TEXT_SENDING)
        await runner._media_cleanup_once()
        self.send_media.assert_awaited_once()
        self.assertFalse(self.spool.pending())

    async def test_flagged_and_legacy_mail_hold_pending_text_and_media(self):
        for label, route in (("explicit-mail", "100"), ("legacy-mail", None)):
            run_id = self.create(label, kind="task_window", mail=True, route=route)
            item = self.stage(run_id, old=True)
            self.intent(run_id, item=item, text=("first", "second"))
            agent.run_delivery_text_chunk_accepted(
                run_id, index=0, delivery_key=f"run:{run_id}:chunk:0", message_id=123)
            agent.run_delivery_media_started(run_id, item.queue_id)
            rows = self.manager.events(run_id, strict=True)
            await self.run_clocks()
            await self.run_clocks()
            self.assertEqual(rows, self.manager.events(run_id, strict=True))
            self.assertEqual(self.manager.manifest(run_id)["status"], "running")
            self.assertTrue(item.path.exists())
            self.assertIn(item.queue_id, {pending.queue_id for pending in self.spool.pending()})
        self.assert_no_transport()

    async def test_missing_origin_wrong_route_and_media_not_in_parent_hold(self):
        for label in ("missing-origin", "wrong-route", "unlisted-media"):
            run_id = self.create(label)
            item = self.stage(run_id, route="101" if label == "wrong-route" else "100", old=True)
            self.intent(run_id, item=item, text=() if label == "unlisted-media" else ("pending",),
                        route="101" if label == "wrong-route" else "100",
                        include_media=label != "unlisted-media")
            if label == "missing-origin":
                (self.manager.path(run_id) / "context.md").unlink()
            await self.run_clocks()
            self.assertIn(item.queue_id, {pending.queue_id for pending in self.spool.pending()})
        self.assert_no_transport()

    async def test_accepted_media_is_reconciled_not_resent_even_when_origin_is_missing(self):
        run_id = self.create("accepted")
        item = self.stage(run_id, old=True)
        self.intent(run_id, item=item)
        agent.run_delivery_media_started(run_id, item.queue_id)
        self.spool.discard(item.queue_id, receipt={"message_id": 88, "random_id": 5, "accepted_at": time.time()})
        (self.manager.path(run_id) / "context.md").unlink()
        await self.run_clocks()
        self.assert_no_transport()
        self.assertEqual(agent.run_delivery_media_retry_policy(run_id, item.queue_id), "ack")
        self.assertEqual(self.spool.outbox_results("delivered")[0]["result"]["message_id"], 88)

    async def test_authorized_text_skips_accepted_prefix_and_only_listed_media_runs(self):
        run_id = self.create("allowed")
        item = self.stage(run_id, old=True)
        self.intent(run_id, item=item, text=("accepted", "pending"))
        agent.run_delivery_text_chunk_accepted(
            run_id, index=0, delivery_key=f"run:{run_id}:chunk:0", message_id=123)
        # A real media attempt writes its start even if interrupted before acceptance.
        agent.run_delivery_media_started(run_id, item.queue_id)
        await self.run_clocks()
        self.send_media.assert_awaited_once()
        self.send_text.assert_awaited_once_with(
            100, "pending", delivery_key=f"run:{run_id}:chunk:1", reply_to=None,
            before_send=ANY)
        self.assertEqual(agent._delivery_evidence(run_id)["message_ids"], ["123", "234"])

    async def test_authorized_origin_does_not_authorize_resending_an_in_doubt_effect(self):
        run_id = self.create("authorized-but-uncertain")
        item = self.stage(run_id, old=True)
        self.intent(run_id, item=item, text=("unconfirmed",))
        agent.run_delivery_media_started(run_id, item.queue_id)
        self.manager.transition(run_id, "in_doubt", expected="running", reason="synthetic unknown")
        os.utime(item.path, (time.time() - 120, time.time() - 120))
        before = self.manager.events(run_id, strict=True)
        await self.run_clocks()
        self.assert_no_transport()
        self.assertEqual(self.manager.events(run_id, strict=True), before)
        self.assertEqual(self.manager.manifest(run_id)["status"], "in_doubt")
        self.assertEqual(self.spool.pending()[0].queue_id, item.queue_id)

    async def test_wrong_media_scope_holds_pending_upload(self):
        run_id = self.create("wrong-media-scope")
        source = self.base / "scope.txt"
        source.write_text("synthetic attachment", encoding="utf-8")
        item = self.spool.resolve_outbound(source, kind="document", target_chat_id="100", scope="known")
        item = self.spool.enqueue(replace(item, run_id=run_id))
        self.intent(run_id, item=item)
        await self.run_clocks()
        self.assert_no_transport()
        self.assertEqual(self.spool.pending()[0].queue_id, item.queue_id)

    async def test_closed_parent_cannot_authorize_an_unsettled_send(self):
        run_id = self.create("closed")
        item = self.stage(run_id, old=True)
        self.intent(run_id, item=item, text=("unconfirmed",))
        self.manager.append_event(run_id, "tool_failed", call_id=f"delivery:{run_id}", tool="telegram.deliver")
        before = self.manager.events(run_id, strict=True)
        await self.run_clocks()
        self.assert_no_transport()
        self.assertEqual(self.manager.events(run_id, strict=True), before)
        self.assertEqual(self.spool.pending()[0].queue_id, item.queue_id)

    async def test_cancel_between_the_authority_check_and_the_wire_sends_no_text(self):
        # Разрешение прочитано в начале прохода; отмена приходит, пока резолвится адрес.
        run_id = self.create("cancel-at-text-wire")
        self.intent(run_id, text=("first", "second"))

        async def cancelled_while_resolving(peer_id):
            self.manager.request_cancel(run_id, actor="desk:owner", reason="прервано из окна")
            return 100

        with patch.object(runner, "_resolve_entity",
                          AsyncMock(side_effect=cancelled_while_resolving)):
            await self.run_clocks()
        self.send_text.assert_not_awaited()
        self.failed.assert_not_called()
        # Оба куска так и ждут; позже ход к сети тоже не допущен.
        evidence = agent._delivery_evidence(run_id)
        self.assertEqual([chunk["index"] for chunk in evidence["pending_text_chunks"]], [0, 1])
        await self.run_clocks()
        self.send_text.assert_not_awaited()

    async def test_cancel_between_the_authority_check_and_the_wire_sends_no_media(self):
        run_id = self.create("cancel-at-media-wire")
        item = self.stage(run_id, old=True)
        self.intent(run_id, item=item)

        async def cancelled_while_resolving(peer_id):
            self.manager.request_cancel(run_id, actor="desk:owner", reason="прервано из окна")
            return 100

        with patch.object(runner, "_resolve_entity",
                          AsyncMock(side_effect=cancelled_while_resolving)):
            await self.run_clocks()
        self.send_media.assert_not_awaited()
        self.failed.assert_not_called()
        self.assertIn(item.queue_id, {pending.queue_id for pending in self.spool.pending()})
        await self.run_clocks()
        self.send_media.assert_not_awaited()

    async def test_text_authority_is_rechecked_by_the_transport_before_send(self):
        run_id = self.create("cancel-during-text-preparation")
        self.intent(run_id, text=("pending",))
        authority = []

        def may_send(*args, **kwargs):
            authority.append((args, kwargs))
            return len(authority) < 3  # pass + per-chunk gate; final transport gate holds

        async def prepared_send(*args, **kwargs):
            await kwargs["before_send"]()
            return types.SimpleNamespace(id=234), 1

        self.send_text.side_effect = prepared_send
        with patch.object(agent, "run_telegram_delivery_may_send", side_effect=may_send):
            await runner._text_outbox_once()

        self.send_text.assert_awaited_once()
        self.failed.assert_not_called()
        self.assertEqual(len(authority), 3)
        evidence = agent._delivery_evidence(run_id)
        self.assertEqual([chunk["index"] for chunk in evidence["pending_text_chunks"]], [0])

    async def test_media_authority_is_rechecked_by_the_transport_before_send(self):
        run_id = self.create("cancel-during-media-preparation")
        item = self.stage(run_id, old=True)
        self.intent(run_id, item=item)
        os.utime(item.path, (time.time() - 120, time.time() - 120))
        async def prepared_send(*args, **kwargs):
            self.manager.request_pause(run_id, actor="desk:owner", reason="synthetic pause")
            await kwargs["before_send"]()
            self.fail("upload reached the wire after pause")

        send_file = AsyncMock(side_effect=prepared_send)
        result = Mock()
        with (patch.object(runner, "_send_turn_media", new=self.real_send_media),
              patch.object(runner, "_send_file_idempotent", send_file),
              patch.object(agent, "run_delivery_media_result", result)):
            await self.run_clocks()

        send_file.assert_awaited_once()
        result.assert_not_called()
        self.failed.assert_not_called()
        self.assertTrue(item.path.is_file())
        self.assertFalse(self.spool.outbox_results("expired"))
        self.assertIn(item.queue_id, {pending.queue_id for pending in self.spool.pending()})

    async def test_owner_delivery_stays_queued_if_binding_changes_before_transport(self):
        delivery = {"id": "delivery-test", "status": "queued", "revision": 1,
                    "transports": ["telegram"], "title": "Reminder", "body": "Scheduled item"}
        self.alert.current_for_transport.return_value = delivery
        accepted = Mock()

        async def send(_chat, _text, *, delivery_key, before_send, expected_user_id):
            self.assertEqual(expected_user_id, 100)
            await before_send()
            accepted(delivery_key)

        with (patch.object(runner, '_owner_dm', side_effect=[(100, ''), (200, '')]),
              patch.object(runner, '_send_message_idempotent', side_effect=send),
              patch.object(runner.owner_delivery, 'format_telegram', return_value='Reminder')):
            result = await runner._deliver_owner_item(delivery)

        self.assertEqual(result, delivery)
        accepted.assert_not_called()
        self.alert.mark_delivered.assert_not_called()
