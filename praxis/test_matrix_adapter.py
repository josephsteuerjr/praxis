import asyncio
import json
import tempfile
import unittest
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
    return {"event_id": event_id, "sender": sender, "type": "m.room.message",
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

    def test_opaque_room_id_without_server_suffix_is_valid(self):
        room = "!opaque-room-id-without-server-suffix"
        self.assertEqual(matrix_adapter.room_from_chat(matrix_adapter.chat_from_room(room)), room)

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
    def test_accepted_reply_prevents_second_ingress_after_restart(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            self.assertTrue(store.claim(event()))
            store.bind_run("$in-1", "run-1")
            store.prepare_outbound(key="k", room_id=ROOM, text="привет", reply_to="$in-1",
                                   run_id="run-1", call_id="call-1", source_event_id="$in-1")
            store.accept("k", "$out-1")
            restarted = matrix_adapter.MatrixStore(Path(root))
            self.assertFalse(restarted.claim(event()))
            self.assertEqual(restarted.inbound("$in-1")["status"], "done")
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
            self.assertFalse(restarted.claim(event()))
            self.assertEqual(restarted.inbound("$in-1")["status"], "done")

    def test_same_outbox_key_cannot_change_text(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            kwargs = dict(key="k", room_id=ROOM, text="один", reply_to="",
                          run_id="run-1", call_id="call-1", source_event_id="$in-1")
            store.prepare_outbound(**kwargs)
            with self.assertRaises(run_manager.RunConflict):
                store.prepare_outbound(**{**kwargs, "text": "другой"})


class MatrixServiceTests(unittest.IsolatedAsyncioTestCase):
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
            await service._process(event())
            await service._process(event())  # replay must not call voice again
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(api.sent), 1)
            self.assertEqual(service.store.inbound("$in-1")["status"], "done")
            self.assertFalse(service.store.claim(event()))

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

    async def test_unbound_crash_recovers_unique_run_and_never_reauthors(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            run_dir = root_path / "run-recovered"
            run_dir.mkdir()
            (run_dir / "context.md").write_text("Matrix event $in-1 in immutable context", encoding="utf-8")
            store = matrix_adapter.MatrixStore(root_path / "state")
            store.claim(event())  # simulated crash before bind_run
            manager = SimpleNamespace(
                run_ids=lambda: ["run-recovered"], path=lambda rid: run_dir,
                manifest=lambda rid: {"status": "done"})
            with patch.object(agent, "_runs", return_value=manager):
                self.assertTrue(store.claim(event()))
                self.assertEqual(store.inbound("$in-1")["run_id"], "run-recovered")
                service = matrix_adapter.MatrixService(
                    config(root), mind=Mind(), api=FakeApi(),
                    voice=lambda *a, **k: self.fail("must not reauthor"), store=store)
                await service._process(event())
            self.assertEqual(store.inbound("$in-1")["status"], "done")

    async def test_unbound_crash_without_unique_evidence_blocks(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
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

    async def test_reply_target_must_be_current_source_event(self):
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
            root_path = Path(root)
            run_dir = root_path / "run-recovered"
            run_dir.mkdir()
            (run_dir / "context.md").write_text("immutable $in-1", encoding="utf-8")
            store = matrix_adapter.MatrixStore(root_path / "state")
            store.set_next_batch("cursor-1")
            store.claim(event())  # crash before bind_run, already behind a durable cursor
            api = FakeApi()
            api.sync_payloads = [{"next_batch": "cursor-2"}, asyncio.CancelledError()]
            service = matrix_adapter.MatrixService(
                config(root), mind=Mind(), api=api,
                voice=lambda *a, **k: self.fail("retry must not reauthor"), store=store)
            manager = SimpleNamespace(
                run_ids=lambda: ["run-recovered"], path=lambda rid: run_dir,
                manifest=lambda rid: {"status": "done"})
            with patch.object(agent, "_runs", return_value=manager):
                with self.assertRaises(asyncio.CancelledError):
                    await service._sync_loop()
            self.assertEqual(store.inbound("$in-1")["run_id"], "run-recovered")
            self.assertEqual(store.inbound("$in-1")["status"], "done")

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
            manager = SimpleNamespace(manifest=lambda rid: dict(statuses))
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

    async def test_restart_retries_same_transaction_before_voice(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            store.claim(event())
            store.bind_run("$in-1", "run-1")
            original = store.prepare_outbound(key="k", room_id=ROOM, text="не дублируй", reply_to="$in-1",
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

    async def test_network_retry_keeps_transaction_id(self):
        with tempfile.TemporaryDirectory() as root:
            store = matrix_adapter.MatrixStore(Path(root))
            row = store.prepare_outbound(key="k", room_id=ROOM, text="один раз", reply_to="",
                                          run_id="run-1", call_id="call-1", source_event_id="$in-1")
            api = FakeApi()
            api.failures = 1
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api)
            with self.assertRaises(agent.DurableSideEffectPending):
                await service._deliver("k")
            await service._deliver("k")
            self.assertEqual([item["txn_id"] for item in api.sent], [row["txn_id"], row["txn_id"]])
            self.assertEqual(service.store.outbound("k")["status"], "accepted")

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
            store.set_next_batch("cursor-1")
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
            store.prepare_outbound(key="k", room_id=ROOM, text="не отправлять", reply_to="",
                                   run_id="run-1", call_id="call-1", source_event_id="$in-1")
            api = FakeApi()
            api.state_events = [{"type": "m.room.join_rules", "state_key": "",
                                 "content": {"join_rule": "public"}}]
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, store=store)
            with self.assertRaises(RuntimeError):
                await service._deliver("k")
            self.assertEqual(api.sent, [])
            self.assertEqual(store.outbound("k")["status"], "retry")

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
            store.prepare_outbound(key="k", room_id=ROOM, text="не отправлять", reply_to="$in-1",
                                   run_id="run-1", call_id="call-1", source_event_id="$in-1")
            api = FakeApi()
            api.state_events = [{"type": "m.room.join_rules", "state_key": "",
                                 "content": {"join_rule": "public"}}]
            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, store=store)
            with self.assertRaises(RuntimeError):
                await service.start()
            self.assertEqual(api.sent, [])
            self.assertEqual(store.outbound("k")["status"], "pending")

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
    def test_matrix_reply_does_not_enter_telegram_route(self):
        import mtproto_runner
        with patch("matrix_adapter.sync_reply", return_value="matrix-ok") as matrix_reply:
            self.assertEqual(mtproto_runner._sync_reply(CHAT, "ау", "$in-1"), "matrix-ok")
            matrix_reply.assert_called_once_with(CHAT, "ау", "$in-1")


if __name__ == "__main__":
    unittest.main()
