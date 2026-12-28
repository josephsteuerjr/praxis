"""Keep the shared Matrix protocol, store, recovery and Telegram routing checks.

Only the server binds MatrixService to the MTProto reply hook, startup scan
and service shutdown. Hélène uses localharness.matrix_pilot.Pilot with its
own store and receipts (t_matrix_wave4, t_matrix_pilot_2612).
"""
import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

import agent
import matrix_adapter
import run_manager


ROOM = "!pilot:example.org"
BOT = "@praxis-bot:example.org"
TIM = "@tim:example.net"
CHAT = matrix_adapter.chat_from_room(ROOM)


server_dispatch = unittest.skip('Server MatrixService dispatch through mtproto_runner; the desktop pilot is independent')
server_lifecycle = unittest.skip('Server Matrix startup/resume/cleanup belongs to mtproto_runner, not the desktop pilot')


class Mind:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeApi:
    def __init__(self):
        self.sent = []
        self.failures = 0
        self.sync_payloads = []
        self.typing = []
        self.typing_failures = 0
        self.read_receipts = []
        self.read_receipt_failures = 0
        self.state_events = [
            {"type": "m.room.join_rules", "state_key": "", "content": {"join_rule": "invite"}},
            {"type": "m.room.history_visibility", "state_key": "",
             "content": {"history_visibility": "shared"}},
        ]

    async def send_text(self, room_id, txn_id, text, reply_to=""):
        self.sent.append({"room_id": room_id, "txn_id": txn_id, "text": text, "reply_to": reply_to})
        if self.failures:
            self.failures -= 1
            raise httpx.ConnectError("test network", request=httpx.Request("PUT", "https://example.org"))
        return f"$event-{len(self.sent)}"

    async def set_typing(self, room_id, typing, timeout_ms=30_000):
        self.typing.append({"room_id": room_id, "typing": typing, "timeout_ms": timeout_ms})
        if self.typing_failures:
            self.typing_failures -= 1
            raise httpx.ConnectError("test typing network", request=httpx.Request("PUT", "https://example.org"))

    async def send_read_receipt(self, room_id, event_id):
        self.read_receipts.append({"room_id": room_id, "event_id": event_id})
        if self.read_receipt_failures:
            self.read_receipt_failures -= 1
            raise httpx.ConnectError("test receipt network", request=httpx.Request("POST", "https://example.org"))

    async def room_state(self, room_id):
        return [dict(item) for item in self.state_events]

    async def sync(self, since, timeout_ms):
        if self.sync_payloads:
            item = self.sync_payloads.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        raise asyncio.CancelledError

    async def close(self):
        pass


def config(root):
    return matrix_adapter.MatrixConfig(
        homeserver="https://example.org", user_id=BOT, access_token="secret-test-token",
        room_id=ROOM, allowed_senders=frozenset({TIM}), state_dir=Path(root), sync_timeout_ms=1,
    )


def event(event_id="$in-1", body="ау", sender=TIM):
    return {"room_id": ROOM, "event_id": event_id, "sender": sender, "type": "m.room.message",
            "content": {"msgtype": "m.text", "body": body}}


class MatrixConfigTests(unittest.TestCase):
    def test_disabled_and_fail_closed_policy(self):
        self.assertIsNone(matrix_adapter.MatrixConfig.from_env({}))
        with tempfile.TemporaryDirectory() as root:
            base = {
                "PRAXIS_MATRIX_ENABLED": "1", "PRAXIS_MATRIX_HOMESERVER": "https://example.org",
                "PRAXIS_MATRIX_USER_ID": BOT, "PRAXIS_MATRIX_ACCESS_TOKEN": "secret-test-token",
                "PRAXIS_MATRIX_ROOM_ID": ROOM, "PRAXIS_MATRIX_STATE_DIR": root,
            }
            with self.assertRaises(ValueError):
                matrix_adapter.MatrixConfig.from_env(base)
            cfg = matrix_adapter.MatrixConfig.from_env({**base, "PRAXIS_MATRIX_ALLOWED_SENDERS": TIM})
            self.assertEqual(cfg.allowed_senders, frozenset({TIM}))
            self.assertNotIn("secret-test-token", repr(cfg))

    def test_real_pilot_room_id_without_server_suffix_is_valid(self):
        room = "!miIq7BLvCwLAyoQVX8OL5KWkNL51eRgH_gpwreqMeMM"
        self.assertEqual(matrix_adapter.room_from_chat(matrix_adapter.chat_from_room(room)), room)

    def test_chat_routing_does_not_stringify_arbitrary_objects(self):
        class PretendMatrixChat:
            def __str__(self):
                return CHAT

        class TextSubclass(str):
            pass

        self.assertTrue(matrix_adapter.is_matrix_chat(CHAT))
        self.assertFalse(matrix_adapter.is_matrix_chat(TextSubclass(CHAT)))
        with self.assertRaises(ValueError):
            matrix_adapter.room_from_chat(TextSubclass(CHAT))
        self.assertFalse(matrix_adapter.is_matrix_chat(123))
        self.assertFalse(matrix_adapter.is_matrix_chat(0))
        self.assertFalse(matrix_adapter.is_matrix_chat(PretendMatrixChat()))
        with self.assertRaises(ValueError):
            matrix_adapter.room_from_chat(PretendMatrixChat())

    def test_homeserver_requires_tls_except_on_loopback(self):
        with tempfile.TemporaryDirectory() as root:
            base = {
                "PRAXIS_MATRIX_ENABLED": "1", "PRAXIS_MATRIX_USER_ID": BOT,
                "PRAXIS_MATRIX_ACCESS_TOKEN": "secret-test-token", "PRAXIS_MATRIX_ROOM_ID": ROOM,
                "PRAXIS_MATRIX_ALLOWED_SENDERS": TIM, "PRAXIS_MATRIX_STATE_DIR": root,
            }
            with self.assertRaisesRegex(ValueError, "requires HTTPS"):
                matrix_adapter.MatrixConfig.from_env({**base, "PRAXIS_MATRIX_HOMESERVER": "http://matrix.example.org"})
            for url in ("https://matrix.example.org", "http://127.0.0.1:8008",
                        "http://localhost:8008", "http://[::1]:8008"):
                with self.subTest(url=url):
                    cfg = matrix_adapter.MatrixConfig.from_env({**base, "PRAXIS_MATRIX_HOMESERVER": url})
                    self.assertEqual(cfg.homeserver, url)

    def test_secret_is_not_in_durable_state(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-1")
            store.prepare_outbound(key="k", room_id=ROOM, text="ответ", reply_to="$in-1",
                                   run_id="run-1", call_id="call-1", source_event_id="$in-1")
            self.assertNotIn("secret-test-token", Path(root, "state.json").read_text())


class MatrixStoreTests(unittest.TestCase):
    def test_accepted_reply_keeps_bound_run_recoverable_after_restart(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            self.assertTrue(store.claim(event()))
            store.bind_run("$in-1", "run-1")
            store.prepare_outbound(key="k", room_id=ROOM, text="привет", reply_to="$in-1",
                                   run_id="run-1", call_id="call-1", source_event_id="$in-1")
            store.accept("k", "$out-1")
            restarted = matrix_adapter.MatrixStore(Path(root))
            self.assertTrue(restarted.claim(event()))
            self.assertEqual(restarted.inbound("$in-1")["status"], "processing")
            self.assertEqual(restarted.inbound("$in-1")["run_id"], "run-1")
            self.assertEqual(restarted.history(), [])
            restarted.finish("$in-1")
            self.assertEqual(restarted.history(), [
                {"role": "user", "content": "ау"}, {"role": "assistant", "content": "привет"},
            ])

    def test_partial_outbound_acceptance_does_not_close_ingress(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            self.assertTrue(store.claim(event()))
            store.bind_run("$in-1", "run-1")
            for key, call_id in (("k1", "call-1"), ("k2", "call-2")):
                store.prepare_outbound(key=key, room_id=ROOM, text=key, reply_to="$in-1",
                                       run_id="run-1", call_id=call_id, source_event_id="$in-1")
            store.accept("k1", "$out-1")
            restarted = matrix_adapter.MatrixStore(Path(root))
            self.assertTrue(restarted.claim(event()))
            self.assertEqual(restarted.inbound("$in-1")["status"], "processing")
            restarted.accept("k2", "$out-2")
            self.assertTrue(restarted.claim(event()))
            self.assertEqual(restarted.inbound("$in-1")["status"], "processing")
            self.assertEqual(restarted.inbound("$in-1")["run_id"], "run-1")
            self.assertEqual(restarted.history(), [])

    def test_invalid_receipt_does_not_accept_outbound(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.prepare_outbound(key="k", room_id=ROOM, text="answer", reply_to="",
                                   run_id="run-1", call_id="call-1", source_event_id="$in-1")
            for eid in (1, ["$out"], "out", "$", "$out\t"):
                with self.subTest(eid=eid), self.assertRaises(ValueError):
                    store.accept("k", eid)
            self.assertFalse(store.outbound("k")["receipt"])

    def test_same_outbox_key_cannot_change_text(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            kwargs = dict(key="k", room_id=ROOM, text="один", reply_to="",
                          run_id="run-1", call_id="call-1", source_event_id="$in-1")
            store.prepare_outbound(**kwargs)
            with self.assertRaises(run_manager.RunConflict):
                store.prepare_outbound(**{**kwargs, "text": "другой"})


class MatrixApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_messages_backward_is_bounded_to_prior_sync(self):
        with tempfile.TemporaryDirectory() as root:
            api = matrix_adapter.MatrixApi(config(root))
            await api.close()
            def handler(request):
                self.assertEqual(request.method, "GET")
                self.assertEqual(request.url.path, f"/_matrix/client/v3/rooms/{ROOM}/messages")
                self.assertEqual(dict(request.url.params),
                                 {"dir": "b", "from": "page", "to": "old", "limit": "100"})
                return httpx.Response(200, json={"start": "page", "end": "old", "chunk": []})
            async with httpx.AsyncClient(base_url=api.config.homeserver,
                                         transport=httpx.MockTransport(handler)) as api._client:
                self.assertEqual((await api.messages(ROOM, "page", "old"))["end"], "old")

    async def test_send_text_uses_matrix_html_and_plain_fallback(self):
        with tempfile.TemporaryDirectory() as root:
            api = matrix_adapter.MatrixApi(config(root))
            await api._client.aclose()
            requests = []

            def handler(request):
                requests.append(request)
                return httpx.Response(200, json={"event_id": f"$out-{len(requests)}"})

            api._client = httpx.AsyncClient(
                base_url=api.config.homeserver, transport=httpx.MockTransport(handler),
            )
            try:
                plain_event = await api.send_text(ROOM, "txn-plain", "просто текст")
                formatted_event = await api.send_text(
                    ROOM, "txn-formatted", "**жирный**\n[сайт](https://example.org?a=1&b=2)",
                    reply_to="$in-1",
                )
            finally:
                await api.close()

            self.assertEqual((plain_event, formatted_event), ("$out-1", "$out-2"))
            self.assertEqual(json.loads(requests[0].content), {
                "msgtype": "m.text", "body": "просто текст",
            })
            self.assertEqual(json.loads(requests[1].content), {
                "msgtype": "m.text",
                "body": "жирный\nсайт (https://example.org?a=1&b=2)",
                "format": "org.matrix.custom.html",
                "formatted_body": '<p><strong>жирный</strong><br />\n'
                                  '<a href="https://example.org?a=1&amp;b=2">сайт</a></p>',
                "m.relates_to": {"m.in_reply_to": {"event_id": "$in-1"}},
            })

    async def test_typing_http_contract_and_room_scope(self):
        with tempfile.TemporaryDirectory() as root:
            api = matrix_adapter.MatrixApi(config(root))
            await api._client.aclose()
            requests = []

            def handler(request):
                requests.append(request)
                return httpx.Response(200, json={})

            api._client = httpx.AsyncClient(
                base_url=api.config.homeserver, transport=httpx.MockTransport(handler),
            )
            try:
                await api.set_typing(ROOM, True)
                await api.set_typing(ROOM, False)
                with self.assertRaises(ValueError):
                    await api.set_typing("!other:example.org", True)
            finally:
                await api.close()

            self.assertEqual(len(requests), 2)
            self.assertTrue(all(item.method == "PUT" for item in requests))
            expected_path = ("/_matrix/client/v3/rooms/%21pilot%3Aexample.org/typing/"
                             "%40praxis-bot%3Aexample.org")
            self.assertTrue(all(item.url.raw_path.decode() == expected_path for item in requests))
            self.assertEqual(json.loads(requests[0].content), {"typing": True, "timeout": 30_000})
            self.assertEqual(json.loads(requests[1].content), {"typing": False})

    async def test_read_receipt_http_contract_and_exact_target(self):
        with tempfile.TemporaryDirectory() as root:
            api = matrix_adapter.MatrixApi(config(root))
            await api._client.aclose()
            requests = []

            def handler(request):
                requests.append(request)
                return httpx.Response(200, json={})

            api._client = httpx.AsyncClient(
                base_url=api.config.homeserver, transport=httpx.MockTransport(handler),
            )
            try:
                await api.send_read_receipt(ROOM, "$in-1")
                with self.assertRaises(ValueError):
                    await api.send_read_receipt("!other:example.org", "$in-1")
                with self.assertRaises(ValueError):
                    await api.send_read_receipt(ROOM, "not-an-event")
            finally:
                await api.close()

            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0].method, "POST")
            self.assertEqual(requests[0].url.raw_path.decode(),
                             "/_matrix/client/v3/rooms/%21pilot%3Aexample.org/receipt/m.read/%24in-1")
            self.assertEqual(json.loads(requests[0].content), {})


def unbound_run(root, manager, item, *, room=ROOM, history=None, status="done"):
    def crash_before_binding(chat_id, conversation, **kwargs):
        return agent._create_durable_run(
            ctx=kwargs["ctx"], kind="chat_turn", goal=conversation,
            conversation=conversation, history=history)

    service = matrix_adapter.MatrixService(
        replace(config(root), room_id=room), mind=Mind(), api=FakeApi(), voice=crash_before_binding)
    run = service._voice(item)
    if status != "running":
        manager.transition(run.run_id, status)
    return run.run_id


def reply_manager(call_id, target):
    def events(rid, **kwargs):
        yield {"kind": "tool_started", "call_id": call_id, "tool": "reply",
               "args": {"reply_to": target}, "side_effect": True, "idempotent": True,
               "idempotency_key": f"telegram-outbox:{rid}:tool:{call_id}"}
    return SimpleNamespace(manifest=lambda rid: {"status": "done"}, iter_events=events)


class MatrixServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_in_doubt_holds_outbox_before_and_after_policy_check(self):
        for status in ("in_doubt", "failed", "blocked"):
            for startup, change in ((True, False), (True, True), (False, False), (False, True)):
                with (self.subTest(status=status, startup=startup, change=change), tempfile.TemporaryDirectory() as root,
                      patch.object(agent, "_runs") as runs, patch.object(agent, "resume_durable_run") as resume):
                    api = FakeApi()
                    service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                    store = service.store
                    store.claim(event())
                    store.bind_run("$in-1", "rid")
                    store.prepare_outbound(key="matrix-outbox:rid:tool:c", room_id=ROOM, text="held", reply_to="",
                        run_id="rid", call_id="c", source_event_id="$in-1")
                    if change:
                        store.mark_attempt("matrix-outbox:rid:tool:c")
                        store.mark_attempt("matrix-outbox:rid:tool:c", "timeout")
                    saved = store.outbound("matrix-outbox:rid:tool:c")
                    manifest = runs.return_value.manifest
                    runs.return_value.iter_events.side_effect = reply_manager("c", None).iter_events
                    manifest.return_value = {"status": "paused" if change else status}
                    checks = 0
                    async def policy():
                        nonlocal checks
                        checks += 1
                        if checks == (2 if startup else 1):
                            manifest.return_value = {"status": status}
                    with patch.object(service, "validate_room_policy", side_effect=policy):
                        if startup:
                            await service.start()
                        else:
                            await service._process(event(), recovery=True)
                    self.assertFalse(api.sent)
                    self.assertEqual(store.outbound("matrix-outbox:rid:tool:c"), saved)
                    resume.assert_not_called()
                    manifest.return_value = {"status": "done"}
                    for _ in range(2):
                        service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                        await service.start()
                        if change:
                            self.assertFalse(api.sent)
                            self.assertEqual(service.store.inbound("$in-1")["status"], "blocked")
                            self.assertFalse(service.store.history())
                            resume.assert_not_called()
                            continue
                        self.assertEqual([item["txn_id"] for item in api.sent], [saved["txn_id"]])
                        self.assertEqual(service.store.inbound("$in-1")["status"], "done")
                        self.assertEqual([e["content"] for e in service.store.history()], ["ау", "held"])
                        resume.assert_not_called()

    async def test_legacy_hold_needs_exact_launch_and_done(self):
        reason = "prior Matrix run requires explicit reconciliation before ingress can resume"
        for case in ("ok", "manual", "wrong_event", "wrong_room", "wrong_run"):
            with (self.subTest(case=case), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs") as runs, patch.object(agent, "resume_durable_run") as resume,
                  patch.object(agent, "_load_exact_run_channel") as load):
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                store = service.store
                store.claim(event())
                store.bind_run("$in-1", "rid")
                store.prepare_outbound(key="matrix-outbox:rid:tool:c", room_id=ROOM, text="held", reply_to="",
                                       run_id="rid", call_id="c", source_event_id="$in-1")
                store.block("$in-1", reason + ("!" if case == "manual" else ""))
                runs.return_value.context.return_value = SimpleNamespace(kind="chat_turn", origin_chat_id=CHAT,
                    delivery_chat_id=CHAT if case != "wrong_room" else "other",
                    run_id="rid" if case != "wrong_run" else "other")
                load.return_value = (SimpleNamespace(room_id=CHAT, address_kind="matrix_room_message",
                    principal_id=TIM, origin_text="ау"), {"conversation": matrix_adapter._conversation(
                        TIM, "$in-1" if case != "wrong_event" else "$other", "ау")})
                runs.return_value.manifest.return_value = {"status": "in_doubt"}
                await service.start()
                self.assertFalse(api.sent)
                runs.return_value.iter_events.side_effect = reply_manager("c", None).iter_events
                runs.return_value.manifest.return_value = {"status": "done"}
                for _ in range(2):
                    service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                    await service.start()
                    self.assertEqual(len(api.sent), int(case == "ok"))
                    self.assertEqual(service.store.inbound("$in-1")["status"], "done" if case == "ok" else "blocked")
                resume.assert_not_called()

    @patch.object(agent, "_runs", new=lambda: reply_manager("c", '$A'))
    async def test_reply_sync_policy_failure_aborts_batch(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            calls = []

            def voice(chat_id, conversation, **kwargs):
                calls.append(conversation)
                if len(calls) > 1:
                    return SimpleNamespace(failed=False, deferred=False)
                kwargs["on_run"]("rid")
                with patch.object(agent, "current_tool_execution", return_value={"run_id": "rid", "call_id": "c"}):
                    with self.assertRaises(agent.DurableSideEffectPending):
                        service.reply_sync(chat_id, "answer", "$A")
                return SimpleNamespace(failed=False, deferred=True)

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            service.loop = asyncio.get_running_loop()
            store = service.store
            store.claim(event("$A"))
            store.finish("$A")
            store.set_next_batch("before", room_id=ROOM, anchor="$A")
            batch = {"next_batch": "after", "rooms": {"join": {
                ROOM: {"timeline": {"events": [event("$B"), event("$C")]}}}}}
            api.sync_payloads = [batch]
            with (patch.object(api, "room_state", side_effect=[api.state_events, httpx.ReadTimeout("state")]),
                  patch.object(asyncio, "sleep"), self.assertRaises(asyncio.CancelledError)):
                await service._sync_loop()
            self.assertEqual(store.next_batch, "before")
            self.assertEqual(store.anchor_for_room(ROOM), "$A")
            self.assertIsNone(store.inbound("$C"))
            self.assertFalse(api.sent)
            saved, = store.outbound_for_event("$B")
            api.sync_payloads = [batch]
            due = store.inbound("$B")["retry_after"] + 1
            with patch.object(matrix_adapter.time, "time", return_value=due), self.assertRaises(asyncio.CancelledError):
                await service._sync_loop()
            self.assertEqual([(r["txn_id"], r["reply_to"]) for r in api.sent], [(saved["txn_id"], "$A")])
            self.assertEqual(store.next_batch, "after")
            self.assertEqual(len(calls), 2)

    async def test_resume_policy_failure_aborts_before_outbox_retry(self):
        with tempfile.TemporaryDirectory() as root, patch.object(agent, "_runs") as runs:
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api,
                voice=lambda *a, **kw: SimpleNamespace(failed=False, deferred=False))
            service.loop = asyncio.get_running_loop()
            store = service.store
            store.claim(event("$A"))
            store.finish("$A")
            store.set_next_batch("before", room_id=ROOM, anchor="$A")
            store.claim(event("$B"))
            store.bind_run("$B", "rid")
            runs.return_value.manifest.return_value = {"status": "paused"}

            def resume(rid):
                with patch.object(agent, "current_tool_execution", return_value={"run_id": rid, "call_id": "c"}):
                    with self.assertRaises(agent.DurableSideEffectPending):
                        service.reply_sync(CHAT, "answer", "$A")
                return {"deferred": True}

            batch = {"next_batch": "after", "rooms": {"join": {
                ROOM: {"timeline": {"events": [event("$B"), event("$C")]}}}}}
            api.sync_payloads = [batch]
            states = [api.state_events, httpx.ReadTimeout("state"), api.state_events]
            with (patch.object(agent, "resume_durable_run", side_effect=resume) as resumed,
                  patch.object(api, "room_state", side_effect=states) as state,
                  patch.object(asyncio, "sleep"), self.assertRaises(asyncio.CancelledError)):
                await service._sync_loop()
            resumed.assert_called_once_with("rid")
            self.assertFalse(api.sent)
            self.assertEqual(state.await_count, 2)
            self.assertEqual(store.next_batch, "before")
            self.assertEqual(store.anchor_for_room(ROOM), "$A")
            self.assertIsNone(store.inbound("$C"))
            saved, = store.outbound_for_event("$B")
            runs.return_value.iter_events.side_effect = reply_manager("c", '$A').iter_events
            runs.return_value.manifest.return_value = {"status": "done"}
            api.sync_payloads = [batch]
            with self.assertRaises(asyncio.CancelledError):
                await service._sync_loop()
            self.assertEqual([(r["txn_id"], r["reply_to"]) for r in api.sent], [(saved["txn_id"], "$A")])
            self.assertEqual(store.next_batch, "after")

    async def test_held_policy_failure_stops_sync_until_safe_replay(self):
        public = [{"type": "m.room.join_rules", "state_key": "", "content": {"join_rule": "public"}}]
        for failure in (public, httpx.ReadTimeout("state unavailable")):
            with (self.subTest(failure=failure), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs") as runs):
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                store = service.store
                store.set_next_batch("before", room_id=ROOM, anchor="$B")
                store.claim(event("$A"))
                store.finish("$A")
                store.claim(event("$B"))
                store.bind_run("$B", "rid")
                saved = store.prepare_outbound(key="matrix-outbox:rid:tool:c", room_id=ROOM, text="answer", reply_to="$A",
                                               run_id="rid", call_id="c", source_event_id="$B")
                runs.return_value.manifest.return_value = {"status": "in_doubt"}
                await service.start()
                self.assertEqual(store.inbound("$B")["status"], "blocked")
                runs.return_value.iter_events.side_effect = reply_manager("c", '$A').iter_events
                runs.return_value.manifest.return_value = {"status": "done"}
                store.claim(event("$retry"))
                batch = {"next_batch": "after", "rooms": {"join": {
                    ROOM: {"timeline": {"events": [event("$new")]}}}}}
                api.sync_payloads = [batch]
                with (patch.object(service, "_process") as process,
                      patch.object(api, "room_state", side_effect=[api.state_events, failure]) as state,
                      patch.object(asyncio, "sleep") as sleep, self.assertRaises(asyncio.CancelledError)):
                    await service._sync_loop()
                process.assert_not_awaited()
                sleep.assert_awaited_once_with(1.0)
                self.assertEqual(state.await_count, 2)
                self.assertFalse(api.sent)
                self.assertEqual(store.outbound("matrix-outbox:rid:tool:c"), saved)
                self.assertIsNone(store.inbound("$new"))
                self.assertEqual(store.next_batch, "before")
                self.assertEqual(store.anchor_for_room(ROOM), "$B")

                api.sync_payloads = [batch]
                with patch.object(service, "_process") as process, self.assertRaises(asyncio.CancelledError):
                    await service._sync_loop()
                self.assertEqual([c.args[0]["event_id"] for c in process.await_args_list], ["$retry", "$new"])
                self.assertEqual([(r["txn_id"], r["reply_to"]) for r in api.sent], [(saved["txn_id"], "$A")])
                self.assertEqual(store.inbound("$B")["status"], "done")
                self.assertEqual(store.next_batch, "after")

    async def test_live_reconciliation_old_target_and_attempt_outcomes(self):
        for case in ("pending", "accepted", "429_success", "429_timeout"):
            with (self.subTest(case=case), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs") as runs, patch.object(agent, "resume_durable_run") as resume,
                  patch.object(agent, "voice_turn_envelope") as voice):
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                store = service.store
                store.claim(event("$A", "first"))
                store.finish("$A")
                store.claim(event("$B", "second"))
                store.bind_run("$B", "rid")
                saved = store.prepare_outbound(key="matrix-outbox:rid:tool:c", room_id=ROOM, text="answer", reply_to="$A",
                                               run_id="rid", call_id="c", source_event_id="$B")
                if case == "accepted":
                    store.mark_attempt("matrix-outbox:rid:tool:c")
                    store.accept("matrix-outbox:rid:tool:c", "$accepted")
                runs.return_value.iter_events.side_effect = reply_manager("c", '$A').iter_events
                manifest = runs.return_value.manifest
                manifest.return_value = {"status": "in_doubt"}
                if case == "accepted":
                    await service._process(event("$B", "second"), recovery=True)
                await service.start()
                self.assertFalse(api.sent)
                self.assertEqual(store.inbound("$B")["status"], "blocked")
                manifest.return_value = {"status": "done"}
                send = api.send_text

                async def scripted(*args):
                    result = await send(*args)
                    if case.startswith("429") and len(api.sent) == 1:
                        httpx.Response(429, request=httpx.Request("PUT", "https://example.org")).raise_for_status()
                    if case == "429_timeout":
                        raise httpx.ReadTimeout("timeout")
                    return result

                api.send_text = scripted
                for now, count in ((100, 1), (101, 1), (140, 2), (200, 2)):
                    api.sync_payloads = [{"next_batch": str(now)}]
                    with patch.object(matrix_adapter.time, "time", return_value=now), self.assertRaises(asyncio.CancelledError):
                        await service._sync_loop()
                    expected = count if case.startswith("429") else int(case != "accepted")
                    self.assertEqual([(r["txn_id"], r["reply_to"]) for r in api.sent], [(saved["txn_id"], "$A")] * expected)
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                await service.start()
                self.assertEqual(len(api.sent), expected)
                uncertain = case == "429_timeout"
                self.assertEqual(service.store.inbound("$B")["status"], "blocked" if uncertain else "done")
                self.assertEqual([r["content"] for r in service.store.history()],
                                 ["first"] if uncertain else ["first", "second", "answer"])
                resume.assert_not_called()
                voice.assert_not_called()

    async def test_resume_uncertainty_precedes_new_outbox_and_survives_restart(self):
        for status in ("running", "done"):
            with (self.subTest(status=status), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs") as runs):
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                store = service.store
                store.claim(event())
                store.bind_run("$in-1", "rid")
                manifest = runs.return_value.manifest
                manifest.return_value = {"status": "running"}

                def uncertain(rid):
                    store.prepare_outbound(key="matrix-outbox:rid:tool:c", room_id=ROOM, text="held", reply_to="",
                                           run_id=rid, call_id="c", source_event_id="$in-1")
                    manifest.return_value = {"status": status}
                    return {"plan_kind": "in_doubt"}

                with patch.object(agent, "resume_durable_run", side_effect=uncertain) as resume:
                    await service._process(event(), recovery=True)
                    service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                    await service.start()
                    self.assertFalse(api.sent)
                    self.assertEqual(service.store.inbound("$in-1")["status"], "blocked")
                    resume.assert_called_once_with("rid")

    async def test_done_does_not_release_manual_block_or_uncertain_attempt(self):
        for attempted in (False, True):
            with (self.subTest(attempted=attempted), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs") as runs):
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                store = service.store
                store.claim(event())
                store.bind_run("$in-1", "rid")
                store.prepare_outbound(key="matrix-outbox:rid:tool:c", room_id=ROOM, text="held", reply_to="",
                                       run_id="rid", call_id="c", source_event_id="$in-1")
                if attempted:
                    store.mark_attempt("matrix-outbox:rid:tool:c")
                    runs.return_value.manifest.return_value = {"status": "in_doubt"}
                    await service._process(event(), recovery=True)
                    self.assertEqual(store.inbound("$in-1")["held_run"], "rid")
                else:
                    store.block("$in-1", "manual")
                runs.return_value.manifest.return_value = {"status": "done"}
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                await service.start()
                await service._process(event(), recovery=True)
                self.assertFalse(api.sent)
                self.assertFalse(service.store.history())
                self.assertEqual(service.store.inbound("$in-1")["status"], "blocked")
                if attempted:
                    self.assertEqual(service.store.outbound("matrix-outbox:rid:tool:c")["status"], "in_doubt")

    async def test_unconfigured_voice_retries_matrix_only(self):
        with (tempfile.TemporaryDirectory() as root, patch.object(agent.llm, "configured", return_value=False),
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root))):
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi())
            service.store.claim(event())
            await service._process(event())
            self.assertEqual(service.store.inbound("$in-1")["status"], "retry")
            self.assertFalse(service.store.history())
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi(),
                                                   voice=lambda *a, **kw: agent.media.TurnEnvelope())
            await service._process(event(), recovery=True)
            self.assertEqual(service.store.inbound("$in-1")["status"], "done")
            self.assertFalse(agent.voice_turn_envelope(123, "hello", speaker="user").failed)

    async def test_reopened_history_appends_only_new_acceptances(self):
        with (tempfile.TemporaryDirectory() as root,
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            rid = unbound_run(root, runs.return_value, event(), status="paused")
            store.bind_run("$in-1", rid)
            for call in ("old", "new"):
                store.prepare_outbound(key=f"matrix-outbox:{rid}:tool:{call}", room_id=ROOM,
                                       text=call, reply_to="", run_id=rid, call_id=call, source_event_id="$in-1")
            store.accept(f"matrix-outbox:{rid}:tool:old", "$old")
            store.finish("$in-1")
            store.recover_paused(config(root))
            self.assertTrue(store.claim(event()))
            store.accept(f"matrix-outbox:{rid}:tool:new", "$new")
            store = matrix_adapter.MatrixStore(Path(root))
            store.finish("$in-1")
            store.finish("$in-1")
            self.assertEqual([entry["content"] for entry in store.history()], ["ау", "old", "new"])
    async def test_typing_surrounds_voice_and_clears_on_error(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            observed = []

            def voice(*args, **kwargs):
                observed.append([dict(row) for row in api.typing])
                raise RuntimeError("voice failed")

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            self.assertTrue(service.store.claim(event()))
            await service._process(event())
            self.assertEqual(observed[0][0], {
                "room_id": ROOM, "typing": True, "timeout_ms": 30_000,
            })
            self.assertEqual(api.typing[-1]["typing"], False)
            self.assertEqual(service.store.inbound("$in-1")["status"], "retry")

    @patch.object(agent, "_runs", new=lambda: reply_manager("call-typing-failure", '$in-1'))
    async def test_typing_failure_does_not_block_answer(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            api.typing_failures = 1

            def voice(chat_id, conversation, **kwargs):
                kwargs["on_run"]("run-typing-failure")
                with patch.object(agent, "current_tool_execution", return_value={
                        "run_id": "run-typing-failure", "call_id": "call-typing-failure"}):
                    service.reply_sync(chat_id, "ответ без индикатора", "$in-1")
                return SimpleNamespace(failed=False)

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            service.loop = asyncio.get_running_loop()
            self.assertTrue(service.store.claim(event()))
            await service._process(event())
            self.assertEqual(len(api.sent), 1)
            self.assertEqual(api.typing[-1]["typing"], False)
            self.assertEqual(service.store.inbound("$in-1")["status"], "done")

    async def test_typing_refreshes_during_long_voice_work(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            with patch.object(matrix_adapter, "_TYPING_REFRESH_SECONDS", 0.01):
                async with service._typing_indicator():
                    async def refreshed():
                        while sum(row["typing"] for row in api.typing) < 2:
                            await asyncio.sleep(0.005)
                    await asyncio.wait_for(refreshed(), timeout=1)
            self.assertGreaterEqual(sum(row["typing"] for row in api.typing), 2)
            self.assertEqual(api.typing[-1]["typing"], False)

    async def test_typing_cancellation_during_entry_and_body_always_clears(self):
        for cancel_during_entry in (True, False):
            with self.subTest(cancel_during_entry=cancel_during_entry), tempfile.TemporaryDirectory() as root:
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                entered = False

                async def run_indicator():
                    nonlocal entered
                    async with service._typing_indicator():
                        entered = True
                        await asyncio.Event().wait()

                task = asyncio.create_task(run_indicator())
                if cancel_during_entry:
                    # Let the context create its refresh task and reach its first await.
                    await asyncio.sleep(0)
                else:
                    while not entered:
                        await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(entered, not cancel_during_entry)
                self.assertEqual(api.typing[-1]["typing"], False)

    async def test_typing_cancellation_during_cleanup_is_drained(self):
        with tempfile.TemporaryDirectory() as root:
            clear_started = asyncio.Event()
            release_clear = asyncio.Event()
            clear_completed = asyncio.Event()

            class BlockingClearApi(FakeApi):
                async def set_typing(self, room_id, typing, timeout_ms=30_000):
                    if not typing:
                        clear_started.set()
                        await release_clear.wait()
                        clear_completed.set()
                        return
                    await super().set_typing(room_id, typing, timeout_ms)

            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=BlockingClearApi())

            async def run_indicator():
                async with service._typing_indicator():
                    pass

            task = asyncio.create_task(run_indicator())
            await asyncio.wait_for(clear_started.wait(), timeout=1)
            task.cancel()
            await asyncio.sleep(0)  # Deliver cancellation while typing=false is in flight.
            release_clear.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
            self.assertTrue(clear_completed.is_set())

    async def test_normal_exit_cancellation_during_refresh_drain_propagates(self):
        with tempfile.TemporaryDirectory() as root:
            refresh_started = asyncio.Event()
            refresh_cancelling = asyncio.Event()
            release_refresh = asyncio.Event()

            class CancellationCleanupApi(FakeApi):
                async def set_typing(self, room_id, typing, timeout_ms=30_000):
                    if typing:
                        refresh_started.set()
                        try:
                            await asyncio.Event().wait()
                        except asyncio.CancelledError:
                            refresh_cancelling.set()
                            await release_refresh.wait()
                            raise
                        return
                    await super().set_typing(room_id, typing, timeout_ms)

            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=CancellationCleanupApi())

            async def run_indicator():
                async with service._typing_indicator():
                    await refresh_started.wait()

            outer = asyncio.create_task(run_indicator())
            await asyncio.wait_for(refresh_cancelling.wait(), timeout=1)
            outer.cancel()
            release_refresh.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(outer, timeout=1)
            self.assertTrue(service.api.typing)
            self.assertFalse(service.api.typing[-1]["typing"])

    async def test_normal_exit_cancellation_during_timeout_clear_drain_propagates(self):
        with tempfile.TemporaryDirectory() as root:
            clear_cancelling = asyncio.Event()
            release_clear = asyncio.Event()

            class CancellationCleanupApi(FakeApi):
                async def set_typing(self, room_id, typing, timeout_ms=30_000):
                    if not typing:
                        try:
                            await asyncio.Event().wait()
                        except asyncio.CancelledError:
                            clear_cancelling.set()
                            await release_clear.wait()
                            raise
                        return
                    await super().set_typing(room_id, typing, timeout_ms)

            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=CancellationCleanupApi())

            async def run_indicator():
                async with service._typing_indicator():
                    pass

            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                outer = asyncio.create_task(run_indicator())
                await asyncio.wait_for(clear_cancelling.wait(), timeout=1)
                outer.cancel()
                release_clear.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(outer, timeout=1)

    async def test_cancellation_resistant_clear_drain_is_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            clear_cancelling = asyncio.Event()
            release_clear = asyncio.Event()

            class BlockingClearApi(FakeApi):
                async def set_typing(self, room_id, typing, timeout_ms=30_000):
                    if not typing:
                        try:
                            await asyncio.Event().wait()
                        except asyncio.CancelledError:
                            clear_cancelling.set()
                            await release_clear.wait()
                            raise
                        return
                    await super().set_typing(room_id, typing, timeout_ms)

            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=BlockingClearApi())

            async def run_indicator():
                async with service._typing_indicator():
                    pass

            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                outer = asyncio.create_task(run_indicator())
                await asyncio.wait_for(clear_cancelling.wait(), timeout=1)
                pending_before_release = False
                try:
                    await asyncio.wait_for(asyncio.shield(outer), timeout=0.1)
                except TimeoutError:
                    pending_before_release = not outer.done()
                finally:
                    # Always unblock the old implementation so this probe leaks no task.
                    release_clear.set()
                    await asyncio.wait_for(outer, timeout=1)
                self.assertFalse(
                    pending_before_release,
                    "typing indicator remained blocked in clear cancellation cleanup",
                )
                self.assertFalse([
                    child for child in asyncio.all_tasks()
                    if child.get_name().startswith("praxis-matrix-typing")
                ])

    async def test_stop_closes_api_after_cancellation_resistant_clear(self):
        with tempfile.TemporaryDirectory() as root:
            clear_cancelling = asyncio.Event()
            release_clear = asyncio.Event()

            class BlockingClearApi(FakeApi):
                def __init__(self):
                    super().__init__()
                    self.closed = False

                async def set_typing(self, room_id, typing, timeout_ms=30_000):
                    if not typing:
                        try:
                            await asyncio.Event().wait()
                        except asyncio.CancelledError:
                            clear_cancelling.set()
                            await release_clear.wait()
                            raise
                        return
                    await super().set_typing(room_id, typing, timeout_ms)

                async def close(self):
                    self.closed = True

            api = BlockingClearApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)

            async def run_indicator():
                async with service._typing_indicator():
                    pass

            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                outer = asyncio.create_task(run_indicator())
                service.task = outer
                await asyncio.wait_for(clear_cancelling.wait(), timeout=1)
                stopper = asyncio.create_task(service.stop())
                stop_timed_out = False
                try:
                    await asyncio.wait_for(asyncio.shield(stopper), timeout=0.1)
                except TimeoutError:
                    stop_timed_out = True
                finally:
                    release_clear.set()
                    await asyncio.wait_for(stopper, timeout=1)
                self.assertFalse(stop_timed_out, "stop() did not reach api.close()")
                self.assertTrue(api.closed)
                self.assertTrue(outer.cancelled())
                self.assertFalse([
                    child for child in asyncio.all_tasks()
                    if child.get_name().startswith("praxis-matrix-typing")
                ])

    async def test_stop_closes_api_once_after_ordinary_child_cancellation(self):
        with tempfile.TemporaryDirectory() as root:
            class ClosingApi(FakeApi):
                def __init__(self):
                    super().__init__()
                    self.close_calls = 0

                async def close(self):
                    self.close_calls += 1

            api = ClosingApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)

            async def run_sync():
                await asyncio.Event().wait()

            child = asyncio.create_task(run_sync(), name="test-matrix-stop-ordinary")
            service.task = child
            await asyncio.wait_for(service.stop(), timeout=1)
            self.assertTrue(service.stopping)
            self.assertTrue(child.cancelled())
            self.assertEqual(api.close_calls, 1)
            self.assertFalse([
                task for task in asyncio.all_tasks()
                if task is child and not task.done()
            ])

    async def test_stop_preserves_external_cancellation_during_close_cleanup(self):
        with tempfile.TemporaryDirectory() as root:
            close_started = asyncio.Event()
            close_cleanup_finished = asyncio.Event()

            class ClosingApi(FakeApi):
                def __init__(self):
                    super().__init__()
                    self.close_calls = 0
                    self.close_cancellations = 0

                async def close(self):
                    self.close_calls += 1
                    close_started.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        self.close_cancellations += 1
                        await asyncio.sleep(0)
                        close_cleanup_finished.set()

            api = ClosingApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                stopper = asyncio.create_task(service.stop(), name="test-matrix-close-stopper")
                try:
                    await asyncio.wait_for(close_started.wait(), timeout=1)
                    stopper.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(stopper, timeout=1)
                finally:
                    if not stopper.done():
                        stopper.cancel()
                    try:
                        await asyncio.wait_for(stopper, timeout=1)
                    except asyncio.CancelledError:
                        pass
            self.assertEqual(api.close_calls, 1)
            self.assertEqual(api.close_cancellations, 1)
            self.assertTrue(close_cleanup_finished.is_set())
            self.assertTrue(stopper.cancelled())

    async def test_stop_close_cancellation_resistant_cleanup_is_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            release_close = asyncio.Event()
            close_finished = asyncio.Event()
            close_tasks = []

            class ClosingApi(FakeApi):
                async def close(self):
                    close_tasks.append(asyncio.current_task())
                    try:
                        await release_close.wait()
                    except asyncio.CancelledError:
                        try:
                            await release_close.wait()
                        except asyncio.CancelledError:
                            await asyncio.sleep(0)
                            close_finished.set()

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=ClosingApi())
            async def stop_and_check():
                await service.stop()
                self.assertEqual(len(close_tasks), 1)
                self.assertTrue(close_tasks[0].done(), "stop() returned before close settled")
                self.assertTrue(close_finished.is_set())

            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                try:
                    await asyncio.wait_for(stop_and_check(), timeout=1)
                finally:
                    release_close.set()
                    await asyncio.gather(*close_tasks, return_exceptions=True)

    async def test_stop_reports_close_failure_after_final_cancel(self):
        for cancel_stopper in (False, True):
            with self.subTest(cancel_stopper=cancel_stopper), tempfile.TemporaryDirectory() as root:
                release_close = asyncio.Event()
                close_started = asyncio.Event()
                close_tasks = []
                failure = RuntimeError("close failed while unwinding")

                class ClosingApi(FakeApi):
                    async def close(self):
                        close_tasks.append(asyncio.current_task())
                        close_started.set()
                        try:
                            await release_close.wait()
                        except asyncio.CancelledError:
                            try:
                                await release_close.wait()
                            except asyncio.CancelledError:
                                await asyncio.sleep(0)
                                raise failure

                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=ClosingApi())
                with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                    stopper = asyncio.create_task(service.stop())
                    try:
                        await asyncio.wait_for(close_started.wait(), timeout=1)
                        if cancel_stopper:
                            stopper.cancel()
                            with self.assertRaises(asyncio.CancelledError) as raised:
                                # Await the task directly: shield synthesizes a new
                                # CancelledError, which does not retain its cause.
                                await asyncio.wait_for(stopper, timeout=1)
                            self.assertIs(raised.exception.__cause__, failure)
                        else:
                            with self.assertRaisesRegex(RuntimeError, "close failed while unwinding"):
                                await asyncio.wait_for(asyncio.shield(stopper), timeout=1)
                        self.assertEqual(len(close_tasks), 1)
                        self.assertTrue(close_tasks[0].done())
                    finally:
                        release_close.set()
                        await asyncio.gather(stopper, *close_tasks, return_exceptions=True)

    async def test_stop_closes_only_after_sync_and_nested_typing_settle(self):
        with tempfile.TemporaryDirectory() as root:
            entered = asyncio.Event()
            release_typing = asyncio.Event()
            typing_tasks = []
            settled_at_close = []

            class BlockingTypingApi(FakeApi):
                async def set_typing(self, room_id, typing, timeout_ms=30_000):
                    typing_tasks.append(asyncio.current_task())
                    try:
                        await release_typing.wait()
                    finally:
                        await release_typing.wait()

                async def close(self):
                    settled_at_close.append((service.task.done(),
                                             [task.done() for task in typing_tasks]))

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=BlockingTypingApi())

            async def sync():
                async with service._typing_indicator():
                    entered.set()
                    await asyncio.Event().wait()

            # Several nested cancellations must settle before the one-second
            # deadline. Leave more than a Windows scheduler tick for each phase.
            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.08):
                service.task = asyncio.create_task(sync())
                try:
                    await asyncio.wait_for(entered.wait(), timeout=1)
                    await asyncio.wait_for(service.stop(), timeout=1)
                    self.assertEqual(settled_at_close, [(True, [True, True])])
                finally:
                    release_typing.set()
                    service.task.cancel()
                    await asyncio.gather(service.task, return_exceptions=True)
                    await asyncio.gather(*typing_tasks, return_exceptions=True)

    async def test_stop_errors_at_hard_bound_for_pending_cleanup(self):
        for phase in ("sync", "typing", "typing-clear", "close"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as root:
                entered = asyncio.Event()
                release = asyncio.Event()
                resistant_tasks = []
                close_calls = []

                async def resist_cancellation():
                    resistant_tasks.append(asyncio.current_task())
                    entered.set()
                    while not release.is_set():
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            continue

                class BlockingApi(FakeApi):
                    async def set_typing(self, room_id, typing, timeout_ms=30_000):
                        if phase == ("typing" if typing else "typing-clear"):
                            await resist_cancellation()

                    async def close(self):
                        close_calls.append(service.task is None or service.task.done())
                        if phase == "close":
                            await resist_cancellation()

                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=BlockingApi())

                async def sync():
                    if phase == "sync":
                        await resist_cancellation()
                    else:
                        async with service._typing_indicator():
                            if phase == "typing":
                                await release.wait()

                with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                    stopper = None
                    try:
                        if phase != "close":
                            service.task = asyncio.create_task(sync(), name="praxis-matrix-sync")
                            await asyncio.wait_for(entered.wait(), timeout=1)
                        stopper = asyncio.create_task(service.stop())
                        await asyncio.wait_for(entered.wait(), timeout=1)
                        with self.assertRaisesRegex(TimeoutError, f"praxis-matrix-{phase}"):
                            await asyncio.wait_for(asyncio.shield(stopper), timeout=1)
                        self.assertEqual(close_calls, [True] if phase == "close" else [])
                        self.assertEqual(len(resistant_tasks), 1)
                        self.assertFalse(resistant_tasks[0].done())
                    finally:
                        release.set()
                        tasks = set(resistant_tasks)
                        tasks.update(task for task in (service.task, stopper) if task is not None)
                        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_stop_preserves_external_cancellation_with_close_timeout(self):
        with tempfile.TemporaryDirectory() as root:
            entered = asyncio.Event()
            release = asyncio.Event()
            close_tasks = []

            class ClosingApi(FakeApi):
                async def close(self):
                    close_tasks.append(asyncio.current_task())
                    entered.set()
                    while not release.is_set():
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            continue

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=ClosingApi())
            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                stopper = asyncio.create_task(service.stop())
                try:
                    await asyncio.wait_for(entered.wait(), timeout=1)
                    stopper.cancel("stop caller cancelled")
                    with self.assertRaises(asyncio.CancelledError) as raised:
                        await asyncio.wait_for(stopper, timeout=1)
                    self.assertEqual(str(raised.exception), "stop caller cancelled")
                    self.assertIsInstance(raised.exception.__cause__, TimeoutError)
                    self.assertIn("praxis-matrix-close", str(raised.exception.__cause__))
                    self.assertFalse(close_tasks[0].done())
                finally:
                    release.set()
                    await asyncio.gather(stopper, *close_tasks, return_exceptions=True)

    async def test_stop_reports_aborted_close(self):
        with tempfile.TemporaryDirectory() as root:
            release = asyncio.Event()
            close_tasks = []

            class ClosingApi(FakeApi):
                async def close(self):
                    close_tasks.append(asyncio.current_task())
                    await release.wait()

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=ClosingApi())
            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                try:
                    with self.assertRaisesRegex(RuntimeError, "praxis-matrix-close.*was cancelled"):
                        await asyncio.wait_for(service.stop(), timeout=1)
                    self.assertTrue(close_tasks[0].cancelled())
                finally:
                    release.set()
                    await asyncio.gather(*close_tasks, return_exceptions=True)

    async def test_stop_preserves_external_cancellation_during_child_cleanup(self):
        with tempfile.TemporaryDirectory() as root:
            cleaning = asyncio.Event()
            release_child = asyncio.Event()

            class ClosingApi(FakeApi):
                def __init__(self):
                    super().__init__()
                    self.close_calls = 0

                async def close(self):
                    self.close_calls += 1

            api = ClosingApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)

            async def run_sync():
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cleaning.set()
                    await release_child.wait()
                    raise

            child = asyncio.create_task(run_sync(), name="test-matrix-stop-external-cancel")
            service.task = child
            stopper = asyncio.create_task(service.stop(), name="test-matrix-stopper")
            await asyncio.wait_for(cleaning.wait(), timeout=1)
            stopper.cancel()
            release_child.set()
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(stopper, timeout=1)
            finally:
                # Keep the red-before probe and assertion failures from leaking tasks.
                release_child.set()
                if not stopper.done():
                    stopper.cancel()
                try:
                    await asyncio.wait_for(stopper, timeout=1)
                except asyncio.CancelledError:
                    pass
            self.assertTrue(stopper.cancelled())
            self.assertTrue(child.cancelled())
            self.assertEqual(api.close_calls, 1)
            self.assertFalse([
                task for task in asyncio.all_tasks()
                if task in {child, stopper} and not task.done()
            ])

    async def test_repeated_outer_cancellation_during_bounded_drain_propagates(self):
        with tempfile.TemporaryDirectory() as root:
            clear_cancelling = asyncio.Event()
            release_clear = asyncio.Event()

            class BlockingClearApi(FakeApi):
                async def set_typing(self, room_id, typing, timeout_ms=30_000):
                    if not typing:
                        try:
                            await asyncio.Event().wait()
                        except asyncio.CancelledError:
                            clear_cancelling.set()
                            await release_clear.wait()
                            raise
                        return
                    await super().set_typing(room_id, typing, timeout_ms)

            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=BlockingClearApi())

            async def run_indicator():
                async with service._typing_indicator():
                    pass

            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                outer = asyncio.create_task(run_indicator())
                await asyncio.wait_for(clear_cancelling.wait(), timeout=1)
                outer.cancel()
                await asyncio.sleep(0)
                outer.cancel()
                try:
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(outer), timeout=0.1)
                finally:
                    release_clear.set()
                    try:
                        await asyncio.wait_for(outer, timeout=1)
                    except asyncio.CancelledError:
                        pass
                self.assertTrue(outer.cancelled())
                self.assertFalse([
                    child for child in asyncio.all_tasks()
                    if child.get_name().startswith("praxis-matrix-typing")
                ])

    async def test_read_receipt_marks_admitted_event_once_before_voice(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            observed = []

            def voice(*args, **kwargs):
                observed.append([dict(row) for row in api.read_receipts])
                return SimpleNamespace(failed=False)

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            self.assertTrue(service.store.claim(event()))
            await service._process(event())
            self.assertFalse(service.store.claim(event()))
            self.assertEqual(observed, [[{"room_id": ROOM, "event_id": "$in-1"}]])
            self.assertEqual(api.read_receipts, [{"room_id": ROOM, "event_id": "$in-1"}])
            self.assertGreater(service.store.inbound("$in-1")["read_receipt_at"], 0)

    @patch.object(agent, "_runs", new=lambda: reply_manager("call-receipt-failure", '$in-1'))
    async def test_read_receipt_failure_does_not_block_answer(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            api.read_receipt_failures = 1

            def voice(chat_id, conversation, **kwargs):
                kwargs["on_run"]("run-receipt-failure")
                with patch.object(agent, "current_tool_execution", return_value={
                        "run_id": "run-receipt-failure", "call_id": "call-receipt-failure"}):
                    service.reply_sync(chat_id, "ответ без отметки", "$in-1")
                return SimpleNamespace(failed=False)

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            service.loop = asyncio.get_running_loop()
            self.assertTrue(service.store.claim(event()))
            await service._process(event())
            self.assertEqual(len(api.sent), 1)
            self.assertEqual(service.store.inbound("$in-1")["status"], "done")
            self.assertEqual(service.store.inbound("$in-1")["read_receipt_at"], 0)

    @patch.object(agent, "_runs", new=lambda: reply_manager("call-1", '$in-1'))
    async def test_full_ingress_voice_reply_and_duplicate(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            calls = []

            def voice(chat_id, conversation, **kwargs):
                calls.append(conversation)
                kwargs["on_run"]("run-1")
                with patch.object(agent, "current_tool_execution", return_value={"run_id": "run-1", "call_id": "call-1"}):
                    receipt = service.reply_sync(chat_id, "Первое ау", "$in-1")
                self.assertIn("$event-1", receipt)
                return SimpleNamespace(failed=False)

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            service.loop = asyncio.get_running_loop()
            self.assertTrue(service.store.claim(event()))
            await service._process(event())
            await service._process(event())  # replay must not call voice again
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(api.sent), 1)
            self.assertEqual(service.store.inbound("$in-1")["status"], "done")
            self.assertEqual(service.store.history(), [
                {"role": "user", "content": "ау"},
                {"role": "assistant", "content": "Первое ау"},
            ])
            self.assertFalse(service.store.claim(event()))

    @patch.object(agent, "_runs", new=lambda: reply_manager("call-deferred", '$in-1'))
    async def test_deferred_voice_with_unsent_reply_stays_retryable(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            api.failures = 1
            calls = []

            def voice(chat_id, conversation, **kwargs):
                calls.append(conversation)
                kwargs["on_run"]("run-deferred")
                with patch.object(agent, "current_tool_execution", return_value={
                        "run_id": "run-deferred", "call_id": "call-deferred"}):
                    with self.assertRaises(agent.DurableSideEffectPending):
                        service.reply_sync(chat_id, "ответ, который ещё не ушёл", "$in-1")
                return SimpleNamespace(failed=False, deferred=True)

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            service.loop = asyncio.get_running_loop()
            self.assertTrue(service.store.claim(event()))
            await service._process(event())
            self.assertEqual(service.store.inbound("$in-1")["status"], "retry")
            self.assertEqual(len(calls), 1)

            # Recovery delivers the same transaction before any resume/re-authoring.
            await service._process(event(), recovery=True)
            rows = service.store.outbound_for_event("$in-1")
            self.assertEqual(service.store.inbound("$in-1")["status"], "done")
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["receipt"]["event_id"], "$event-2")
            self.assertEqual(api.sent[0]["txn_id"], api.sent[1]["txn_id"])

    async def test_terminal_prior_run_is_not_reauthored(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-old")
            calls = []
            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=FakeApi(),
                voice=lambda *a, **k: calls.append(a), store=store)
            manager = SimpleNamespace(manifest=lambda rid: {"status": "done"})
            with patch.object(agent, "_runs", return_value=manager):
                await service._process(event())
            self.assertEqual(calls, [])
            self.assertEqual(store.inbound("$in-1")["status"], "done")

    async def test_bound_run_resumes_without_fresh_voice(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-old")
            calls, resumes = [], []
            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=FakeApi(),
                voice=lambda *a, **k: calls.append(a), store=store)
            statuses = {"status": "running"}
            manager = SimpleNamespace(manifest=lambda rid: dict(statuses))
            def resume(rid):
                resumes.append(rid)
                statuses["status"] = "done"
                return {"run_status": "done"}
            with patch.object(agent, "_runs", return_value=manager), patch.object(agent, "resume_durable_run", side_effect=resume):
                await service._process(event())
            self.assertEqual(resumes, ["run-old"])
            self.assertEqual(calls, [])
            self.assertEqual(store.inbound("$in-1")["status"], "done")

    async def test_in_doubt_prior_run_blocks_before_resume_or_typing(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-old")
            api = FakeApi()
            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=api,
                voice=lambda *a, **k: self.fail("must not reauthor"), store=store)
            manager = SimpleNamespace(manifest=lambda rid: {"status": "in_doubt"})
            with patch.object(agent, "_runs", return_value=manager), \
                    patch.object(agent, "resume_durable_run") as resume:
                await service._process(event(), recovery=True)
            self.assertEqual(store.inbound("$in-1")["status"], "blocked")
            self.assertIn("explicit reconciliation", store.inbound("$in-1")["error"])
            self.assertEqual(store.retry_inbound(), [])
            self.assertEqual(api.typing, [])
            resume.assert_not_called()

    async def test_in_doubt_resume_result_blocks_instead_of_retrying(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-old")
            api = FakeApi()
            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=api,
                voice=lambda *a, **k: self.fail("must not reauthor"), store=store)
            manager = SimpleNamespace(manifest=lambda rid: {"status": "running"})
            resumed = {"plan_kind": "in_doubt", "status": "noop",
                       "reason": "uncertain non-transport effect requires explicit reconciliation"}
            with patch.object(agent, "_runs", return_value=manager), \
                    patch.object(agent, "resume_durable_run", return_value=resumed):
                await service._process(event(), recovery=True)
            self.assertEqual(store.inbound("$in-1")["status"], "blocked")
            self.assertIn("explicit reconciliation", store.inbound("$in-1")["error"])
            self.assertEqual(store.retry_inbound(), [])
            self.assertEqual(api.typing[-1]["typing"], False)
            # A replayed timeline event after a crash before cursor save must not
            # reopen the explicitly blocked ingress and resume it a second time.
            self.assertFalse(store.claim(event()))
            self.assertEqual(store.inbound("$in-1")["status"], "blocked")

    async def test_unbound_crash_recovers_unique_run_and_never_reauthors(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root) / "state")
            item = dict(event(), room_id=ROOM)
            store.claim(item)
            self.assertTrue(store.begin_voice(item, requires_run=True))
            manager = run_manager.RunManager(root)
            with patch.object(agent, "_runs", return_value=manager):
                unbound_run(root, manager, event("$in-10", "mentions $in-1"),
                            history=[{"role": "user", "content": "[Matrix · $in-1]\nау"}])
                unbound_run(root, manager, event(), room="!other:example.org")
                self.assertEqual(store._recover_run_id("$in-1"), "")
                rid = unbound_run(root, manager, item)
                self.assertTrue(store.claim(item))
                self.assertEqual(store.inbound("$in-1")["run_id"], rid)
                service = matrix_adapter.MatrixService(
                    config(root), mind=Mind(), api=FakeApi(),
                    voice=lambda *a, **k: self.fail("must not reauthor"), store=store)
                await service._process(event())
            self.assertEqual(store.inbound("$in-1")["status"], "done")

    async def test_duplicate_launch_blocks_recovery(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            item = dict(event(), room_id=ROOM)
            store.claim(item)
            self.assertTrue(store.begin_voice(item, requires_run=True))
            manager = run_manager.RunManager(root)
            with patch.object(agent, "_runs", return_value=manager):
                for _ in range(2):
                    unbound_run(root, manager, item)
                self.assertFalse(store.claim(item))
            self.assertEqual(store.inbound("$in-1")["status"], "blocked")

    async def test_unbound_crash_without_unique_evidence_blocks(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            self.assertTrue(store.begin_voice(event()))
            manager = SimpleNamespace(run_ids=lambda: [])
            with patch.object(agent, "_runs", return_value=manager):
                self.assertFalse(store.claim(event()))
            self.assertEqual(store.inbound("$in-1")["status"], "blocked")

    async def test_reply_token_is_refused_before_api_or_state(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-1")
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, store=store)
            service.loop = asyncio.get_running_loop()
            with patch.object(agent, "current_tool_execution", return_value={"run_id": "run-1", "call_id": "call-1"}):
                for kwargs in (
                        {"text": "prefix " + service.config.access_token + " suffix"},
                        {"text": "безопасный текст", "reply_to": service.config.access_token}):
                    with self.subTest(kwargs=kwargs):
                        result = service.reply_sync(CHAT, **kwargs)
                        self.assertIsInstance(result, agent.DirectSendRefusal)
            self.assertEqual(api.sent, [])
            self.assertNotIn(service.config.access_token, Path(root, "state.json").read_text())

    @server_dispatch
    async def test_crash_before_run_replays_B_once_and_replies_to_A(self):
        import mtproto_runner
        from test_reply_hand import _calls_reply, _lever, _says

        with (tempfile.TemporaryDirectory() as root,
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs,
              _lever(), patch.object(agent.llm, "configured", return_value=True),
              patch.dict(agent._TELETHON, reply=mtproto_runner._sync_reply)):
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            service.store.set_next_batch("old", room_id=ROOM)
            service.store.claim(event("$A", "first"))
            service.store.finish("$A")
            b = event("$B", "second")
            service.store.claim(b)
            with (patch.object(agent, "_create_durable_run", side_effect=asyncio.CancelledError),
                  patch.object(agent.llm, "chat") as chat, self.assertRaises(asyncio.CancelledError)):
                await service._process(b)
            chat.assert_not_called()
            self.assertEqual(runs.return_value.run_ids(), [])
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            await service.start()
            api.sync_payloads = [{"next_batch": token, "rooms": {"join": {
                ROOM: {"timeline": {"events": [b]}}}}} for token in ("new", "later")]
            from itertools import chain, repeat
            with (patch.object(agent.llm, "chat", side_effect=chain(
                    [_calls_reply("call-B", "answer", reply_to="$A")], repeat(_says("done")))),
                  patch.object(matrix_adapter, "_SERVICE", service)):
                with self.assertRaises(asyncio.CancelledError):
                    await service._sync_loop()
            row = service.store.inbound("$B")
            self.assertEqual(row["status"], "done", row)
            self.assertEqual(runs.return_value.run_ids(), [row["run_id"]])
            self.assertEqual([r["event_id"] for r in api.read_receipts], ["$B"])
            self.assertEqual([r["reply_to"] for r in api.sent], ["$A"])
            self.assertEqual(service.store.outbound_for_event("$B")[0]["source_event_id"], "$B")
            manager = runs.return_value
            run_id = row["run_id"]
            terminal = [e for e in manager.events(run_id, strict=True)
                        if e.get("kind") == "status_changed" and e.get("to_status") == "done"]
            self.assertEqual(len(terminal), 1)
            self.assertEqual((terminal[0].get("details") or {}).get("matrix_accepted_count"), 1)
            recap = (manager.path(run_id) / "RECAP.md").read_text(encoding="utf-8")
            self.assertIn("Replies accepted by Matrix: 1", recap)
            self.assertNotIn("State: `skipped`", recap)
            self.assertFalse(any(e.get("tool") == "telegram.deliver"
                                 for e in manager.events(run_id, strict=True)))

    @server_dispatch
    async def test_reply_then_silence_still_settles_accepted_matrix_reply(self):
        import mtproto_runner
        from test_reply_hand import _calls_reply, _calls_tool, _lever, _says

        with (tempfile.TemporaryDirectory() as root,
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs,
              _lever(), patch.object(agent.llm, "configured", return_value=True),
              patch.dict(agent._TELETHON, reply=mtproto_runner._sync_reply)):
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            service.store.set_next_batch("old", room_id=ROOM)
            service.store.claim(event("$A", "first"))
            service.store.finish("$A")
            b = event("$B", "second")
            service.store.claim(b)
            await service.start()
            api.sync_payloads = [{"next_batch": "new", "rooms": {"join": {
                ROOM: {"timeline": {"events": [b]}}}}}]
            from itertools import chain, repeat
            responses = chain([
                _calls_reply("call-B", "answer", reply_to="$A"),
                _calls_tool("call-silence", "stay_silent", {"reason": "больше добавить нечего"}),
                _says("Себе: ответ уже принят."),
            ], repeat(_says("done")))
            with (patch.object(agent.llm, "chat", side_effect=responses),
                  patch.object(matrix_adapter, "_SERVICE", service),
                  self.assertRaises(asyncio.CancelledError)):
                await service._sync_loop()
            row = service.store.inbound("$B")
            self.assertEqual(row["status"], "done", row)
            self.assertEqual([r["reply_to"] for r in api.sent], ["$A"])
            manager = runs.return_value
            run_id = row["run_id"]
            terminal = [e for e in manager.events(run_id, strict=True)
                        if e.get("kind") == "status_changed" and e.get("to_status") == "done"]
            self.assertEqual(len(terminal), 1)
            self.assertEqual((terminal[0].get("details") or {}).get("matrix_accepted_count"), 1)
            recap = (manager.path(run_id) / "RECAP.md").read_text(encoding="utf-8")
            self.assertIn("Replies accepted by Matrix: 1", recap)
            self.assertNotIn("State: `skipped`", recap)
            self.assertFalse(any(e.get("tool") == "telegram.deliver"
                                 for e in manager.events(run_id, strict=True)))

    async def test_paused_plan_holds_before_first_recovery_send(self):
        for startup in (True, False):
            with (self.subTest(startup=startup), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs,
                  patch.object(agent.run_resume, "plan_resume", return_value=SimpleNamespace(
                      kind="in_doubt", auto_resume=False)), patch.object(agent, "resume_durable_run") as resume):
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                rid = unbound_run(root, runs.return_value, event(), status="paused")
                store = service.store
                store.claim(event())
                store.bind_run("$in-1", rid)
                store.prepare_outbound(key=f"matrix-outbox:{rid}:tool:c", room_id=ROOM, text="held", reply_to="",
                                       run_id=rid, call_id="c", source_event_id="$in-1")
                saved = store.outbound(f"matrix-outbox:{rid}:tool:c")
                if startup:
                    await service.start()
                else:
                    await service._process(event(), recovery=True)
                self.assertEqual(store.inbound("$in-1")["held_run"], rid)
                self.assertEqual(store.outbound(f"matrix-outbox:{rid}:tool:c"), saved)
                self.assertFalse(api.sent)
                resume.assert_not_called()

    async def test_cancel_during_paused_plan_prevents_send(self):
        with tempfile.TemporaryDirectory() as root:
            manager = run_manager.RunManager(root)
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            with patch.object(agent, "_runs", return_value=manager):
                rid = unbound_run(root, manager, event(), status="paused")
            store = service.store
            store.claim(event())
            store.bind_run("$in-1", rid)
            store.prepare_outbound(key=f"matrix-outbox:{rid}:tool:c", room_id=ROOM, text="held", reply_to="",
                                   run_id=rid, call_id="c", source_event_id="$in-1")
            def stale_plan(*args, **kwargs):
                manager.request_cancel(rid, actor="owner")
                return SimpleNamespace(kind="resume", auto_resume=True)
            with (patch.object(agent, "_runs", return_value=manager),
                  patch.object(agent.run_resume, "plan_resume", side_effect=stale_plan) as plan):
                await service._deliver(f"matrix-outbox:{rid}:tool:c")
                plan.assert_called_once()
            self.assertFalse(api.sent)
            self.assertEqual(store.outbound(f"matrix-outbox:{rid}:tool:c")["status"], "cancelled")
            self.assertEqual(store.outbound(f"matrix-outbox:{rid}:tool:c")["attempts"], 0)

    @server_dispatch
    async def test_older_room_reply_survives_restart(self):
        await self._older_reply_restart(FakeApi())

    @server_dispatch
    async def test_older_reply_accepted_then_ack_lost(self):
        class IdempotentApi(FakeApi):
            accepted = {}

            async def send_text(self, room_id, txn_id, text, reply_to=""):
                self.sent.append(dict(room_id=room_id, txn_id=txn_id, text=text, reply_to=reply_to))
                key = room_id, txn_id
                if key not in self.accepted:
                    self.accepted[key] = f"$accepted-{len(self.accepted)}"
                    raise httpx.ReadTimeout("ack lost")
                return self.accepted[key]

        api = IdempotentApi()
        await self._older_reply_restart(api, lost_ack=True)
        self.assertEqual(list(api.accepted.values()), ["$accepted-0"])

    @server_dispatch
    async def test_invalid_ack_after_put_is_not_retried(self):
        class HttpSendApi(FakeApi):
            send_text = matrix_adapter.MatrixApi.send_text

        api = HttpSendApi()

        def handler(request):
            api.sent.append(request.method)
            return httpx.Response(200, json={"event_id": ["$invalid"]})

        async with httpx.AsyncClient(base_url="https://example.org",
                                     transport=httpx.MockTransport(handler)) as api._client:
            await self._older_reply_restart(api, lost_ack=True)
        self.assertEqual(api.sent, ["PUT"])

    @server_dispatch
    async def test_older_reply_held_until_explicit_resume(self):
        await self._older_reply_restart(FakeApi(), hold=True)

    @server_dispatch
    async def test_failed_release_after_claim_preserves_hold_until_new_grant(self):
        await self._older_reply_restart(FakeApi(), hold=True, fail_release=True)

    @server_dispatch
    async def test_missing_hold_cursor_requires_new_grant_after_restart(self):
        await self._older_reply_restart(FakeApi(), hold=True, missing_cursor=True)

    @server_dispatch
    async def test_older_reply_changed_session_after_lost_ack(self):
        class LostAck(FakeApi):
            async def send_text(self, room_id, txn_id, text, reply_to=""):
                self.sent.append((room_id, txn_id, reply_to))
                raise httpx.ReadTimeout("accepted but ack lost")

        await self._older_reply_restart(LostAck(), rotate=True)

    @server_dispatch
    async def test_legacy_paused_hold_requires_new_grant(self):
        await self._older_reply_restart(FakeApi(), hold=True, legacy=True)

    async def _older_reply_restart(self, api, *, hold=False, rotate=False, missing_cursor=False,
                                   legacy=False, lost_ack=False, fail_release=False):
        with (tempfile.TemporaryDirectory() as root,
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
            def start():
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api,
                    store=matrix_adapter.MatrixStore(Path(root)))
                service.loop = asyncio.get_running_loop()
                return service
            service = start()
            store = service.store
            payload = {"rooms": {"join": {ROOM: {"timeline": {"events": [
                event("$A", "first"), event("$B", "second")]}}}}}
            a, b = service._events(payload)
            store.claim(a)
            store.finish("$A")
            store.claim(b)
            import mtproto_runner
            from test_reply_hand import _calls_reply, _lever, _says

            seen = []
            def model(role, *, system, messages, tools=None, **kwargs):
                if seen:
                    return _says("done")
                first, current = messages[0]["content"], messages[-1]["content"]
                seen.append(([t["name"] for t in tools], first, "\n> second\n" in current))
                target = first.splitlines()[0].removeprefix("> [Matrix · ").removesuffix("]")
                return _calls_reply("call-B", "answer", reply_to=target)

            api.failures = 1
            with (_lever(), patch.object(agent.llm, "configured", return_value=True),
                  patch.object(agent.llm, "chat", side_effect=model),
                  patch.dict(agent._TELETHON, reply=mtproto_runner._sync_reply),
                  patch.object(matrix_adapter, "_SERVICE", service)):
                await service._process(b)
            self.assertTrue(seen)
            offered, first, saw_second = seen[0]
            self.assertIn("reply", offered)
            self.assertEqual(first, "> [Matrix · $A]\n> first")
            self.assertTrue(saw_second)
            uncertain = rotate or lost_ack
            self.assertEqual(store.inbound("$B")["status"], "blocked" if uncertain else "retry")
            self.assertEqual(len(api.sent), 1)
            if uncertain:
                txn = store.outbound_for_event("$B")[0]["txn_id"]
                store.set_next_batch("before", room_id=ROOM, anchor="$A")
                for token in ("after", "again"):
                    service = matrix_adapter.MatrixService(
                        (replace(config(root), access_token="new-test-session") if rotate else config(root)), mind=Mind(),
                        api=api, store=matrix_adapter.MatrixStore(Path(root)))
                    service.loop = asyncio.get_running_loop()
                    await service.start()
                    self.assertEqual(service.store.inbound("$B")["status"], "blocked")
                    api.sync_payloads = [{**payload, "next_batch": token}]
                    with (patch.object(agent, "resume_durable_run") as resume,
                          self.assertRaises(asyncio.CancelledError)):
                        await service._sync_loop()
                    resume.assert_not_called()
                    self.assertEqual(service.store.cursor_for_room(ROOM), token)
                    self.assertEqual(service.store.anchor_for_room(ROOM), "$B")
                    self.assertEqual(len(api.sent), 1)
                    row, = service.store.outbound_for_event("$B")
                    self.assertEqual((row["txn_id"], row["reply_to"]), (txn, "$A"))
                    self.assertEqual(row["attempts"], 1)
                    self.assertFalse(row["receipt"])
                    self.assertEqual(row["status"], "in_doubt")
                return
            service = start()
            if hold:
                manager = runs.return_value
                rid = store.inbound("$B")["run_id"]
                # A transport error does not prove rejection: use an actual
                # accepted receipt before testing execution authorization.
                await service.start()
                manager.authorize_resume(rid, actor="owner")  # predates the hold
                if legacy:
                    service.store.block("$B", "prior Matrix run requires explicit reconciliation before ingress can resume")
                    service = start()
                    await service.start()
                    self.assertEqual(service.store.inbound("$B")["held_run"], rid)
                elif missing_cursor:
                    with patch.object(manager, "manifest", side_effect=OSError):
                        service.store.block("$B", "held", held_run=rid)
                    self.assertNotIn("held_seq", service.store.inbound("$B"))
                    manager.authorize_resume(rid, actor="owner")  # still before discovery
                    service = start()
                    await service.start()  # bridge not yet published
                    service = start()  # boundary must survive another restart
                else:
                    service.store.block("$B", "held", held_run=rid)
                self.assertEqual(service.store.inbound("$B")["held_seq"], manager.manifest(rid)["event_seq"])
                service = start()
                with patch.object(matrix_adapter, "_SERVICE", service):
                    await service._reconcile_held()
                self.assertEqual(service.store.inbound("$B")["status"], "blocked")
                self.assertEqual(manager.manifest(rid)["status"], "paused")
                manager.authorize_resume(rid, actor="owner")
                with (_lever(), patch.object(agent.llm, "configured", return_value=True),
                      patch.object(agent.llm, "chat", side_effect=model),
                      patch.dict(agent._TELETHON, reply=mtproto_runner._sync_reply),
                      patch.object(matrix_adapter, "_SERVICE", service)):
                    if fail_release:
                        held = service.store.inbound("$B")
                        with (patch.object(service.store, "_save", side_effect=OSError) as save,
                              patch.object(agent.llm, "chat") as chat):
                            await service._resume_authorized_hold("$B", held)
                            save.assert_called_once()
                            chat.assert_not_called()
                        self.assertEqual(service.store.inbound("$B"), held)
                        self.assertEqual(start().store.inbound("$B"), held)
                        self.assertEqual(manager.manifest(rid)["status"], "paused")
                        manager.authorize_resume(rid, actor="owner")
                    await service.start()
                self.assertEqual(service.store.inbound("$B")["status"], "done")
            else:
                await service.start()  # crash after acceptance before durable reconciliation
            service = start()
            self.assertEqual(service.store.outbound_for_event("$A"), [])
            row, = service.store.outbound_for_event("$B")
            self.assertEqual(row["reply_to"], "$A")
            self.assertEqual(row["source_event_id"], "$B")
            self.assertIn(row["run_id"], runs.return_value.run_ids())
            self.assertEqual(row["run_id"], service.store.inbound("$B")["run_id"])
            with self.assertRaisesRegex(run_manager.RunConflict, "reply_to"):
                service.store.prepare_outbound(**{k: row[k] for k in (
                    "key", "room_id", "text", "run_id", "call_id", "source_event_id")}, reply_to="$B")
            with (_lever(), patch.object(agent.llm, "configured", return_value=True),
                  patch.object(agent.llm, "chat", side_effect=model),
                  patch.dict(agent._TELETHON, reply=mtproto_runner._sync_reply),
                  patch.object(matrix_adapter, "_SERVICE", service)):
                await service._process(b, recovery=True)
            self.assertEqual(runs.return_value.outstanding_tools(row["run_id"]), {})
            self.assertEqual(runs.return_value.manifest(row["run_id"])["status"], "done",
                             service.store.inbound("$B"))
            self.assertEqual(api.sent, [dict(room_id=ROOM, txn_id=row["txn_id"],
                                             text="answer", reply_to="$A")] * 2)
            self.assertEqual(service.store.inbound("$B")["status"], "done")
            self.assertIn("$A", service.store.history(room_id=ROOM)[0]["content"])
            results = [e for e in runs.return_value.events(row["run_id"], strict=True)
                       if e["kind"] == "tool_result" and e.get("call_id") == "call-B"]
            self.assertEqual(len(results), 1)
            self.assertEqual([r["content"] for r in service.store.history() if r["role"] == "assistant"],
                             ["answer"])
            terminal = [e for e in runs.return_value.events(row["run_id"], strict=True)
                        if e.get("kind") == "status_changed" and e.get("to_status") == "done"]
            self.assertEqual(len(terminal), 1)
            self.assertEqual((terminal[0].get("details") or {}).get("matrix_accepted_count"), 1)
            recap = (runs.return_value.path(row["run_id"]) / "RECAP.md").read_text(encoding="utf-8")
            self.assertIn("Replies accepted by Matrix: 1", recap)
            self.assertNotIn("State: `skipped`", recap)
            self.assertFalse(any(e.get("tool") == "telegram.deliver"
                                 for e in runs.return_value.events(row["run_id"], strict=True)))

    async def test_legacy_history_is_preserved_but_not_assigned_to_any_room(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "state.json")
            history = [{"role": "user", "content": "old"},
                       {"role": "assistant", "content": "old answer"}]
            legacy = {"sender": TIM, "body": "old", "status": "done"}
            path.write_text(json.dumps({"schema": matrix_adapter.STATE_SCHEMA,
                                        "history": history, "inbound": {"$old": legacy}}))
            store = matrix_adapter.MatrixStore(Path(root))
            self.assertEqual(store.history(room_id=ROOM), [])
            store.claim(dict(event("$A", "first"), room_id=ROOM))
            store.finish("$A")
            saved = json.loads(path.read_text())
            self.assertEqual(saved["history"][:2], history)
            self.assertEqual(saved["inbound"]["$old"], legacy)
            other = replace(config(root), room_id="!other:example.org")
            with patch.object(agent, "voice_turn_envelope") as voice:
                service = matrix_adapter.MatrixService(other, mind=Mind(), api=FakeApi())
                service._voice(event("$B"))
            self.assertEqual(voice.call_args.kwargs["history"], [])
            self.assertEqual(service.store.history(room_id=ROOM), [
                {"role": "user", "content": "[Matrix · $A]\nfirst"}])

    @patch.object(agent, "_runs", new=lambda: reply_manager("call-B", '$A'))
    async def test_replay_rechecks_both_senders_and_room(self):
        with tempfile.TemporaryDirectory() as root:
            other = "@other:example.org"
            cfg = replace(config(root), allowed_senders=frozenset({TIM, other}))
            api = FakeApi()
            service = matrix_adapter.MatrixService(cfg, mind=Mind(), api=api)
            store = service.store
            store.claim(dict(event("$A"), room_id=ROOM))
            store.finish("$A")
            store.claim(dict(event("$B", sender=other), room_id=ROOM))
            store.bind_run("$B", "run-B")
            store.prepare_outbound(key="matrix-outbox:run-B:tool:call-B", room_id=ROOM, text="answer", reply_to="$A",
                                   run_id="run-B", call_id="call-B", source_event_id="$B")
            api.failures = 1
            with self.assertRaises(agent.DurableSideEffectPending):
                await service._deliver("matrix-outbox:run-B:tool:call-B")
            for changed in (replace(cfg, room_id="!other:example.org"),
                            replace(cfg, allowed_senders=frozenset({other})),
                            replace(cfg, allowed_senders=frozenset({TIM}))):
                restarted = matrix_adapter.MatrixService(changed, mind=Mind(), api=api)
                await restarted.start()
                self.assertEqual(len(api.sent), 1)
                self.assertEqual(restarted.store.outbound("matrix-outbox:run-B:tool:call-B")["status"], "retry")

    @patch.object(agent, "_runs", new=lambda: reply_manager("2", None))
    async def test_unverified_old_target_and_null(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, store=store)
            service.loop = asyncio.get_running_loop()
            for item in (dict(event("$legacy"), room_id=""), dict(event("$foreign"), room_id="!else:example.org")):
                store.claim(item)
                store.finish(item["event_id"])
            store.claim(dict(event("$B"), room_id=ROOM))
            store.bind_run("$B", "run-B")
            for target in ("$processing", "$retry", "$blocked"):
                store.claim(dict(event(target), room_id=ROOM))
            store.finish("$retry", error="later")
            store.block("$blocked", "stopped")
            with patch.object(agent, "current_tool_execution", return_value={"run_id": "run-B", "call_id": "2"}):
                for target in ("$legacy", "$foreign", "$unknown", "$processing", "$retry", "$blocked"):
                    result = await asyncio.to_thread(service.reply_sync, CHAT, "no", target)
                    self.assertIsInstance(result, agent.DirectSendRefusal)
                self.assertFalse(store.outbound_for_event("$B"))
                await asyncio.to_thread(service.reply_sync, CHAT, "plain", None)
            self.assertEqual([item["reply_to"] for item in api.sent], [""])

    async def test_reply_target_must_be_known(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-1")
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, store=store)
            service.loop = asyncio.get_running_loop()
            with patch.object(agent, "current_tool_execution", return_value={"run_id": "run-1", "call_id": "call-1"}):
                for target in ("not-an-event", "$other-event"):
                    with self.subTest(target=target):
                        result = service.reply_sync(CHAT, "не отправлять", target)
                        self.assertIsInstance(result, agent.DirectSendRefusal)
            self.assertEqual(api.sent, [])
            self.assertEqual(store.outbound_for_event("$in-1"), [])

    async def test_start_service_requires_reply_hand(self):
        with tempfile.TemporaryDirectory() as root:
            env = {
                "PRAXIS_MATRIX_ENABLED": "1", "PRAXIS_MATRIX_HOMESERVER": "https://example.org",
                "PRAXIS_MATRIX_USER_ID": BOT, "PRAXIS_MATRIX_ACCESS_TOKEN": "secret-test-token",
                "PRAXIS_MATRIX_ROOM_ID": ROOM, "PRAXIS_MATRIX_ALLOWED_SENDERS": TIM,
                "PRAXIS_MATRIX_STATE_DIR": root,
            }
            with patch.dict(matrix_adapter.os.environ, env, clear=True), patch("work_loop.reply_hand_enabled", return_value=False):
                with self.assertRaises(RuntimeError):
                    await matrix_adapter.start_service(mind=Mind())
            self.assertIsNone(matrix_adapter._SERVICE)

    async def test_real_sync_retry_recovers_unbound_run(self):
        with tempfile.TemporaryDirectory() as root:
            manager = run_manager.RunManager(root)
            store = matrix_adapter.MatrixStore(Path(root) / "state")
            store.set_next_batch("cursor-1", room_id=ROOM)
            store.claim(dict(event(), room_id=ROOM))
            api = FakeApi()
            api.sync_payloads = [{"next_batch": "cursor-2"}, asyncio.CancelledError()]
            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=api,
                voice=lambda *a, **k: self.fail("retry must not reauthor"), store=store)
            with patch.object(agent, "_runs", return_value=manager):
                rid = unbound_run(root, manager, event())
                with self.assertRaises(asyncio.CancelledError):
                    await service._sync_loop()
            self.assertEqual(store.inbound("$in-1")["run_id"], rid)
            self.assertEqual(store.inbound("$in-1")["status"], "done")

    async def test_detached_tool_keeps_mind_until_put_and_refuses_late_context(self):
        import contextvars
        import threading
        from concurrent.futures import ThreadPoolExecutor

        with (tempfile.TemporaryDirectory() as root, ThreadPoolExecutor(1) as tools,
              patch.object(agent, "_runs") as runs,
              patch.object(agent, "current_tool_execution", return_value={"run_id": "rid", "call_id": "c"})):
            runs.return_value.iter_events.side_effect = reply_manager("c", None).iter_events
            runs.return_value.manifest.return_value = {"status": "running"}
            entered, release = asyncio.Event(), asyncio.Event()
            leave_voice = threading.Event()
            closed, contexts, replies = [], [], []

            class Api(FakeApi):
                async def send_text(self, *args):
                    entered.set()
                    await release.wait()
                    return await super().send_text(*args)

                async def close(self):
                    closed.append(release.is_set())

            def voice():
                contexts.append(contextvars.copy_context())
                replies.append(tools.submit(contextvars.copy_context().run, service.reply_sync, CHAT, "answer"))
                leave_voice.wait(5)  # simulate tool ceiling, not tool completion

            async def sync():
                async with service.mind:
                    await service._mind_worker(voice)

            service = matrix_adapter.MatrixService(config(root), mind=asyncio.Lock(), api=Api())
            service.loop = asyncio.get_running_loop()
            service.store.claim(event())
            service.store.bind_run("$in-1", "rid")
            service.task = asyncio.create_task(sync())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                worker, = service._workers
                leave_voice.set()
                await asyncio.wait_for(asyncio.shield(worker), 3)
                with patch.object(agent, "current_tool_execution", return_value={"run_id": "rid", "call_id": "late"}):
                    late = await asyncio.to_thread(contexts[0].run, service.reply_sync, CHAT, "late")
                self.assertIsInstance(late, agent.DirectSendRefusal)
                self.assertIsNone(service.store.outbound("matrix-outbox:rid:tool:late"))
                self.assertTrue(service.mind.locked())
                with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                    stop = asyncio.create_task(service.stop())
                    done, _ = await asyncio.wait({stop}, timeout=0.12)
                    self.assertFalse(done or closed)
                    self.assertTrue(service.mind.locked())
            finally:
                leave_voice.set()
                release.set()
            await stop
            self.assertIn("$event-1", replies[0].result(timeout=2))
            self.assertEqual(closed, [True])
            self.assertFalse(service.mind.locked())

    async def test_no_attempt_without_exact_durable_call(self):
        with (tempfile.TemporaryDirectory() as root,
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
            manager = runs.return_value
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi())
            store = service.store
            store.claim(event())
            rid = unbound_run(root, manager, event(), status="running")
            store.bind_run("$in-1", rid)
            key = f"matrix-outbox:{rid}:tool:c"
            saved = store.prepare_outbound(key=key, room_id=ROOM, text="answer", reply_to="",
                                           run_id=rid, call_id="c", source_event_id="$in-1")
            with self.assertRaises(agent.DurableSideEffectPending):
                await service._deliver(key)
            manager.start_tool(rid, "other", "reply", {"text": "answer"}, side_effect=True,
                               idempotency_key=f"matrix-outbox:{rid}:tool:other")
            await service.start()
            self.assertFalse(service.api.sent)
            self.assertEqual(matrix_adapter.MatrixStore(Path(root)).outbound(key), saved)
            manager.start_tool(rid, "c", "reply", {"text": "answer", "reply_to": None},
                               side_effect=True, idempotency_key=key)
            await service._deliver(key)
            self.assertEqual(service.api.sent[0]["txn_id"], saved["txn_id"])

    async def test_partial_start_closes_api_and_preserves_failure(self):
        from unittest.mock import AsyncMock

        for failure in (ValueError("policy"), asyncio.CancelledError()):
            with (self.subTest(failure=failure), tempfile.TemporaryDirectory() as root,
                  patch.object(matrix_adapter.MatrixConfig, "from_env", return_value=config(root)),
                  patch("work_loop.reply_hand_enabled", return_value=True),
                  patch.object(matrix_adapter, "_SERVICE", None),
                  patch.object(matrix_adapter, "MatrixApi", return_value=AsyncMock()) as api):
                api.return_value.room_state.side_effect = failure
                api.return_value.close.side_effect = RuntimeError("cleanup")
                with self.assertRaises(type(failure)) as caught:
                    await matrix_adapter.start_service(mind=Mind())
                self.assertIs(caught.exception, failure)
                api.return_value.close.assert_awaited_once_with()
                self.assertIsNone(matrix_adapter._SERVICE)

    @server_lifecycle
    async def test_runner_cleans_up_on_matrix_bootstrap_failure(self):
        from contextlib import ExitStack
        from unittest.mock import AsyncMock
        import mtproto_runner as runner

        for stage in ("start", "resume", "sync"):
            with self.subTest(stage=stage), ExitStack() as stack:
                matrix, stt = AsyncMock(), AsyncMock()
                failure = asyncio.CancelledError() if stage == "resume" else RuntimeError(stage)
                stack.enter_context(patch.multiple(runner, API_ID=1, API_HASH="test", client=AsyncMock(),
                    _ONE_MIND=Mind(), _LOOP=None, _GROUP_WAKE_RECOVERY_DONE=None, _self_id=None))
                stack.enter_context(patch.dict(agent._TELETHON))
                for name in ("step_control.start", "goals.decommission_legacy", "media_audio.get_default_backend",
                             "agent._runs", "agent.recover_durable_state", "mtproto_runner.focus_interrupt.publish_peer",
                             "mtproto_runner.bufstore.meta_load"):
                    stack.enter_context(patch(name))
                stack.enter_context(patch.object(runner.bufstore, "load_all", return_value={}))
                for name in ("_wait_panic_release", "_start_dialog_warmup", "_install_telegram_dispatcher",
                             "_membership_reconcile_once", "_direct_outbox_once", "_media_cleanup_once", "_text_outbox_once"):
                    stack.enter_context(patch.object(runner, name))
                stack.enter_context(patch.object(asyncio, "create_task", side_effect=lambda coro: coro.close()))
                stack.enter_context(patch.object(runner, "_start_shared_stt", return_value=stt))
                start = stack.enter_context(patch.object(matrix_adapter, "start_service", return_value=matrix))
                resume = stack.enter_context(patch.object(runner, "_mind_worker", return_value=[]))
                {"start": start, "resume": resume, "sync": matrix.start_sync}[stage].side_effect = failure
                stt.stop.side_effect = TimeoutError("cleanup")
                with self.assertRaises(type(failure)) as caught:
                    await runner.main()
                self.assertIs(caught.exception, failure)
                self.assertEqual(matrix.stop.await_count, int(stage != "start"))
                stt.stop.assert_awaited_once_with()

    @server_lifecycle
    async def test_matrix_stop_failure_still_stops_probe_and_stt(self):
        import mtproto_runner
        from unittest.mock import AsyncMock, Mock

        matrix, probe, stt = AsyncMock(), Mock(), AsyncMock()
        matrix.stop.side_effect = TimeoutError("Matrix cleanup")
        with self.assertRaisesRegex(TimeoutError, "Matrix cleanup"):
            await mtproto_runner._stop_runner_services(matrix, probe, stt)
        probe.stop.assert_called_once_with()
        stt.stop.assert_awaited_once_with()

    async def test_replay_rejects_valid_target_swapped_during_policy_after_tool_result(self):
        with (tempfile.TemporaryDirectory() as root,
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
            manager = runs.return_value
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event("$A"))
            store.finish("$A")
            store.claim(event("$B"))
            rid = unbound_run(root, manager, event("$B"), status="running")
            store.bind_run("$B", rid)
            key = f"matrix-outbox:{rid}:tool:c"
            manager.start_tool(rid, "c", "reply", {"text": "answer", "reply_to": "$A"},
                               side_effect=True, idempotency_key=f"telegram-outbox:{rid}:tool:c")
            manager.store_result(rid, "deferred", call_id="c", name="reply", idempotent=True)
            manager.transition(rid, "done")
            store.prepare_outbound(key=key, room_id=ROOM, text="answer", reply_to="$A",
                                   run_id=rid, call_id="c", source_event_id="$B")
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi())

            async def swap():
                service.store._state["outbound"][key]["reply_to"] = "$B"
                service.store._save()

            with patch.object(service, "validate_room_policy", side_effect=swap):
                with self.assertRaisesRegex(ValueError, "durable reply"):
                    await service._deliver(key)
            await matrix_adapter.MatrixService(config(root), mind=Mind(), api=service.api).start()
            self.assertFalse(service.api.sent)
            self.assertEqual(matrix_adapter.MatrixStore(Path(root)).outbound(key)["attempts"], 0)

    async def test_repeat_cancel_keeps_mind_and_api_until_thread_reply_settles(self):
        with tempfile.TemporaryDirectory() as root, patch.object(agent, "_runs") as runs:
            runs.return_value.iter_events.side_effect = reply_manager("c", None).iter_events
            runs.return_value.manifest.return_value = {"status": "running"}
            entered, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
            mind = asyncio.Lock()

            class Api(FakeApi):
                async def send_text(self, *args):
                    entered.set()
                    await release.wait()
                    return await super().send_text(*args)

                async def close(self):
                    closed.set()

            def voice(*args, **kwargs):
                kwargs["on_run"]("rid")
                with patch.object(agent, "current_tool_execution", return_value={"run_id": "rid", "call_id": "c"}):
                    service.reply_sync(CHAT, "answer")

            service = matrix_adapter.MatrixService(config(root), mind=mind, api=Api(), voice=voice)
            service.loop = asyncio.get_running_loop()
            service.store.claim(event())
            service.task = task = asyncio.create_task(service._process(event()))
            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.01):
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    stop = asyncio.create_task(service.stop())
                    for _ in range(2):
                        task.cancel()
                        await asyncio.sleep(0)
                        self.assertTrue(mind.locked())
                        self.assertFalse(closed.is_set())
                    done, _ = await asyncio.wait({stop}, timeout=0.12)
                    self.assertFalse(done)
                finally:
                    release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await stop
            self.assertFalse(mind.locked())
            self.assertTrue(closed.is_set())
            self.assertEqual(len(service.api.sent), 1)

    async def test_resume_can_reply_without_event_loop_deadlock(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-old")
            api = FakeApi()
            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=api,
                voice=lambda *a, **k: self.fail("must resume, not reauthor"), store=store)
            service.loop = asyncio.get_running_loop()
            statuses = {"status": "running"}
            manager = reply_manager("call-resume", "$in-1")
            manager.manifest = lambda rid: dict(statuses)
            receipts = []
            def resume(rid):
                with patch.object(agent, "current_tool_execution", return_value={"run_id": rid, "call_id": "call-resume"}):
                    receipts.append(service.reply_sync(CHAT, "ответ после рестарта", "$in-1"))
                statuses["status"] = "done"
                return {"run_status": "done"}
            with patch.object(agent, "_runs", return_value=manager), patch.object(agent, "resume_durable_run", side_effect=resume):
                await asyncio.wait_for(service._process(event(), recovery=True), timeout=3)
            self.assertEqual(len(api.sent), 1)
            self.assertIn("$event-1", receipts[0])
            self.assertEqual(store.inbound("$in-1")["status"], "done")

    @patch.object(agent, "_runs", new=lambda: reply_manager("call-1", '$in-1'))
    async def test_restart_retries_same_transaction_before_voice(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-1")
            original = store.prepare_outbound(key="matrix-outbox:run-1:tool:call-1", room_id=ROOM, text="не дублируй", reply_to="$in-1",
                                               run_id="run-1", call_id="call-1", source_event_id="$in-1")
            calls = []

            def voice(*args, **kwargs):
                calls.append(args)
                return SimpleNamespace(failed=False)

            api = FakeApi()
            restarted = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            await restarted._process(event())
            self.assertEqual(calls, [])
            self.assertEqual(api.sent[0]["txn_id"], original["txn_id"])
            self.assertEqual(restarted.store.inbound("$in-1")["status"], "done")

    @patch.object(agent, "_runs", new=lambda: reply_manager("call-1", None))
    async def test_network_retry_keeps_transaction_id(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-1")
            row = store.prepare_outbound(key="matrix-outbox:run-1:tool:call-1", room_id=ROOM, text="один раз", reply_to="",
                                          run_id="run-1", call_id="call-1", source_event_id="$in-1")
            api = FakeApi()
            api.failures = 1
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            with self.assertRaises(agent.DurableSideEffectPending):
                await service._deliver("matrix-outbox:run-1:tool:call-1")
            await service._deliver("matrix-outbox:run-1:tool:call-1")
            self.assertEqual([item["txn_id"] for item in api.sent], [row["txn_id"], row["txn_id"]])
            self.assertEqual(service.store.outbound("matrix-outbox:run-1:tool:call-1")["status"], "accepted")

    async def test_cancel_with_outstanding_tool_settles_without_first_send(self):
        with (tempfile.TemporaryDirectory() as root,
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
            manager = runs.return_value
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            rid = unbound_run(root, manager, event(), status="running")
            store.bind_run("$in-1", rid)
            manager.start_tool(rid, "c", "reply", {"text": "held"}, side_effect=True,
                               idempotency_key=f"telegram-outbox:{rid}:tool:c")
            store.prepare_outbound(key=f"matrix-outbox:{rid}:tool:c", room_id=ROOM, text="held",
                                   reply_to="", run_id=rid, call_id="c", source_event_id="$in-1")
            manager.request_cancel(rid, actor="operator", reason="stop")
            self.assertEqual(manager.manifest(rid)["status"], "paused")
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            await service.start()
            agent.resume_durable_runs()
            await service._process(event(), recovery=True)
            self.assertFalse(api.sent)
            self.assertEqual(manager.manifest(rid)["status"], "cancelled")
            self.assertEqual(manager.outstanding_tools(rid), {})
            self.assertEqual(service.store.inbound("$in-1")["status"], "done")

    async def test_cancel_held_without_network(self):
        for outcome in ("pending", "429", "unknown"):
            with (self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
                manager = runs.return_value
                store = matrix_adapter.MatrixStore(Path(root))
                store.claim(event())
                rid = unbound_run(root, manager, event(), status="running")
                store.bind_run("$in-1", rid)
                key = f"matrix-outbox:{rid}:tool:c"
                manager.start_tool(rid, "c", "reply", {"text": "held"}, side_effect=True, idempotency_key=key)
                store.prepare_outbound(key=key, room_id=ROOM, text="held", reply_to="",
                                       run_id=rid, call_id="c", source_event_id="$in-1")
                if outcome != "pending":
                    for attempt in (1, 2):
                        store.mark_attempt(key)
                        store.mark_attempt(key, "HTTP 429", rejected_attempt=attempt)
                if outcome == "unknown":
                    store.mark_attempt(key)
                store.block("$in-1", "held", held_run=rid)
                manager.request_cancel(rid, actor="operator", reason="stop")
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi())
                with patch.object(service, "validate_room_policy") as policy:
                    await service._reconcile_held()
                    policy.assert_not_called()
                self.assertFalse(service.api.sent)
                uncertain = outcome == "unknown"
                self.assertEqual(service.store.inbound("$in-1")["status"], "blocked" if uncertain else "done")
                self.assertEqual(service.store.outbound(key)["status"], "in_doubt" if uncertain else "cancelled")
                self.assertEqual(bool(manager.outstanding_tools(rid)), uncertain)
                self.assertEqual(manager.manifest(rid)["status"], "paused" if uncertain else "cancelled")

    async def test_migrated_bounded_history_exhaustion(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            calls = []
            async def messages(room, start, stop):
                calls.append((room, start, stop))
                return {"start": start, "chunk": [dict(event("$bad"), content=None), event("$gap")]}
            api.messages = messages
            cfg = replace(config(root), legacy_cursor_room_id=ROOM)
            service = matrix_adapter.MatrixService(cfg, mind=Mind(), api=api, voice=lambda *a, **k: None)
            service.store.set_next_batch("old")
            api.sync_payloads = [{"next_batch": "new", "rooms": {"join": {
                ROOM: {"timeline": {"events": [event()], "limited": True, "prev_batch": "page"}}}}}]
            with self.assertRaises(asyncio.CancelledError):
                await service._sync_loop()
            self.assertEqual(calls, [(ROOM, "page", "old")])
            self.assertEqual(service.store.cursor_for_room(ROOM), "new")
            self.assertEqual([r["event_id"] for r in api.read_receipts], ["$gap", "$in-1"])
            for page in ({"start": "wrong", "chunk": []}, {"start": "page"},
                         {"start": "page", "chunk": [None]}, {"start": "page", "chunk": [{}]},
                         {"start": "page", "chunk": [event("bad")]},
                         {"start": "page", "chunk": [dict(event(), room_id="!foreign:example.org")]}):
                for anchor in ("", "$prior"):
                    with patch.object(api, "messages", return_value=page), self.assertRaises(ValueError):
                        await service._gap("page", "old", anchor)

    async def test_pre_voice_crash_replays_once(self):
        for point in ("claim", "receipt", "typing", "voice"):
            with (self.subTest(point=point), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs", return_value=run_manager.RunManager(root))):
                api = FakeApi()
                calls = []
                def voice(*args, **kw):
                    calls.append(kw["current_text"])
                    if point == "voice":
                        raise asyncio.CancelledError
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
                service.store.set_next_batch("old", room_id=ROOM)
                service.store.claim(event())
                if point == "receipt":
                    with patch.object(api, "send_read_receipt", side_effect=asyncio.CancelledError), self.assertRaises(asyncio.CancelledError):
                        await service._process(event())
                elif point == "typing":
                    with patch.object(Mind, "__aenter__", side_effect=asyncio.CancelledError), self.assertRaises(asyncio.CancelledError):
                        await service._process(event())
                    self.assertTrue(api.typing)
                elif point == "voice":
                    with self.assertRaises(asyncio.CancelledError):
                        await service._process(event())
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
                api.sync_payloads = [{"next_batch": "new", "rooms": {"join": {
                    ROOM: {"timeline": {"events": [event()]}}}}}]
                with self.assertRaises(asyncio.CancelledError):
                    await service._sync_loop()
                self.assertEqual(calls, ["ау"])
                self.assertEqual(service.store.inbound("$in-1")["status"], "blocked" if point == "voice" else "done")

    async def test_paused_accepted_chains(self):
        for order, block_first in (("AB", False), ("BA", False), ("ACB", False), ("CBA", False),
                                   ("AB", True), ("BA", True)):
            with (self.subTest(order=order, block_first=block_first), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
                manager = runs.return_value
                store = matrix_adapter.MatrixStore(Path(root))
                store.set_next_batch("old", room_id=ROOM)
                ids = []
                target = ""
                for letter in order:
                    eid = "$" + letter
                    store.claim(event(eid))
                    rid = unbound_run(root, manager, event(eid), status="running")
                    ids.append(rid)
                    store.bind_run(eid, rid)
                    key = f"matrix-outbox:{rid}:tool:c"
                    manager.start_tool(rid, "c", "reply", {"text": letter, "reply_to": target},
                                       side_effect=True, idempotency_key=key)
                    store.prepare_outbound(key=key, room_id=ROOM, text=letter, reply_to=target,
                                           run_id=rid, call_id="c", source_event_id=eid)
                    store.accept(key, "$accepted" + letter)
                    store.finish(eid)
                    manager.transition(rid, "paused")
                    target = eid
                def resume(run_id):
                    self.assertFalse(manager.outstanding_tools(run_id))
                    manager.resume(run_id, actor="test")
                    manager.transition(run_id, "failed" if block_first and run_id == ids[0] else "done")
                api = FakeApi()
                with patch.object(agent, "resume_durable_run", side_effect=resume) as resumed:
                    for token in ("new", "later"):
                        service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                        await service.start()
                        if token == "new":
                            self.assertFalse(service._target_allowed(target, "$" + order[0]))
                        api.sync_payloads = [{"next_batch": token}]
                        with self.assertRaises(asyncio.CancelledError):
                            await service._sync_loop()
                        self.assertCountEqual([c.args[0] for c in resumed.call_args_list], ids)
                        if block_first:
                            self.assertEqual(service.store.inbound("$" + order[0])["status"], "blocked")
                            self.assertFalse(service._target_allowed(target, "$" + order[0]))
                            self.assertEqual(service.store.inbound(target)["status"], "done")
                self.assertFalse(api.sent)
                self.assertEqual(service.store.history(), store.history())

    async def test_cancel_reply_to_reopened_target(self):
        # The persisted map sorts event IDs. Exercise both recovery orders.
        for target, source in (("$A", "$B"), ("$B", "$A")):
            for suppressed, attempted in ((False, False), (True, False), (True, True)):
                with (self.subTest(target=target, suppressed=suppressed, attempted=attempted), tempfile.TemporaryDirectory() as root,
                      patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
                    manager = runs.return_value
                    store = matrix_adapter.MatrixStore(Path(root))
                    store.set_next_batch("old", room_id=ROOM)
                    store.claim(event(target))
                    earlier = unbound_run(root, manager, event(target), status="paused")
                    store.bind_run(target, earlier)
                    store.finish(target)
                    store.claim(event(source))
                    rid = unbound_run(root, manager, event(source), status="running")
                    store.bind_run(source, rid)
                    key = f"matrix-outbox:{rid}:tool:c"
                    manager.start_tool(rid, "c", "reply", {"text": "held", "reply_to": target},
                                       side_effect=True, idempotency_key=key)
                    store.prepare_outbound(key=key, room_id=ROOM, text="held", reply_to=target,
                                           run_id=rid, call_id="c", source_event_id=source)
                    txn = store.outbound(key)["txn_id"]
                    if attempted:
                        store.mark_attempt(key)
                    manager.request_cancel(rid, actor="operator", reason="stop")
                    if suppressed:
                        store.suppress_cancelled(key)
                        store.finish(source)

                    def resume(run_id):
                        self.assertEqual(run_id, earlier)
                        manager.resume(run_id, actor="test")
                        manager.transition(run_id, "failed")

                    api = FakeApi()
                    with patch.object(agent, "resume_durable_run", side_effect=resume):
                        for token in ("new", "later"):
                            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                            await service.start()
                            api.sync_payloads = [{"next_batch": token}]
                            with self.assertRaises(asyncio.CancelledError):
                                await service._sync_loop()
                            self.assertFalse(api.sent)
                            self.assertEqual(service.store.inbound(target)["status"], "blocked")
                            self.assertEqual(service.store.outbound(key)["txn_id"], txn)
                            if attempted:
                                self.assertEqual(service.store.outbound(key)["status"], "in_doubt")
                                self.assertEqual(service.store.inbound(source)["status"], "blocked")
                                self.assertTrue(manager.outstanding_tools(rid))
                                continue
                            self.assertEqual(service.store.outbound(key)["status"], "cancelled")
                            self.assertEqual(manager.manifest(rid)["status"], "cancelled")
                            self.assertFalse(manager.outstanding_tools(rid))
                            self.assertEqual(service.store.inbound(source)["status"], "done")

    async def test_start_checks_transaction_identity_before_and_after_policy(self):
        for field in ("key", "run_id", "call_id", "txn_id"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as root, patch.object(agent, "_runs") as runs:
                runs.return_value.manifest.return_value = {"status": "done"}
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi())
                store = service.store
                store.claim(event())
                store.bind_run("$in-1", "rid")
                key = "matrix-outbox:rid:tool:c"
                store.prepare_outbound(key=key, room_id=ROOM, text="answer", reply_to="",
                                       run_id="rid", call_id="c", source_event_id="$in-1")
                async def change_identity():
                    if policy.await_count == 2:
                        store._state["outbound"][key][field] = "wrong"
                        store._save()
                with (patch.object(service, "validate_room_policy", side_effect=change_identity) as policy,
                      patch.object(store, "mark_attempt", wraps=store.mark_attempt) as attempt):
                    await service.start()
                    self.assertEqual(policy.await_count, 2)
                    await service.start()
                    attempt.assert_not_called()
                self.assertEqual(store.outbound(key)["attempts"], 0)
                self.assertFalse(service.api.sent)

    async def test_start_skips_pending_with_invalid_old_target(self):
        with tempfile.TemporaryDirectory() as root, patch.object(agent, "_runs") as runs:
            runs.return_value.manifest.return_value = {"status": "done"}
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event("$"))
            store.finish("$")
            store.claim(event("$B"))
            store.bind_run("$B", "run-B")
            store.prepare_outbound(key="matrix-outbox:run-B:tool:c", room_id=ROOM, text="answer", reply_to="$",
                                   run_id="run-B", call_id="c", source_event_id="$B")
            api = FakeApi()
            await matrix_adapter.MatrixService(config(root), mind=Mind(), api=api).start()
            self.assertFalse(api.sent)
            row = matrix_adapter.MatrixStore(Path(root)).outbound("matrix-outbox:run-B:tool:c")
            self.assertEqual(row["attempts"], 0)
            self.assertEqual(row["status"], "pending")

    async def test_start_skips_pending_with_invalid_source(self):
        await self._check_isolated_start_replay("$bad id", bad_receipt=False)

    async def test_start_skips_retry_with_invalid_sibling_receipt(self):
        await self._check_isolated_start_replay("$B", bad_receipt=True)

    async def _check_isolated_start_replay(self, source, *, bad_receipt):
        with tempfile.TemporaryDirectory() as root, patch.object(agent, "_runs") as runs:
            runs.return_value.iter_events.side_effect = reply_manager("c", None).iter_events
            runs.return_value.manifest.return_value = {"status": "done"}
            store = matrix_adapter.MatrixStore(Path(root))
            for eid, key in ((source, "blocked"), ("$other", "allowed")):
                store.claim(event(eid))
                store.bind_run(eid, key)
                store.prepare_outbound(key=f"matrix-outbox:{key}:tool:c", room_id=ROOM, text=key, reply_to="",
                                       run_id=key, call_id="c", source_event_id=eid)
            if bad_receipt:
                store.mark_attempt("matrix-outbox:blocked:tool:c", "not sent")
                store.prepare_outbound(key="matrix-outbox:blocked:tool:first", room_id=ROOM, text="earlier", reply_to=source,
                                       run_id="blocked", call_id="first", source_event_id=source)
                store.accept("matrix-outbox:blocked:tool:first", "$ack")
                store._state["outbound"]["matrix-outbox:blocked:tool:first"]["receipt"]["event_id"] = "bad id"
                store._save()
            saved = store.outbound_for_event(source)
            api = FakeApi()
            await matrix_adapter.MatrixService(config(root), mind=Mind(), api=api).start()
            self.assertEqual([item["text"] for item in api.sent], ["allowed"])
            reloaded = matrix_adapter.MatrixStore(Path(root))
            self.assertEqual(reloaded.outbound_for_event(source), saved)
            self.assertEqual(reloaded.outbound("matrix-outbox:allowed:tool:c")["status"], "accepted")

    async def test_old_invalid_accepted_receipt_requires_reconciliation(self):
        for bad in (1, ["$ack"], "ack", "$", "$bad id", None):
            with (self.subTest(bad=bad), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
                manager = runs.return_value
                store = matrix_adapter.MatrixStore(Path(root))
                store.claim(event("$A"))
                store.finish("$A")
                store.claim(event("$B"))
                rid = unbound_run(root, manager, event("$B"), status="running")
                store.bind_run("$B", rid)
                key = f"matrix-outbox:{rid}:tool:c"
                manager.start_tool(rid, "c", "reply", {"text": "answer", "reply_to": "$A"},
                                   side_effect=True, idempotency_key=key)
                store.prepare_outbound(key=key, room_id=ROOM, text="answer", reply_to="$A",
                                       run_id=rid, call_id="c", source_event_id="$B")
                store.accept(key, "$ack")
                store._state["outbound"][key]["receipt"]["event_id"] = bad
                store._save()
                saved = store.outbound(key)
                manager.transition(rid, "paused")
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                await service.start()
                with (patch.object(agent, "current_tool_execution", return_value={"run_id": rid, "call_id": "c"}),
                      self.assertRaises(agent.DurableSideEffectPending)):
                    await asyncio.to_thread(service.reply_sync, CHAT, "answer", "$A")
                with self.assertRaisesRegex(ValueError, "reconciliation"):
                    service._settle_replies(rid, service.store.outbound_for_event("$B"))
                with self.assertRaises(RuntimeError):
                    service._complete_receipted("$B")
                with patch.object(agent, "resume_durable_run") as resume:
                    await service._process(event("$B"), recovery=True)
                    resume.assert_not_called()
                self.assertIn("c", manager.outstanding_tools(rid))
                self.assertEqual(service.store.inbound("$B")["status"], "blocked")
                self.assertEqual(matrix_adapter.MatrixStore(Path(root)).outbound(key), saved)
                self.assertFalse(api.sent)

    async def test_old_processing_invalid_id_never_starts_voice(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event("$bad id"))
            saved = store.inbound("$bad id")
            api = FakeApi()
            with patch.object(agent, "voice_turn_envelope") as voice:
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
                await service.start()
                for item in service.store.retry_inbound():
                    await service._process(item, recovery=True)
                voice.assert_not_called()
            self.assertEqual(service.store.inbound("$bad id"), saved)
            self.assertFalse(api.read_receipts or api.typing or api.sent)

    async def test_done_paused_receipt_resumes_once(self):
        for room in ("", ROOM):
            with (self.subTest(room=room), tempfile.TemporaryDirectory() as root,
                  patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
                manager = runs.return_value
                store = matrix_adapter.MatrixStore(Path(root))
                store.set_next_batch("old", room_id=ROOM)
                store.claim(event("$A"))
                store.finish("$A")
                store.claim(dict(event("$B"), room_id=room))
                rid = unbound_run(root, manager, event("$B"), status="running")
                store.bind_run("$B", rid)
                manager.start_tool(rid, "c", "reply", {"text": "answer", "reply_to": "$A"},
                                   side_effect=True, idempotency_key=f"telegram-outbox:{rid}:tool:c")
                key = f"matrix-outbox:{rid}:tool:c"
                store.prepare_outbound(key=key, room_id=ROOM, text="answer", reply_to="$A",
                                       run_id=rid, call_id="c", source_event_id="$B")
                accepted = store.accept(key, "$accepted")
                store.finish("$B")
                manager.transition(rid, "paused")
                api = FakeApi()

                def resume(run_id):
                    self.assertFalse(manager.outstanding_tools(run_id))
                    manager.resume(run_id, actor="test")
                    manager.transition(run_id, "done")

                with patch.object(agent, "resume_durable_run", side_effect=resume) as resumed:
                    for token in ("new", "later"):
                        service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                        await service.start()
                        api.sync_payloads = [{"next_batch": token}]
                        with self.assertRaises(asyncio.CancelledError):
                            await service._sync_loop()
                    resumed.assert_called_once_with(rid)
                self.assertEqual(manager.manifest(rid)["status"], "done")
                self.assertFalse(api.sent)
                self.assertEqual(service.store.outbound(key), accepted)
                self.assertEqual(service.store.history(), store.history())

    async def test_legacy_reverse_chain_and_cycle(self):
        with (tempfile.TemporaryDirectory() as root,
              patch.object(agent, "_runs", return_value=run_manager.RunManager(root)) as runs):
            store = matrix_adapter.MatrixStore(Path(root))
            for eid, target in (("$zA", ""), ("$yB", "$zA"), ("$xC", "$yB"),
                                ("$cycle1", "$cycle2"), ("$cycle2", "$cycle1")):
                store.claim(dict(event(eid), room_id=""))
                rid = unbound_run(root, runs.return_value, event(eid))
                store.bind_run(eid, rid)
                key = f"matrix-outbox:{rid}:tool:c"
                store.prepare_outbound(key=key, room_id=ROOM, text="answer", reply_to=target,
                                       run_id=rid, call_id="c", source_event_id=eid)
                store.accept(key, "$out" + eid)
                store.finish(eid)
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi())
            await service.start()
            for eid in ("$xC", "$yB", "$zA"):
                self.assertEqual(service.store.inbound(eid)["room_id"], ROOM)
            for eid in ("$cycle1", "$cycle2"):
                self.assertFalse(service.store.inbound(eid)["room_id"])

    async def test_limited_pages_overlap_and_next_sync(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            pages = []
            async def messages(room, start, stop):
                pages.append((room, start, stop))
                return {"start": start, "end": "older" if start == "p2" else "past",
                        "chunk": ([event("$C"), event("$B"), event("$bot", sender=BOT)] if start == "p2"
                                  else [event("$B"), dict(event("$foreign"), room_id="!other:example.org"),
                                        event("$A"), event("$anchor"), event("$ancient")])}
            api.messages = messages
            def batch(token, *ids, **flags):
                timeline = dict(events=[event(eid) for eid in ids], **flags)
                return {"next_batch": token, "rooms": {"join": {ROOM: {"timeline": timeline}}}}
            api.sync_payloads = [batch("old", "$anchor"), batch("new", "$C", limited=True, prev_batch="p2"),
                                 batch("later", "$C", "$D")]
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api,
                voice=lambda *a, **kw: SimpleNamespace(failed=False))
            with patch.object(api, "sync", wraps=api.sync) as sync:
                with self.assertRaises(asyncio.CancelledError):
                    await service._sync_loop()
            self.assertEqual(pages, [(ROOM, "p2", "old"), (ROOM, "older", "old")])
            self.assertEqual([c.args[0] for c in sync.await_args_list], ["", "old", "new", "later"])
            self.assertEqual([r["event_id"] for r in api.read_receipts], ["$A", "$B", "$C", "$D"])

    async def test_second_limited_sync_exhausts_before_anchor_and_continues(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            def batch(token, eid, **flags):
                timeline = dict(events=[event(eid)], **flags)
                return {"next_batch": token, "rooms": {"join": {ROOM: {"timeline": timeline}}}}
            api.sync_payloads = [batch("old", "$anchor"), batch("first", "$B", limited=True, prev_batch="p1"),
                                 batch("second", "$E", limited=True, prev_batch="p2"), batch("later", "$F")]
            pages = []
            async def messages(room, start, stop):
                pages.append((room, start, stop))
                if start == "p1":
                    return {"start": start, "chunk": [event("$A"), event("$anchor")]}
                return {"start": start, "chunk": [event("$D"), event("$C")]}
            api.messages = messages
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=lambda *a, **k: None)
            with patch.object(api, "sync", wraps=api.sync) as sync, self.assertRaises(asyncio.CancelledError):
                await service._sync_loop()
            self.assertEqual(pages, [(ROOM, "p1", "old"), (ROOM, "p2", "first")])
            self.assertEqual([r["event_id"] for r in api.read_receipts], ["$A", "$B", "$C", "$D", "$E", "$F"])
            self.assertEqual([c.args[0] for c in sync.await_args_list], ["", "old", "first", "second", "later"])
            self.assertEqual(service.store.anchor_for_room(ROOM), "$F")

    async def test_limited_token_boundary_or_reject_incomplete_pages(self):
        for end in ("old", "page", None):
            with self.subTest(end=end), tempfile.TemporaryDirectory() as root:
                api = FakeApi()
                calls = []
                async def messages(room, start, stop):
                    calls.append(start)
                    if len(calls) > 1:
                        raise asyncio.CancelledError
                    return {"start": start, "end": end, "chunk": [event("$gap")]}
                api.messages = messages
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api,
                    voice=lambda *a, **kw: SimpleNamespace(failed=False))
                service.store.set_next_batch("old", room_id=ROOM)
                api.sync_payloads = [{"next_batch": "new", "rooms": {"join": {
                    ROOM: {"timeline": {"events": [event()], "limited": True, "prev_batch": "page"}}}}}]
                with self.assertRaises(asyncio.CancelledError):
                    await service._sync_loop()
                self.assertEqual(calls, ["page"])
                self.assertEqual(service.store.cursor_for_room(ROOM), "new" if end == "old" else "old")
                self.assertEqual([r["event_id"] for r in api.read_receipts],
                                 ["$gap", "$in-1"] if end == "old" else [])

    async def test_truncated_incremental_timeline_does_not_advance(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            service.store.set_next_batch("old", room_id=ROOM)
            api.sync_payloads = [{"next_batch": "new", "rooms": {"join": {
                ROOM: {"timeline": {"events": [event()], "limited": True}}}}}]
            with patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await service._sync_loop()
            self.assertEqual(service.store.cursor_for_room(ROOM), "old")
            self.assertIsNone(service.store.inbound("$in-1"))

    async def test_cancel_before_start_suppresses_pending_and_holds_uncertain(self):
        for attempted in (False, True):
            with self.subTest(attempted=attempted), tempfile.TemporaryDirectory() as root:
                store = matrix_adapter.MatrixStore(Path(root))
                store.claim(event())
                store.bind_run("$in-1", "rid")
                row = store.prepare_outbound(key="matrix-outbox:rid:tool:c", room_id=ROOM, text="held", reply_to="",
                    run_id="rid", call_id="c", source_event_id="$in-1")
                if attempted:
                    store.mark_attempt("matrix-outbox:rid:tool:c")
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                manifest = {"status": "paused", "control": {"action": "cancel"}} if not attempted else {
                    "status": "cancelled"}
                with patch.object(agent, "_runs") as runs, patch.object(agent, "resume_durable_run") as resume:
                    runs.return_value.manifest.return_value = manifest
                    await service.start()
                    await service._process(event(), recovery=True)
                    resume.assert_not_called()
                self.assertFalse(api.sent)
                saved = service.store.outbound("matrix-outbox:rid:tool:c")
                self.assertEqual(saved["txn_id"], row["txn_id"])
                self.assertEqual(saved["status"], "in_doubt" if attempted else "cancelled")
                self.assertFalse(service.store.pending_outbound())

    async def test_legacy_cursor_and_room_return_read_only_unseen(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.set_next_batch("legacy")
            api = FakeApi()
            cfg = config(root)
            with self.assertRaisesRegex(ValueError, "LEGACY_CURSOR_ROOM_ID"):
                await matrix_adapter.MatrixService(cfg, mind=Mind(), api=api).start()
            cfg = replace(cfg, legacy_cursor_room_id=ROOM)
            for since, token in (("legacy", "one"), ("one", "two")):
                service = matrix_adapter.MatrixService(cfg, mind=Mind(), api=api,
                    voice=lambda *a, **kw: SimpleNamespace(failed=False))
                await service.start()
                api.sync_payloads = [{"next_batch": token, "rooms": {"join": {
                    ROOM: {"timeline": {"events": [event("$" + token), event("$bad", sender=BOT)]}},
                    "!other:example.org": {"timeline": {"events": [event("$foreign")]}}}}}]
                with patch.object(api, "sync", wraps=api.sync) as sync:
                    with self.assertRaises(asyncio.CancelledError):
                        await service._sync_loop()
                self.assertEqual(sync.await_args_list[0].args[0], since)
                self.assertEqual(service.store.inbound("$" + token)["status"], "done")
                self.assertIsNone(service.store.inbound("$foreign"))
                self.assertIsNone(service.store.inbound("$bad"))
                service.store.set_next_batch("other", room_id="!other:example.org")

    async def test_new_room_requires_quiet_sync(self):
        for previous in ("!other:example.org",):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as root:
                store = matrix_adapter.MatrixStore(Path(root))
                store.set_next_batch("old", room_id=previous)
                api = FakeApi()
                api.sync_payloads = [{"next_batch": "new", "rooms": {"join": {
                    ROOM: {"timeline": {"events": [event("$history")]}}}}}]
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                with patch.object(api, "sync", wraps=api.sync) as sync:
                    with self.assertRaises(asyncio.CancelledError):
                        await service._sync_loop()
                self.assertEqual([call.args for call in sync.await_args_list],
                                 [("", 0), ("new", service.config.sync_timeout_ms)])
                saved = matrix_adapter.MatrixStore(Path(root))
                self.assertIsNone(saved.inbound("$history"))
                self.assertEqual(saved.cursor_for_room(ROOM), "new")
                self.assertEqual(saved.cursor_for_room(previous), "old")
                self.assertFalse(api.read_receipts or api.typing or api.sent)

    async def test_recovery_requires_verified_source_before_any_effect(self):
        for room, sender in ((None, TIM), ("!other:example.org", TIM),
                             (ROOM, "@revoked:example.org"), (None, "@revoked:example.org")):
            with self.subTest(room=room, sender=sender), tempfile.TemporaryDirectory() as root:
                store = matrix_adapter.MatrixStore(Path(root))
                source = event(sender=sender)
                if room is None:
                    source.pop("room_id")
                else:
                    source["room_id"] = room
                store.claim(source)
                store.bind_run("$in-1", "run-1")
                api = FakeApi()
                service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                with patch.object(agent, "resume_durable_run") as resume, patch.object(agent, "_runs") as runs:
                    await service._process(source, recovery=True)
                    if room is not None or sender != TIM:
                        runs.assert_not_called()
                    resume.assert_not_called()
                for key, target in (("plain", ""), ("current", "$in-1")):
                    store.prepare_outbound(key=key, room_id=ROOM, text="held", reply_to=target,
                                           run_id="run-1", call_id=key, source_event_id="$in-1")
                before = store.path.read_bytes()
                restarted = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                await restarted.start()
                await restarted._process(source, recovery=True)
                with patch.object(agent, "current_tool_execution", return_value={
                        "run_id": "run-1", "call_id": "new"}):
                    for target in (None, "$in-1"):
                        result = await asyncio.to_thread(restarted.reply_sync, CHAT, "held", target)
                        self.assertIsInstance(result, agent.DirectSendRefusal)
                self.assertFalse(api.read_receipts or api.typing or api.sent)
                self.assertEqual(store.path.read_bytes(), before)

    async def test_legacy_replay_preserves_source_target_and_transaction(self):
        with tempfile.TemporaryDirectory() as root:
            manager = run_manager.RunManager(root)
            store = matrix_adapter.MatrixStore(Path(root))
            api = FakeApi()
            with patch.object(agent, "_runs", return_value=manager):
                for eid in ("$A", "$B"):
                    item = event(eid)
                    store.claim(dict(item, room_id=""))
                    rid = unbound_run(root, manager, item, status="running")
                    if eid == "$B":
                        manager.start_tool(rid, "c", "reply", {"text": "answer", "reply_to": "$A"},
                                           side_effect=True, idempotency_key=f"telegram-outbox:{rid}:tool:c")
                        manager.store_result(rid, "deferred", call_id="c", name="reply", idempotent=True)
                    manager.transition(rid, "done")
                    store.bind_run(eid, rid)
                    if eid == "$A":
                        store.finish(eid)
                row = store.prepare_outbound(key=f"matrix-outbox:{rid}:tool:c", room_id=ROOM,
                    text="answer", reply_to="$A", run_id=rid, call_id="c", source_event_id="$B")
                api.failures = 1
                for _ in range(2):
                    service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
                    await service.start()
                await service._process(item, recovery=True)
                self.assertEqual(api.sent, [dict(room_id=ROOM, txn_id=row["txn_id"],
                                                text="answer", reply_to="$A")] * 2)
                self.assertEqual(service.store.outbound(row["key"])["source_event_id"], "$B")
                self.assertEqual(service.store.inbound("$B")["status"], "done")

    @server_lifecycle
    async def test_startup_scanner_leaves_matrix_resume_to_verified_ingress(self):
        for case in ("allowed", "unbound", "revoked", "room", "sender", "event", "body", "queue", "source"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root:
                manager = run_manager.RunManager(root)
                api = FakeApi()
                store = matrix_adapter.MatrixStore(Path(root))
                item = event("$B")
                store.claim(dict(item, room_id=""))
                cfg = config(root)
                if case == "revoked":
                    cfg = replace(cfg, allowed_senders=frozenset())
                launch = {"event": event("$B-long"), "sender": event("$B", sender="@other:example.org"),
                          "body": event("$B", "different")}.get(case, item)
                def resume(run_id):
                    manager.transition(run_id, "cancelled")
                    return {"run_status": "cancelled"}
                with (patch.object(agent, "_runs", return_value=manager),
                      patch.object(agent, "resume_durable_run", side_effect=resume) as resumed):
                    rid = unbound_run(root, manager, launch, status="paused",
                                      room="!else:example.org" if case == "room" else ROOM)
                    if case != "unbound":
                        store.bind_run("$B", rid)
                    if case == "queue":
                        store.prepare_outbound(key="k", room_id=ROOM, text="held", reply_to="",
                                               run_id="wrong", call_id="c", source_event_id="$B")
                    if case == "source":
                        store.claim(event("$A"))
                        store.finish("$A")
                        store.prepare_outbound(key="k", room_id=ROOM, text="held", reply_to="",
                                               run_id=rid, call_id="c", source_event_id="$A")
                    before = store.path.read_bytes()
                    service = matrix_adapter.MatrixService(cfg, mind=Mind(), api=api)
                    await service.start()
                    self.assertIn(rid, manager.live_run_ids())
                    self.assertEqual(agent.resume_durable_runs(), [])
                    resumed.assert_not_called()
                    await service._process(item, recovery=True)
                    if case in ("allowed", "unbound"):
                        resumed.assert_called_once_with(rid)
                        self.assertEqual(service.store.inbound("$B")["status"], "done")
                    else:
                        resumed.assert_not_called()
                        self.assertFalse(api.read_receipts or api.sent or api.typing)
                        self.assertEqual(store.path.read_bytes(), before)

    def test_scanner_still_settles_matrix_cancel(self):
        context = {"origin_chat_id": CHAT, "delivery_chat_id": CHAT}
        with patch.object(agent, "_runs") as runs, patch.object(agent, "resume_durable_run") as resume:
            manager = runs.return_value
            manager.live_run_ids.return_value = ["matrix"]
            manager.manifest.return_value = dict(context=context, status="paused",
                control=dict(action="cancel", requested_by="operator", reason="stop"))
            agent.resume_durable_runs()
            manager.request_cancel.assert_called_once_with("matrix", actor="operator", reason="stop")
            resume.assert_not_called()

    async def test_first_sync_skips_old_manual_roundtrip(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            api.sync_payloads = [{"next_batch": "cursor-1", "rooms": {"join": {ROOM: {"timeline": {"events": [event()]}}}}}]
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api,
                                                   voice=lambda *a, **k: self.fail("old event must not speak"))
            await service.start()
            await service.start_sync()
            with self.assertRaises(asyncio.CancelledError):
                await service.task
            self.assertEqual(service.store.next_batch, "cursor-1")
            self.assertIsNone(service.store.inbound("$in-1"))

    async def test_room_policy_is_revalidated_before_new_ingress(self):
        with tempfile.TemporaryDirectory() as root:
            class RoomBecomesPublic(FakeApi):
                def __init__(self):
                    super().__init__()
                    self.policy_checks = 0

                async def room_state(self, room_id):
                    self.policy_checks += 1
                    if self.policy_checks >= 2:
                        self.state_events = [{"type": "m.room.join_rules", "state_key": "",
                                              "content": {"join_rule": "public"}}]
                    return await super().room_state(room_id)

            store = matrix_adapter.MatrixStore(Path(root))
            store.set_next_batch("cursor-1", room_id=ROOM)
            api = RoomBecomesPublic()
            api.sync_payloads = [{
                "next_batch": "cursor-2",
                "rooms": {"join": {ROOM: {"timeline": {"events": [event()]}}}},
            }, asyncio.CancelledError()]
            calls = []
            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=api, store=store,
                voice=lambda *a, **k: calls.append(a))
            await service.start()  # first check: the room is still private
            with self.assertRaises(asyncio.CancelledError):
                await service._sync_loop()  # second check: now public, before ingress
            self.assertEqual(calls, [])
            self.assertEqual(api.sent, [])
            self.assertIsNone(store.inbound("$in-1"))
            self.assertEqual(store.next_batch, "cursor-1")

    async def test_send_rechecks_room_policy_before_network(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-1")
            store.prepare_outbound(key="matrix-outbox:run-1:tool:call-1", room_id=ROOM, text="не отправлять", reply_to="",
                                   run_id="run-1", call_id="call-1", source_event_id="$in-1")
            api = FakeApi()
            api.state_events = [{"type": "m.room.join_rules", "state_key": "",
                                 "content": {"join_rule": "public"}}]
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, store=store)
            with self.assertRaises(RuntimeError):
                await service._deliver("matrix-outbox:run-1:tool:call-1")
            self.assertEqual(api.sent, [])
            self.assertEqual(store.outbound("matrix-outbox:run-1:tool:call-1")["status"], "pending")

    async def test_room_policy_is_verified_not_assumed(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            await service.validate_room_policy()

            bad_states = [
                [],
                [{"type": "m.room.join_rules", "state_key": "", "content": {"join_rule": "public"}}],
                api.state_events + [{"type": "m.room.encryption", "state_key": "",
                                     "content": {"algorithm": "m.megolm.v1.aes-sha2"}}],
                api.state_events[:-1] + [{"type": "m.room.history_visibility", "state_key": "",
                                          "content": {"history_visibility": "world_readable"}}],
            ]
            for state in bad_states:
                with self.subTest(state=state):
                    api.state_events = state
                    with self.assertRaises(RuntimeError):
                        await service.validate_room_policy()

    async def test_start_rejects_public_room_before_outbox_replay(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-1")
            store.prepare_outbound(key="matrix-outbox:run-1:tool:call-1", room_id=ROOM, text="не отправлять", reply_to="$in-1",
                                   run_id="run-1", call_id="call-1", source_event_id="$in-1")
            api = FakeApi()
            api.state_events = [{"type": "m.room.join_rules", "state_key": "",
                                 "content": {"join_rule": "public"}}]
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, store=store)
            with self.assertRaises(RuntimeError):
                await service.start()
            self.assertEqual(api.sent, [])
            self.assertEqual(store.outbound("matrix-outbox:run-1:tool:call-1")["status"], "pending")

    async def test_sync_skips_malformed_messages_and_advances_cursor(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            service.store.set_next_batch("before", room_id=ROOM)
            events = []
            for i, sender in enumerate(("@mallory:example.org", TIM)):
                events.append(dict(event(f"$bad{i}", sender=sender), content=[1]))
                bad = event(f"$relation{i}", sender=sender)
                bad["content"]["m.relates_to"] = "invalid"
                events.append(bad)
            events.append(event("$valid"))
            api.sync_payloads = [{"next_batch": "after", "rooms": {"join": {
                ROOM: {"timeline": {"events": events}}}}}]
            with patch.object(service, "_process") as process, self.assertRaises(asyncio.CancelledError):
                await service._sync_loop()
            process.assert_awaited_once()
            self.assertEqual(process.await_args.args[0]["event_id"], "$valid")
            self.assertEqual(service.store.cursor_for_room(ROOM), "after")
            self.assertEqual(service.store.anchor_for_room(ROOM), "$valid")

    async def test_malformed_messages_filtered_before_claim(self):
        with tempfile.TemporaryDirectory() as root:
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi())
            invalid_ids = [event(eid) for eid in (1, ["$A"], "A", "$", "$a b", "$a\n")]
            invalid_bodies = [event(body=body) for body in (1, ["text"], {}, "", " \t")]
            invalid = invalid_ids + invalid_bodies + [event(sender=[TIM])]
            valid = event("$A")
            self.assertEqual(service._allowed_events(invalid + [valid]), [valid])
            self.assertEqual(service._last_event([valid] + invalid_ids, ""), "$A")

    async def test_room_sender_and_content_filter(self):
        with tempfile.TemporaryDirectory() as root:
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=FakeApi())
            valid = event()
            foreign_sender = event("$foreign", sender="@mallory:example.org")
            own = event("$own", sender=BOT)
            edit = event("$edit")
            edit["content"]["m.relates_to"] = {"rel_type": "m.replace"}
            other_room = event("$other")
            payload = {"rooms": {"join": {
                ROOM: {"timeline": {"events": [valid, foreign_sender, own, edit]}},
                "!other:example.org": {"timeline": {"events": [other_room]}},
            }}}
            self.assertEqual([row["event_id"] for row in service._events(payload)], ["$in-1"])


class TelegramRoutingTests(unittest.TestCase):
    def test_reply_dispatch_keeps_telegram_integer(self):
        import mtproto_runner

        peer = -1001234567890
        with (patch("matrix_adapter.sync_reply") as matrix_reply,
              patch.object(mtproto_runner, "_direct_tool_execution", return_value={}),
              patch.object(mtproto_runner, "_direct_tool_key", return_value="test-key"),
              patch.object(mtproto_runner, "_route_from_reference",
                           wraps=mtproto_runner._route_from_reference) as telegram_route,
              patch.object(mtproto_runner, "_resolve_entity", return_value=None) as resolve,
              patch.object(mtproto_runner, "_threadsafe_result",
                           side_effect=lambda factory, _timeout: asyncio.run(factory())),
              patch.object(mtproto_runner, "_send_direct_outbox_entry") as send):
            mtproto_runner._sync_reply(peer, "hello")
            telegram_route.assert_called_once_with(peer)
            self.assertIs(type(telegram_route.call_args.args[0]), int)
            resolve.assert_awaited_once_with(str(peer))
            matrix_reply.assert_not_called()
            send.assert_not_called()

    def test_reply_dispatch_does_not_coerce_objects(self):
        import mtproto_runner

        class PretendMatrixChat:
            def __str__(self):
                return CHAT

        class ReachedTelegramRoute(Exception):
            pass

        with (patch("matrix_adapter.sync_reply") as matrix_reply,
              patch.object(mtproto_runner, "_direct_tool_execution", return_value={}),
              patch.object(mtproto_runner, "_direct_tool_key", return_value="test-key"),
              patch.object(mtproto_runner, "_route_from_reference",
                           side_effect=ReachedTelegramRoute) as telegram_route):
            impostor = PretendMatrixChat()
            with self.assertRaises(ReachedTelegramRoute):
                mtproto_runner._sync_reply(impostor, "hello")
            self.assertIs(telegram_route.call_args.args[0], impostor)
            matrix_reply.assert_not_called()

    @server_dispatch
    def test_matrix_reply_does_not_enter_telegram_route(self):
        import mtproto_runner
        with patch("matrix_adapter.sync_reply", return_value="matrix-ok") as matrix_reply:
            self.assertEqual(mtproto_runner._sync_reply(CHAT, "ау", "$in-1"), "matrix-ok")
            matrix_reply.assert_called_once_with(CHAT, "ау", "$in-1")


if __name__ == "__main__":
    unittest.main()
