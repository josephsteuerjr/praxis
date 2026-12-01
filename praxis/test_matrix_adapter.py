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


class MatrixApiTests(unittest.IsolatedAsyncioTestCase):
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


class MatrixServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_typing_surrounds_voice_and_clears_on_error(self):
        with tempfile.TemporaryDirectory() as root:
            api = FakeApi()
            observed = []

            def voice(*args, **kwargs):
                observed.append([dict(row) for row in api.typing])
                raise RuntimeError("voice failed")

            service = matrix_adapter.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            await service._process(event())
            self.assertEqual(observed[0][0], {
                "room_id": ROOM, "typing": True, "timeout_ms": 30_000,
            })
            self.assertEqual(api.typing[-1]["typing"], False)
            self.assertEqual(service.store.inbound("$in-1")["status"], "retry")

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

            with patch.object(matrix_adapter, "_TYPING_CLEAR_TIMEOUT_SECONDS", 0.02):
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
