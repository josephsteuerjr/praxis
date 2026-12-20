from __future__ import annotations

import atexit
import asyncio
import contextlib
import inspect
import json
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

_SESSION_DIR = Path(tempfile.mkdtemp(prefix="praxis-direct-outbox-session-"))
atexit.register(shutil.rmtree, _SESSION_DIR, True)
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test")
os.environ["TELEGRAM_SESSION"] = str(_SESSION_DIR / "telethon")
os.environ.setdefault("PRAXIS_TEST", "1")

import agent  # noqa: E402
import media  # noqa: E402
import mtproto_runner as runner  # noqa: E402
import run_context  # noqa: E402
import run_manager  # noqa: E402
import scheduled_email  # noqa: E402
import tasks  # noqa: E402
import telegram_outbox  # noqa: E402


class ChatAdminRequiredError(Exception):
    """Имя класса — в списке постоянных отказов agent; Telethon в тесте не нужен."""


class MutableClock:
    def __init__(self, value: float = 1000.0):
        self.value = value

    def __call__(self) -> float:
        return self.value


class DirectIdentityTests(unittest.TestCase):
    def test_direct_send_requires_matching_durable_tool_identity(self):
        with patch.object(agent, "current_tool_execution", return_value=None):
            with self.assertRaises(agent.DurableExecutionError):
                runner._direct_tool_execution("send_message")
        with patch.object(agent, "current_tool_execution", return_value={
            "run_id": "run-1", "call_id": "call-1", "tool": "send_file",
        }):
            with self.assertRaises(agent.DurableExecutionError):
                runner._direct_tool_execution("send_message")

    def test_startup_splits_structural_recovery_from_executable_resume(self):
        source = inspect.getsource(runner.main)
        positions = [source.index(marker) for marker in (
            'agent._TELETHON["project_direct_outbox_acceptance"]',
            "agent.recover_durable_state",
            "bufstore.load_all",
            "_direct_outbox_once()",
            "_media_cleanup_once()",
            "_text_outbox_once()",
            "agent.resume_durable_runs",
        )]
        self.assertEqual(positions, sorted(positions))


class DirectRecoveryPolicyTests(unittest.IsolatedAsyncioTestCase):
    def test_origin_decision_uses_canonical_channel_reader(self):
        run_id = "synthetic-run"
        manager, context = Mock(), object()
        manager.context.return_value = context
        with patch.object(agent, "_runs", return_value=manager), \
                patch.object(agent, "_load_exact_run_channel") as provenance:
            for origin, reason in (
                (False, None),
                (True, "Telegram recovery forbidden for unattended mail"),
                (None, "Telegram recovery forbidden for unattended mail"),
                (OSError("synthetic unreadable authority"),
                 "Telegram recovery origin unavailable or invalid"),
            ):
                with self.subTest(origin=origin):
                    provenance.reset_mock(side_effect=True)
                    if isinstance(origin, Exception):
                        provenance.side_effect = origin
                    else:
                        provenance.return_value = (types.SimpleNamespace(unattended_mail=origin), {})
                    if reason is None:
                        agent._require_telegram_recovery_origin(run_id)
                    else:
                        with self.assertRaises(agent.TelegramRecoveryRefusal) as refused:
                            agent._require_telegram_recovery_origin(run_id)
                        self.assertEqual(str(refused.exception), reason)
                    provenance.assert_called_once_with(manager, context)

    async def test_clock_quarantines_policy_refusal_without_retry_or_send(self):
        # Only sentinel candidates and mocks: this does not build persisted send intents.
        for purpose in ("tool:send_message", "tool:send_file", "unknown"):
            with self.subTest(purpose=purpose):
                candidate = {"key": "synthetic", "purpose": purpose, "run_id": "synthetic-run"}
                outbox = Mock()
                outbox.pending.return_value = [candidate]
                outbox.accepted.return_value = []
                outbox.ready.return_value = True
                with (
                    patch.object(runner, "_direct_outbox", return_value=outbox),
                    patch.object(runner, "_run_cancel_requested", return_value=False),
                    patch.object(agent, "_runs", return_value=Mock()),
                    patch.object(agent, "_load_exact_run_channel", return_value=(
                        types.SimpleNamespace(unattended_mail=True), {})),
                    patch.object(agent, "_direct_outbox_intent") as proof,
                    patch.object(runner, "_resolve_entity", new_callable=AsyncMock) as resolve,
                    patch.object(runner, "_send_message_idempotent", new_callable=AsyncMock) as text,
                    patch.object(runner, "_send_file_idempotent", new_callable=AsyncMock) as file,
                    patch.object(runner, "_retry_direct_outbox_entry", new_callable=AsyncMock) as retry,
                    patch.object(runner, "_announce_direct_outbox_dead_letter") as announce,
                ):
                    await runner._direct_outbox_once()
                outbox.dead_letter.assert_called_once_with("synthetic", (
                    "Telegram recovery purpose is not authorized" if purpose == "unknown"
                    else "Telegram recovery forbidden for unattended mail"))
                for callback in (proof, resolve, text, file, retry, announce, outbox.record_retry):
                    callback.assert_not_called()


class _JoinScaffold:
    """Настоящий RunManager и настоящий ящик: доказательства читываются с диска, не из Mock.

    Запись допускается к сети только соединением трёх настоящих вещей: неизменяемого
    контекста прогона (persisted origin), точного WAL (tool_started + proof до сети) и
    допуска самого вызова (не закрыт, прогон не терминален). Здесь все три настоящие.
    """

    def _install(self, *, max_attempts=None) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="praxis-outbox-join-")
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        self.manager = run_manager.RunManager(self.base)
        self.previous_manager = agent._RUN_MANAGER
        agent._RUN_MANAGER = self.manager
        self.addCleanup(setattr, agent, "_RUN_MANAGER", self.previous_manager)
        self.old_outbox = runner._DIRECT_OUTBOX
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
            self.base / "outbox", **({"max_attempts": max_attempts} if max_attempts else {}))
        self.addCleanup(setattr, runner, "_DIRECT_OUTBOX", self.old_outbox)
        self.old_reconciled = runner._DIRECT_OUTBOX_RECONCILED
        runner._DIRECT_OUTBOX_RECONCILED = set()
        self.addCleanup(setattr, runner, "_DIRECT_OUTBOX_RECONCILED", self.old_reconciled)
        held = getattr(runner, "_DIRECT_OUTBOX_HELD", None)  # absent before the fix
        if held is not None:
            held.clear()
            self.addCleanup(held.clear)
        recovery = getattr(runner, "_DIRECT_OUTBOX_RECOVERY", None)
        if recovery is not None:
            recovery.clear()
            self.addCleanup(recovery.clear)
        self.emit = Mock(return_value={"id": "receipt"})
        ledger = patch.object(runner.owner_delivery.LEDGER, "emit", self.emit)
        ledger.start()
        self.addCleanup(ledger.stop)

    def _create_run(self, suffix: str) -> run_context.RunContext:
        channel = agent.ChannelContext(
            chat_id="100", room_id="100", principal_id="100",
            is_dm=True, owner=True, known=True, addressed=True,
            address_message_id=7, address_kind="direct",
            reply_targets=((7, "Yegor", "continue"),),
        )
        context = run_context.RunContext.create(
            run_id=f"run-outbox-join-{suffix}",
            kind="chat_turn", goal=f"outbox join {suffix}",
            principal_id=str(channel.principal_id),
            scope=channel.scope,
            origin_chat_id=channel.chat_id,
            origin_message_ids=agent._run_origin_message_ids(channel),
            delivery_chat_id=channel.chat_id,
            model_profile="voice",
        )
        persisted = self.manager.create(
            context,
            agent._run_context_markdown(
                ctx=channel, kind=context.kind, goal=context.goal,
                conversation="immutable conversation", history=None,
                extra="immutable runtime frame",
            ),
        )
        self.manager.transition(persisted.run_id, "running", expected="pending")
        return self.manager.context(persisted.run_id)

    def _text_entry(self, run_id: str, call_id: str, text: str = "") -> dict:
        # Same run + destination + text is one speech act for the store (turn dedupe):
        # every call here gets its own words.
        text = text or f"слово в слово, вызов {call_id}"
        key = f"telegram-outbox:{run_id}:tool:{call_id}"
        self.manager.start_tool(
            run_id, call_id, "send_message", {"to": "100", "text": text},
            side_effect=True, idempotency_key=key)
        entry = runner._direct_outbox().prepare_text(
            key, peer_id=100, text=text, run_id=run_id, call_id=call_id,
            purpose="tool:send_message")
        agent.run_direct_outbox_prepared(entry, target_label="Егор")
        return entry

    def _file_entry(self, run_id: str, call_id: str) -> dict:
        source = self.base / f"{call_id}.txt"
        source.write_text("payload", encoding="utf-8")
        key = f"telegram-outbox:{run_id}:tool:{call_id}"
        self.manager.start_tool(
            run_id, call_id, "send_file", {"path": str(source), "caption": ""},
            side_effect=True, idempotency_key=key)
        entry = runner._direct_outbox().prepare_file(
            key, peer_id=100, source=source,
            visible_filename=media.delivery_basename(str(source)),
            mime="text/plain", caption="", run_id=run_id, call_id=call_id,
            purpose="tool:send_file")
        agent.run_direct_outbox_prepared(entry, target_label="Егор")
        runner._direct_outbox().clock = lambda: entry["not_before"]
        return entry

    def _network(self):
        """Сеть — заглушки; они обязаны остаться незваными там, где отправки быть не должно."""
        resolve = AsyncMock(return_value=types.SimpleNamespace(id=100))

        def answered(message_id):
            return AsyncMock(side_effect=lambda _entity, _body, **kwargs: (
                types.SimpleNamespace(id=message_id), int(kwargs["random_id"])))
        return resolve, answered(91), answered(93)

    def _state(self, entry: dict) -> dict:
        return runner._direct_outbox().get(entry["key"], verify_file=False)

    def _call_rows(self, run_id: str, call_id: str) -> list[dict]:
        return [row for row in self.manager.events(run_id, strict=True)
                if row.get("call_id") == call_id]

    def _status(self, run_id: str) -> str:
        return str(self.manager.manifest(run_id).get("status") or "")


class DirectAuthorityJoinTests(_JoinScaffold, unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._install()

    async def test_text_and_file_are_sent_by_the_real_join(self):
        for kind in ("text", "file"):
            with self.subTest(kind=kind):
                context = self._create_run(kind)
                entry = (self._text_entry(context.run_id, f"call-{kind}") if kind == "text"
                         else self._file_entry(context.run_id, f"call-{kind}"))
                self.assertTrue(agent.direct_outbox_prepared(dict(entry)))
                resolve, text, file = self._network()
                with (patch.object(runner, "_resolve_entity", resolve),
                      patch.object(runner, "_send_message_idempotent", text),
                      patch.object(runner, "_send_file_idempotent", file)):
                    accepted = await runner._send_direct_outbox_entry(dict(entry), entity=resolve.return_value)
                self.assertEqual(accepted["state"], "accepted")
                (text if kind == "text" else file).assert_awaited_once()
        self.emit.assert_not_called()

    async def test_closed_or_terminal_call_never_reaches_the_network_again(self):
        run_id = self._create_run("closed").run_id
        call_id = "call-closed"
        entry = self._text_entry(run_id, call_id)
        for closer in ("tool_result", "tool_reconciled", "terminal"):
            with self.subTest(closer=closer):
                # One fresh call per variant: each starts from a provable open intent.
                current = call_id if closer == "tool_result" else f"{call_id}-{closer}"
                if closer != "tool_result":
                    entry = self._text_entry(run_id, current)
                if closer == "tool_result":
                    self.manager.store_result(
                        run_id, "Отправила, message_id 5.", call_id=current, name="send_message")
                elif closer == "tool_reconciled":
                    self.manager.transition(
                        run_id, "in_doubt", expected="running", reason="synthetic unknown outcome")
                    self.manager.resolve_in_doubt(
                        run_id, current, "not_applied", evidence={"chat": "checked by owner"},
                        reason="owner checked the chat", actor="test")
                    self.manager.resume(run_id, actor="test", reason="continue after reconciliation")
                else:
                    self.manager.store_result(
                        run_id, "Отправила, message_id 6.", call_id=current, name="send_message")
                    self.manager.transition(run_id, "done", expected="running")
                resolve, text, file = self._network()
                with (patch.object(runner, "_resolve_entity", resolve),
                      patch.object(runner, "_send_message_idempotent", text),
                      patch.object(runner, "_send_file_idempotent", file)):
                    with self.assertRaises(runner.DirectOutboxUnsendable):
                        await runner._send_direct_outbox_entry(dict(entry))
                text.assert_not_awaited()
                file.assert_not_awaited()
                resolve.assert_not_awaited()
                self.assertTrue(agent.direct_outbox_call_state(dict(entry))["closed"])
                # The clock reaches the same verdict without a single network operation.
                with (patch.object(runner, "_resolve_entity", resolve),
                      patch.object(runner, "_send_message_idempotent", text)):
                    await runner._direct_outbox_once()
                text.assert_not_awaited()
                self.assertEqual(self._state(entry)["state"], "dead_letter")

    async def test_call_state_reads_the_ledger_and_nothing_else(self):
        run_id = self._create_run("state").run_id
        entry = self._text_entry(run_id, "call-open")
        self.assertEqual(agent.direct_outbox_call_state(dict(entry)),
                         {"admitted": True, "closed": False, "reason": ""})
        missing = runner._direct_outbox().prepare_text(
            f"telegram-outbox:{run_id}:tool:call-absent", peer_id=100, text="без start",
            run_id=run_id, call_id="call-absent", purpose="tool:send_message")
        state = agent.direct_outbox_call_state(dict(missing))
        self.assertEqual((state["admitted"], state["closed"]), (False, False))
        self.assertIn("no tool_started", state["reason"])
        self.manager.start_tool(
            run_id, "call-foreign", "send_message", {"to": "100", "text": "чужой ключ"},
            side_effect=True, idempotency_key="telegram-outbox:other-run:tool:call-foreign")
        foreign = runner._direct_outbox().prepare_text(
            f"telegram-outbox:{run_id}:tool:call-foreign", peer_id=100, text="чужой ключ",
            run_id=run_id, call_id="call-foreign", purpose="tool:send_message")
        state = agent.direct_outbox_call_state(dict(foreign))
        self.assertEqual((state["admitted"], state["closed"]), (False, True))
        self.assertIn("not bound", state["reason"])

    async def test_proof_of_another_origin_is_not_an_authority_to_send(self):
        run_id = self._create_run("origin").run_id
        entry = self._text_entry(run_id, "call-origin")
        real_intent = agent._direct_outbox_intent

        def rewritten_origin(run_id, call_id):
            proof = dict(real_intent(run_id, call_id))
            proof["origin"] = {**proof["origin"], "origin_chat_id": "999"}
            return proof
        resolve, text, file = self._network()
        with (patch.object(agent, "_direct_outbox_intent", side_effect=rewritten_origin),
              patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text)):
            with self.assertRaises(agent.TelegramRecoveryRefusal):
                await runner._send_direct_outbox_entry(dict(entry))
            with self.assertRaises(agent.TelegramRecoveryRefusal):
                agent.direct_outbox_prepared(dict(entry))
        text.assert_not_awaited()

    async def test_revoked_origin_blocks_the_new_send_and_rewrites_nothing(self):
        for attempts in (0, 1):
            with self.subTest(attempts=attempts):
                run_id = self._create_run(f"gone-{attempts}").run_id
                call_id = f"call-gone-{attempts}"
                entry = self._file_entry(run_id, call_id)
                outbox = runner._direct_outbox()
                if attempts:
                    # An attempt went out and got no answer; then the authority vanished.
                    outbox.record_retry(entry["key"], "timeout, no answer", now=outbox.clock())
                    outbox.clock = lambda: entry["not_before"] + 10_000
                (self.manager.path(run_id) / "context.md").unlink()
                resolve, text, file = self._network()
                with (patch.object(runner, "_resolve_entity", resolve),
                      patch.object(runner, "_send_message_idempotent", text),
                      patch.object(runner, "_send_file_idempotent", file)):
                    await runner._direct_outbox_once()
                file.assert_not_awaited()
                # Quarantined, not retried; its own history stays exactly as it was.
                state = self._state(entry)
                self.assertEqual(state["state"], "dead_letter")
                self.assertEqual(state["attempts"], attempts)
                self.assertIn("origin unavailable or invalid", state["last_error"])
                # No owner-facing «Не доставлено» for a past that may have been accepted,
                # and no outcome written over the call in the run ledger.
                self.emit.assert_not_called()
                self.assertEqual([row["kind"] for row in self._call_rows(run_id, call_id)],
                                 ["tool_started", "direct_outbox_intent"])
                self.assertTrue((outbox.root / "files" / f"{state['id']}.blob").is_file())


class QuarantineAndNeighbourTests(_JoinScaffold, unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._install()

    async def test_failed_dead_letter_write_holds_the_entry_off_the_network(self):
        digest = "a" * 64
        entry = runner._direct_outbox().prepare_text(
            f"telegram-task:t-hold:{digest}", peer_id=100, text="closed door",
            run_id="schedule:t-hold", call_id=f"occurrence:{digest}",
            purpose="task:email-disabled")
        send = AsyncMock(side_effect=ChatAdminRequiredError("a channel, not a chat"))
        resolve = AsyncMock(return_value=types.SimpleNamespace(id=100))
        with (patch.dict(os.environ, {"PRAXIS_OWNER_ID": "100"}),
              patch.object(runner, "OWNER_ID", 100),
              patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", send),
              patch.object(runner._direct_outbox(), "dead_letter",
                           side_effect=OSError("disk full")) as journal):
            await runner._direct_outbox_once()
            self.assertEqual(send.await_count, 1)
            for _ in range(3):
                await runner._direct_outbox_once()
            self.assertEqual(send.await_count, 1,
                             "не записавшийся dead_letter молча освободил запись для отправки")
            self.assertGreaterEqual(journal.call_count, 4, "сама запись dead_letter не повторяется")
            settled = self._state(entry)
            self.assertEqual((settled["state"], settled["attempts"]), ("retry", 1))
            self.assertIn(entry["key"], runner._DIRECT_OUTBOX_HELD)
        # The journal healed: the entry is closed without one more network attempt.
        await runner._direct_outbox_once()
        state = self._state(entry)
        self.assertEqual(state["state"], "dead_letter")
        self.assertIn("permanent Telegram refusal", state["last_error"])
        self.assertEqual(send.await_count, 1)
        self.assertEqual(runner._DIRECT_OUTBOX_HELD, {})
        self.emit.assert_called_once()
        # One transport attempt exists; even a later permanent refusal must not
        # rewrite its acceptance history into a proven non-delivery.
        self.assertEqual(self.emit.call_args.kwargs["outcome"], "needs_input")

    async def test_held_policy_quarantine_completes_without_a_failure_notice(self):
        candidate = {"key": "synthetic-quiet", "purpose": "tool:send_message",
                     "run_id": "synthetic-run"}
        outbox = Mock()
        outbox.pending.return_value = [candidate]
        outbox.accepted.return_value = []
        outbox.ready.return_value = True
        with (patch.object(runner, "_direct_outbox", return_value=outbox),
              patch.object(runner, "_run_cancel_requested", return_value=False),
              patch.object(agent, "_runs", return_value=Mock()),
              patch.object(agent, "_load_exact_run_channel", return_value=(
                  types.SimpleNamespace(unattended_mail=True), {})),
              patch.object(runner, "_resolve_entity", new_callable=AsyncMock) as resolve,
              patch.object(runner, "_send_message_idempotent", new_callable=AsyncMock) as text,
              patch.object(runner, "_retry_direct_outbox_entry", new_callable=AsyncMock),
              patch.object(runner, "_announce_direct_outbox_dead_letter") as announce):
            outbox.dead_letter.side_effect = OSError("disk full")
            await runner._direct_outbox_once()
            self.assertIn("synthetic-quiet", runner._DIRECT_OUTBOX_HELD)
            outbox.dead_letter.side_effect = None
            await runner._direct_outbox_once()
        self.assertEqual(runner._DIRECT_OUTBOX_HELD, {})
        announce.assert_not_called()
        text.assert_not_awaited()
        resolve.assert_not_awaited()
        self.emit.assert_not_called()

    async def test_one_damaged_attachment_is_closed_alone_and_neighbours_are_sent(self):
        good = self._file_entry(self._create_run("good").run_id, "call-good")
        note = self._text_entry(self._create_run("text").run_id, "call-text")
        bad = self._file_entry(self._create_run("bad").run_id, "call-bad")
        Path(bad["payload"]["staged_path"]).write_bytes(b"tampered bytes")
        resolve, text, file = self._network()
        # The neighbours' own authority is proven by DirectAuthorityJoinTests; here the
        # question is only whether one damaged attachment may stop them.
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file),
              patch.object(agent, "direct_outbox_prepared", return_value=True),
              patch.object(agent, "run_direct_outbox_accepted", return_value=True),
              patch.object(runner, "OWNER_ID", 0),
              patch.object(runner, "_announce_direct_outbox_dead_letter", return_value=True) as announce):
            await runner._direct_outbox_once()
            self.assertEqual(self._state(good)["state"], "accepted")
            self.assertEqual(self._state(note)["state"], "accepted")
            text.assert_awaited_once()
            file.assert_awaited_once()
            retired = self._state(bad)
            self.assertEqual(retired["state"], "dead_letter")
            self.assertIn("staged attachment failed verification", retired["last_error"])
            announce.assert_called_once()
            self.assertEqual(announce.call_args.args[0]["key"], bad["key"])
            await runner._direct_outbox_once()
            announce.assert_called_once()
            text.assert_awaited_once()
            file.assert_awaited_once()

    async def test_one_unreadable_journal_stops_neither_sends_nor_receipt_reconciliation(self):
        entry = self._text_entry(self._create_run("neighbour").run_id, "call-neighbour")
        settled = self._text_entry(self._create_run("settled").run_id, "call-settled")
        runner._direct_outbox().mark_accepted(
            settled["key"], message_id=77, random_id=settled["random_id"])
        # One record the store cannot read at all: a "journal" that is not a readable file.
        (runner._direct_outbox().entries_dir / f"outbox-{'f' * 64}.jsonl").mkdir()
        self.assertEqual(
            {row["key"] for row in runner._direct_outbox().pending(
                due_only=False, verify_files=False, skip_unreadable=True)},
            {entry["key"]},
        )
        self.assertEqual(
            {row["key"] for row in runner._direct_outbox().accepted(skip_unreadable=True)},
            {settled["key"]},
        )
        resolve, text, file = self._network()
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(agent, "direct_outbox_prepared", return_value=True),
              patch.object(agent, "run_direct_outbox_accepted", return_value=True)):
            await runner._direct_outbox_once()
            await runner._direct_outbox_once()
        self.assertEqual(self._state(entry)["state"], "accepted")
        text.assert_awaited_once()
        # The receipt pass at the end of the scan is not a hostage of that neighbour either.
        self.assertIn(settled["key"], runner._DIRECT_OUTBOX_RECONCILED)
        self.assertIn(entry["key"], runner._DIRECT_OUTBOX_RECONCILED)

    async def test_silent_enumerator_sends_nothing_blind(self):
        entry = self._text_entry(self._create_run("blind").run_id, "call-blind")
        resolve, text, file = self._network()
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner._direct_outbox(), "pending",
                           side_effect=TimeoutError("Telegram outbox is busy"))):
            await runner._direct_outbox_once()
        text.assert_not_awaited()
        self.assertEqual(self._state(entry)["state"], "pending")
        # A busy store answers nothing to the receipt pass either: no exception escapes.
        settled = self._text_entry(self._create_run("settled-blind").run_id, "call-settled-blind")
        runner._direct_outbox().mark_accepted(
            settled["key"], message_id=78, random_id=settled["random_id"])
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner._direct_outbox(), "pending",
                           side_effect=TimeoutError("Telegram outbox is busy")),
              patch.object(runner._direct_outbox(), "accepted",
                           side_effect=TimeoutError("Telegram outbox is busy"))):
            await runner._direct_outbox_once()
        self.assertNotIn(settled["key"], runner._DIRECT_OUTBOX_RECONCILED)


class RecoveryDoorTests(_JoinScaffold, unittest.IsolatedAsyncioTestCase):
    """Восстановление и гонка отмены: что вправе начать отправку, а что нет.

    Часы журнала ящика — единственный хозяин повтора попытки без квитанции: тот же
    random_id, своя отсрочка. Resume, прямой вызов и поздний снимок записи не
    обгоняют их; отмена хода, замеченная в последний момент, закрывает запись без
    сети. Принятое остаётся принятым.
    """

    async def asyncSetUp(self):
        self._install()

    def _due(self, entry: dict) -> None:
        """The journal's own clock moves past the deadline the failed attempt recorded."""
        row = runner._direct_outbox().get(entry["key"], verify_file=False)
        runner._direct_outbox().clock = lambda: row["next_attempt_at"] + 1

    async def _unconfirmed(self, kind: str, label: str) -> dict:
        context = self._create_run(label)
        call_id = f"call-{label}"
        entry = (self._text_entry(context.run_id, call_id) if kind == "text"
                 else self._file_entry(context.run_id, call_id))
        outbox = runner._direct_outbox()
        outbox.record_retry(entry["key"], "timeout, no answer", now=outbox.clock())
        return entry

    async def test_unconfirmed_attempt_waits_for_the_journal_deadline(self):
        for kind in ("text", "file"):
            with self.subTest(kind=kind):
                entry = await self._unconfirmed(kind, f"deadline-{kind}")
                resolve, text, file = self._network()
                for entity in (resolve.return_value, None):
                    with (patch.object(runner, "_resolve_entity", resolve),
                          patch.object(runner, "_send_message_idempotent", text),
                          patch.object(runner, "_send_file_idempotent", file)):
                        with self.assertRaises(agent.DurableSideEffectPending):
                            await runner._send_direct_outbox_entry(dict(entry), entity=entity)
                text.assert_not_awaited()
                file.assert_not_awaited()
                self.assertEqual(self._state(entry)["attempts"], 1,
                                 "удержание до срока — не попытка в журнале")
                # Срок пришёл — уходит тот же random_id, что был у намерения.
                self._due(entry)
                with (patch.object(runner, "_resolve_entity", resolve),
                      patch.object(runner, "_send_message_idempotent", text),
                      patch.object(runner, "_send_file_idempotent", file)):
                    accepted = await runner._send_direct_outbox_entry(dict(entry), entity=None)
                wire = text if kind == "text" else file
                self.assertEqual(accepted["state"], "accepted")
                wire.assert_awaited_once()
                self.assertEqual(wire.await_args.kwargs["random_id"], entry["random_id"])

    async def test_replay_of_an_unconfirmed_attempt_is_left_to_the_outbox_clock(self):
        entry = await self._unconfirmed("text", "replay-held")
        self._due(entry)  # срок пришёл: различается только тот, кто просит отправить
        replay = {"run_id": entry["run_id"], "call_id": entry["call_id"],
                  "tool": "send_message", "idempotency_key": entry["key"],
                  "replay": "idempotency_key"}
        resolve, text, file = self._network()
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            with patch.object(agent, "current_tool_execution", return_value=replay):
                with self.assertRaises(agent.DurableSideEffectPending):
                    await runner._send_direct_outbox_entry(dict(entry), entity=resolve.return_value)
                with self.assertRaises(agent.DurableSideEffectPending):
                    await runner._send_direct_outbox_entry(dict(entry))
                # Ни одной попытки в журнале: повтор вызова после рестарта — законная
                # первая отправка этого намерения.
                fresh = self._text_entry(entry["run_id"], "call-replay-fresh")
                accepted = await runner._send_direct_outbox_entry(
                    dict(fresh), entity=resolve.return_value)
                self.assertEqual(accepted["state"], "accepted")
            text.reset_mock()
            # Часы ящика отправляют и ту запись — тем же random_id.
            accepted = await runner._send_direct_outbox_entry(dict(entry))
        self.assertEqual(accepted["state"], "accepted")
        text.assert_awaited_once()
        self.assertEqual(text.await_args.kwargs["random_id"], entry["random_id"])
        self.assertEqual(self._state(entry)["attempts"], 1)

    async def test_in_doubt_run_holds_its_entry_without_spending_an_attempt(self):
        context = self._create_run("in-doubt-door")
        call_id = "call-in-doubt-door"
        entry = self._text_entry(context.run_id, call_id)
        self.manager.transition(
            context.run_id, "in_doubt", expected="running", reason="synthetic unknown outcome")
        state = agent.direct_outbox_call_state(dict(entry))
        self.assertEqual((state["admitted"], state["closed"]), (False, False))
        self.assertIn("in_doubt", state["reason"])
        resolve, text, file = self._network()
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            with self.assertRaises(agent.DurableSideEffectPending):
                await runner._send_direct_outbox_entry(dict(entry), entity=resolve.return_value)
            await runner._direct_outbox_once()
            await runner._direct_outbox_once()
        text.assert_not_awaited()
        # Удержание: запись ждёт, попытки не тратятся, владельцу ничего не приписано.
        self.assertEqual((self._state(entry)["state"], self._state(entry)["attempts"]),
                         ("pending", 0))
        self.emit.assert_not_called()
        self.assertEqual(self._status(context.run_id), "in_doubt")
        # Сведение решает: «не было эффекта» закрывает вызов — отправки больше не бывает.
        self.manager.resolve_in_doubt(
            context.run_id, call_id, "not_applied", evidence={"chat": "checked by owner"},
            reason="owner checked the chat", actor="test")
        self.assertTrue(agent.direct_outbox_call_state(dict(entry))["closed"])

    async def test_cancel_between_the_checks_and_the_wire_sends_nothing(self):
        real_prepared = agent.direct_outbox_prepared
        for number, moment in enumerate(("during the proof read", "during the address resolve")):
            with self.subTest(moment=moment):
                context = self._create_run(f"cancel-race-{number}")
                call_id = f"call-race-{number}"

                def interrupt():
                    self.manager.request_cancel(
                        context.run_id, actor="desk:owner", reason="прервано из окна")

                if moment == "during the proof read":
                    def prepared(row):
                        answer = real_prepared(row)
                        interrupt()
                        return answer
                    first = patch.object(agent, "direct_outbox_prepared", side_effect=prepared)
                    second = patch.object(runner, "_resolve_entity", AsyncMock(
                        return_value=types.SimpleNamespace(id=100)))
                else:
                    async def resolved(peer_id):
                        interrupt()
                        return types.SimpleNamespace(id=100)
                    first = patch.object(runner, "_resolve_entity", resolved)
                    second = contextlib.nullcontext()
                entry = self._text_entry(context.run_id, call_id)
                resolve, text, file = self._network()
                with (first, second,
                      patch.object(runner, "_send_message_idempotent", text),
                      patch.object(runner, "_send_file_idempotent", file)):
                    if moment == "during the address resolve":
                        with self.assertRaises(agent.DurableSideEffectPending):
                            await runner._send_direct_outbox_entry(dict(entry))
                    else:
                        retired = await runner._send_direct_outbox_entry(dict(entry))
                text.assert_not_awaited()
                file.assert_not_awaited()
                if moment == "during the address resolve":
                    # The final door proved that no mutating RPC happened. Release
                    # the attempt without charging the failure budget.
                    state = self._state(entry)
                    self.assertEqual((state["state"], state["attempts"]),
                                     ("pending", 0))
                    self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)
                    self.assertEqual(self._status(context.run_id), "paused")
                    await runner._direct_outbox_once()
                    self.assertEqual(self._state(entry)["state"], "dead_letter")
                    continue
                self.assertEqual((retired["state"], retired["attempts"]),
                                 ("dead_letter", 0))
                self.assertEqual(self._state(entry)["last_error"],
                                 "cancelled by owner before acceptance")
                # К сети не подходили — отказ доказанный: вызов закрыт, владельцу сказано.
                self.emit.assert_called_once()
                self.assertEqual(self.emit.call_args.kwargs["outcome"], "failure")
                self.assertIn("tool_failed",
                              [row["kind"] for row in self._call_rows(context.run_id, call_id)])
                self.emit.reset_mock()
                # ...и авторизованная отмена не ждёт вечно.
                self.manager.request_cancel(context.run_id, actor="desk:owner",
                                            reason="прервано из окна")
                self.assertEqual(self._status(context.run_id), "cancelled")

    async def _assert_unreadable_final_authority_holds(self, failure, label):
        real_prepared = agent.direct_outbox_prepared
        context = self._create_run(label)
        call_id = f"call-{label}"
        entry = self._text_entry(context.run_id, call_id)
        calls = 0

        def prepared(row):
            nonlocal calls
            calls += 1
            if calls % 2 == 0:
                raise failure
            return real_prepared(row)

        resolve, text, file = self._network()
        with (patch.object(agent, "direct_outbox_prepared", side_effect=prepared),
              patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            await runner._direct_outbox_once()
            await runner._direct_outbox_once()
        text.assert_not_awaited()
        file.assert_not_awaited()
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
        self.assertEqual(calls, 4)
        self.emit.assert_not_called()
        self.assertEqual(self._status(context.run_id), "running")

    async def test_unreadable_proof_at_the_final_door_holds_without_an_attempt(self):
        await self._assert_unreadable_final_authority_holds(
            OSError("synthetic proof read failure"), "final-proof")

    async def test_unreadable_origin_at_the_final_door_holds_without_an_attempt(self):
        await self._assert_unreadable_final_authority_holds(
            agent.TelegramRecoveryRefusal("synthetic origin read failure"), "final-origin")

    async def test_late_acceptance_is_returned_at_the_door_without_a_second_send(self):
        entry = self._text_entry(self._create_run("late-acceptance").run_id, "call-late")
        stale = dict(entry)  # снимок «ещё pending» у того, кто опоздал к отправке
        resolve, text, file = self._network()
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            accepted = await runner._send_direct_outbox_entry(
                dict(entry), entity=resolve.return_value)
            # Другой путь взялся за ту же запись, когда её уже приняли в первом.
            returned = await runner._send_direct_outbox_entry(
                dict(stale), entity=resolve.return_value)
        self.assertEqual(accepted["state"], "accepted")
        text.assert_awaited_once()
        self.assertEqual(returned["receipt"], accepted["receipt"])
        self.assertEqual(self._state(entry)["state"], "accepted")

    async def test_late_acceptance_keeps_its_receipt_when_the_run_is_cancelled(self):
        context = self._create_run("late-acceptance-cancel")
        call_id = "call-late-cancel"
        entry = self._text_entry(context.run_id, call_id)
        stale = dict(entry)
        resolve, text, file = self._network()
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            accepted = await runner._send_direct_outbox_entry(
                dict(entry), entity=resolve.return_value)
            # Отмена пришла после приёмки; путь со старым снимком всё ещё считает
            # запись pending.
            self.manager.request_cancel(context.run_id, actor="desk:owner",
                                        reason="прервано из окна")
            self.assertEqual(stale["state"], "pending")
            returned = await runner._send_direct_outbox_entry(
                dict(stale), entity=resolve.return_value)
        text.assert_awaited_once()
        self.assertEqual(returned["receipt"], accepted["receipt"])
        self.assertEqual(self._state(entry)["state"], "accepted")
        # Принятое не объявляется мёртвым — ни владельцу, ни леджеру прогона.
        self.emit.assert_not_called()
        rows = self._call_rows(context.run_id, call_id)
        self.assertNotIn("tool_failed", [row["kind"] for row in rows])
        self.assertNotIn("direct_outbox_dead_letter", [row["kind"] for row in rows])

    async def test_cancel_at_the_last_async_step_before_the_wire_sends_nothing(self):
        context = self._create_run("cancel-last-async")
        call_id = "call-last-async"
        entry = self._text_entry(context.run_id, call_id)

        async def text(_entity, _body, **kwargs):
            self.manager.request_cancel(
                context.run_id, actor="desk:owner", reason="прервано из окна")
            await kwargs["before_send"]()
            raise AssertionError("network reached after cancellation")

        with patch.object(runner, "_send_message_idempotent", side_effect=text):
            with self.assertRaises(agent.DurableSideEffectPending):
                await runner._send_direct_outbox_entry(
                    dict(entry), entity=types.SimpleNamespace(id=100))
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
        self.assertFalse(agent.direct_outbox_acceptance_unknown(state))
        self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)
        await runner._direct_outbox_once()
        self.assertEqual(self._state(entry)["state"], "dead_letter")

    async def test_stale_attempt_cannot_pass_final_door_for_in_flight_successor(self):
        context = self._create_run("stale-before-send")
        entry = self._text_entry(context.run_id, "call-stale-before-send")
        outbox = runner._direct_outbox()
        attempt_a = outbox.begin_attempt(entry["key"])
        attempt_b = dict(attempt_a, attempt_event_id="synthetic-successor-attempt-b")

        with patch.object(runner, "_journal_row", new=AsyncMock(return_value=attempt_b)):
            with self.assertRaises(agent.DurableSideEffectPending):
                await runner._final_direct_outbox_door(
                    entry, entry["purpose"], expected=entry,
                    attempt_event_id=attempt_a["attempt_event_id"])
            passed = await runner._final_direct_outbox_door(
                entry, entry["purpose"], expected=entry,
                attempt_event_id=attempt_b["attempt_event_id"])

        self.assertEqual(passed["attempt_event_id"], attempt_b["attempt_event_id"])
        self.assertEqual(self._state(entry)["attempt_event_id"],
                         attempt_a["attempt_event_id"])
        self.assertEqual(outbox.dead_letters(), ())

    async def test_attempt_replaced_during_final_proof_wait_cannot_send(self):
        for stage in ("during_proof", "already_due", "successor"):
            with self.subTest(stage=stage):
                context = self._create_run(f"stale-during-proof-{stage}")
                entry = self._text_entry(context.run_id, f"call-stale-{stage}")
                outbox = runner._direct_outbox()
                key = entry["key"]
                prove = runner._require_direct_outbox_proof
                at_wire_door = False
                switched = []
                wire = AsyncMock(return_value=(types.SimpleNamespace(id=92), entry["random_id"]))

                def replace_attempt():
                    retry = outbox.record_retry(key, "retired attempt A", retry_after_seconds=0)
                    switched.append(outbox.begin_attempt(key) if stage == "successor" else retry)

                def proof(row, *, final=False):
                    if final and at_wire_door and stage != "already_due":
                        # The final door already read attempt A and is awaiting this proof.
                        self.assertEqual(row["state"], "in_flight")
                        replace_attempt()
                    return prove(row, final=final)

                async def transport(*_args, **kwargs):
                    nonlocal at_wire_door
                    at_wire_door = True
                    if stage == "already_due":
                        replace_attempt()  # Ordinary ready() would let stale A through.
                    await kwargs["before_send"]()
                    return await wire()

                with (patch.object(runner, "_require_direct_outbox_proof", side_effect=proof),
                      patch.object(runner, "_send_message_idempotent", side_effect=transport)):
                    with self.assertRaises(agent.DurableSideEffectPending):
                        await runner._send_direct_outbox_entry(entry, entity=100)
                wire.assert_not_awaited()
                self.assertEqual(len(switched), 1)
                current = self._state(entry)
                self.assertEqual((current["state"], current["attempt_event_id"], current["attempts"]),
                                 (switched[0]["state"], switched[0]["attempt_event_id"], 1))

    async def test_external_cancellation_durably_recovers_on_the_next_scan(self):
        for stage in ("pre_wire", "result"):
            with self.subTest(stage=stage):
                context = self._create_run(f"external-cancel-{stage}")
                entry = self._text_entry(context.run_id, f"call-external-cancel-{stage}")
                outbox = runner._direct_outbox()
                key = entry["key"]
                waiting = asyncio.Event()
                release = asyncio.Event()
                wire = []

                async def transport(*_args, **kwargs):
                    if stage == "result":
                        await kwargs["before_send"]()
                        wire.append(kwargs["random_id"])
                    waiting.set()
                    await release.wait()
                    raise AssertionError("cancelled coroutine resumed")

                with (patch.object(runner, "_send_message_idempotent", side_effect=transport) as send,
                      patch.object(outbox, "recover_attempt", side_effect=OSError("retry write unavailable"))):
                    # Task.cancel is what FutureHandle's cancelled future propagates
                    # to the transport coroutine; no run-control request is written.
                    task = asyncio.create_task(runner._send_direct_outbox_entry(entry, entity=100))
                    await asyncio.wait_for(waiting.wait(), 5)
                    in_flight = self._state(entry)
                    self.assertEqual(in_flight["state"], "in_flight")
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    with patch.object(outbox, "ready", return_value=False):
                        await runner._direct_outbox_once()
                    self.assertEqual(self._state(entry)["state"], "in_flight")
                    send.assert_awaited_once()

                with patch.object(outbox, "ready", return_value=False):
                    await runner._direct_outbox_once()
                self.assertEqual(wire, [entry["random_id"]] if stage == "result" else [])
                recovered = self._state(entry)
                self.assertEqual((recovered["state"], recovered["attempts"]),
                                 ("retry", 1) if stage == "result" else ("pending", 0))
                self.assertEqual(recovered["random_id"], in_flight["random_id"])
                self.assertEqual(recovered["attempt_event_id"], in_flight["attempt_event_id"])
                if stage == "result":
                    self.assertIn("unknown", recovered["last_error"])
                    self.assertTrue(agent.direct_outbox_acceptance_unknown(recovered))
                self.assertNotIn(key, runner._DIRECT_OUTBOX_RECOVERY)

    async def test_external_prewire_cancel_releases_at_attempt_limit(self):
        outbox = runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
            self.base / "external-cancel-at-limit", max_attempts=1)
        entry = self._text_entry(self._create_run("external-cancel-at-limit").run_id,
                                 "call-external-cancel-at-limit")
        waiting = asyncio.Event()

        async def transport(*args, **kwargs):
            waiting.set()
            await asyncio.Future()  # cancelled before before_send

        with patch.object(runner, "_send_message_idempotent", side_effect=transport) as send:
            task = asyncio.create_task(runner._send_direct_outbox_entry(entry, entity=100))
            await asyncio.wait_for(waiting.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self._state(entry)["state"], "in_flight")
        send.assert_awaited_once()

        # Observe settlement without letting a new eligible send mask the release.
        with patch.object(outbox, "ready", return_value=False):
            await runner._direct_outbox_once()
        self.assertEqual((self._state(entry)["state"], self._state(entry)["attempts"]), ("pending", 0))
        self.assertFalse(outbox.dead_letters())
        self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)

    async def test_external_cancellation_does_not_lose_journal_worker_results(self):
        for stage in ("begin", "receipt", "failed_receipt"):
            with self.subTest(stage=stage):
                context = self._create_run(f"external-cancel-worker-{stage}")
                entry = self._text_entry(context.run_id, f"call-cancel-worker-{stage}")
                outbox = runner._direct_outbox()
                to_thread = asyncio.to_thread
                waiting, release, written = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def delayed_worker(func, /, *args, **kwargs):
                    if stage == "begin" and func == outbox.begin_attempt:
                        result = await to_thread(func, *args, **kwargs)
                    elif stage == "begin" or getattr(func, "__name__", "") != "persist_receipt":
                        return await to_thread(func, *args, **kwargs)
                    waiting.set()
                    await release.wait()
                    try:
                        if stage == "failed_receipt":
                            raise OSError("receipt could not be persisted")
                        return result if stage == "begin" else await to_thread(func, *args, **kwargs)
                    finally:
                        written.set()

                async def transport(*_args, **kwargs):
                    await kwargs["before_send"]()
                    return types.SimpleNamespace(id=92), kwargs["random_id"]

                with (patch.object(asyncio, "to_thread", side_effect=delayed_worker),
                      patch.object(runner, "_resolve_entity", new_callable=AsyncMock) as resolve,
                      patch.object(runner, "_send_message_idempotent", side_effect=transport) as send):
                    sending = asyncio.create_task(runner._send_direct_outbox_entry(entry, entity=100))
                    await asyncio.wait_for(waiting.wait(), 5)
                    sending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await sending
                    self.assertEqual(self._state(entry)["state"], "in_flight")
                    release.set()
                    await asyncio.wait_for(written.wait(), 1)
                    await asyncio.sleep(0)  # let the completed worker's callback register recovery
                    with patch.object(outbox, "ready", return_value=False):
                        await runner._direct_outbox_once()
                    resolve.assert_not_awaited()
                    self.assertEqual(send.await_count, int(stage != "begin"))
                    state = self._state(entry)
                    expected = {"begin": ("pending", 0), "receipt": ("accepted", 0),
                                "failed_receipt": ("retry", 1)}
                    self.assertEqual((state["state"], state["attempts"]), expected[stage])
                    self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)

    async def test_defer_during_transport_preparation_holds_text_and_file(self):
        for kind in ("text", "file"):
            with self.subTest(kind=kind):
                context = self._create_run(f"defer-during-preparation-{kind}")
                call_id = f"call-defer-during-preparation-{kind}"
                entry = (self._text_entry(context.run_id, call_id) if kind == "text"
                         else self._file_entry(context.run_id, call_id))
                outbox = runner._direct_outbox()

                async def prepare(*_args, **kwargs):
                    outbox.record_retry(
                        entry["key"], "defer assigned during transport preparation",
                        retry_after_seconds=60, now=outbox.clock())
                    await kwargs["before_send"]()
                    raise AssertionError("network reached before the new retry deadline")

                resolve = AsyncMock(return_value=types.SimpleNamespace(id=100))
                text = AsyncMock(side_effect=prepare if kind == "text" else None)
                file = AsyncMock(side_effect=prepare if kind == "file" else None)
                with (patch.object(runner, "_resolve_entity", resolve),
                      patch.object(runner, "_send_message_idempotent", text),
                      patch.object(runner, "_send_file_idempotent", file)):
                    with self.assertRaises(agent.DurableSideEffectPending) as held:
                        await runner._send_direct_outbox_entry(dict(entry))
                self.assertIn("retry deadline not reached", str(held.exception))
                state = self._state(entry)
                self.assertEqual((state["state"], state["attempts"]), ("retry", 1))
                self.assertGreater(state["next_attempt_at"], outbox.clock())

    async def test_cancelled_return_does_not_reconcile_as_late_acceptance(self):
        context = self._create_run("cancel-scan-reconcile")
        call_id = "call-cancel-scan-reconcile"
        entry = self._text_entry(context.run_id, call_id)

        async def text(_entity, _body, **kwargs):
            self.manager.request_cancel(
                context.run_id, actor="desk:owner", reason="прервано из окна")
            await kwargs["before_send"]()
            raise AssertionError("network reached after cancellation")

        journal = Mock()
        with (patch.object(runner, "_resolve_entity", AsyncMock(
                      return_value=types.SimpleNamespace(id=100))),
              patch.object(runner, "_send_message_idempotent", side_effect=text),
              patch.object(runner, "_send_file_idempotent", new_callable=AsyncMock),
              patch.object(agent, "tool_journal", journal)):
            await runner._direct_outbox_once()
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
        self.assertFalse(agent.direct_outbox_acceptance_unknown(state))
        self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)
        await runner._direct_outbox_once()
        self.assertEqual(self._state(entry)["state"], "dead_letter")
        journal.assert_not_called()

    async def test_final_journal_lock_timeout_holds_without_an_attempt(self):
        context = self._create_run("final-journal-lock")
        entry = self._text_entry(context.run_id, "call-final-journal-lock")
        real_journal_row = runner._journal_row
        calls = 0

        async def journal_row(key):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise TimeoutError("Telegram outbox is busy")
            return await real_journal_row(key)

        resolve, text, file = self._network()
        with (patch.object(runner, "_journal_row", side_effect=journal_row),
              patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            await runner._direct_outbox_once()
        self.assertEqual(calls, 2)
        text.assert_not_awaited()
        file.assert_not_awaited()
        self.assertEqual((self._state(entry)["state"], self._state(entry)["attempts"]),
                         ("pending", 0))

    def _blocked_raw_client(self):
        from telethon.tl.types import InputPeerUser

        class Client:
            def __init__(self):
                self.started = asyncio.Event()
                self.release = asyncio.Event()
                self.requests = []

            async def get_input_entity(self, entity):
                return InputPeerUser(entity.id, 0)

            async def _parse_message_text(self, message, parse_mode):
                return message, []

            async def __call__(self, request):
                self.requests.append(request)
                self.started.set()
                await self.release.wait()
                return object()

            def _get_response_message(self, request, response, input_entity):
                return types.SimpleNamespace(id=991)

        return Client()

    async def test_wire_attempt_survives_cancel_and_accepts_consistently(self):
        context = self._create_run("in-flight-cancel")
        call_id = "call-in-flight-cancel"
        entry = self._text_entry(context.run_id, call_id)
        client = self._blocked_raw_client()
        with (patch.object(runner, "client", client),
              patch.object(agent, "project_direct_outbox_acceptance", return_value=True)):
            sending = asyncio.create_task(runner._send_direct_outbox_entry(
                dict(entry), entity=types.SimpleNamespace(id=100)))
            await asyncio.wait_for(client.started.wait(), 1)
            at_wire = self._state(entry)
            self.manager.request_cancel(
                context.run_id, actor="desk:owner", reason="прервано из окна")
            await runner._direct_outbox_once()
            after_cancel = self._state(entry)
            client.release.set()
            accepted = await asyncio.wait_for(sending, 1)
            await runner._direct_outbox_once()

        self.assertEqual(at_wire["state"], "in_flight")
        self.assertTrue(agent.direct_outbox_acceptance_unknown(at_wire))
        self.assertEqual(after_cancel["state"], "in_flight")
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(accepted["receipt"]["message_id"], 991)
        self.assertEqual(self._status(context.run_id), "cancelled")
        rows = self._call_rows(context.run_id, call_id)
        self.assertNotIn("tool_failed", [row["kind"] for row in rows])
        self.assertTrue(any(row.get("kind") == "tool_result"
                            and row.get("name") == "send_message" for row in rows))
        self.emit.assert_not_called()

    async def test_crash_during_wire_attempt_recovers_as_unknown_retry(self):
        context = self._create_run("in-flight-crash")
        entry = self._text_entry(context.run_id, "call-in-flight-crash")
        client = self._blocked_raw_client()
        with patch.object(runner, "client", client):
            sending = asyncio.create_task(runner._send_direct_outbox_entry(
                dict(entry), entity=types.SimpleNamespace(id=100)))
            await asyncio.wait_for(client.started.wait(), 1)
            at_wire = self._state(entry)
            reopened = telegram_outbox.TelegramOutbox(self.base / "outbox")
            runner._DIRECT_OUTBOX = reopened
            recovered = self._state(entry)
            with patch.object(agent, "current_tool_execution", return_value={
                    "run_id": context.run_id, "call_id": entry["call_id"],
                    "tool": "send_message", "replay": "idempotency_key"}):
                replay_held = runner._replay_holds_unconfirmed(recovered)
            client.release.set()
            accepted = await asyncio.wait_for(sending, 1)

        self.assertEqual(at_wire["state"], "in_flight")
        self.assertTrue(agent.direct_outbox_acceptance_unknown(at_wire))
        self.assertEqual((recovered["state"], recovered["attempts"]), ("retry", 1))
        self.assertTrue(agent.direct_outbox_acceptance_unknown(recovered))
        self.assertTrue(replay_held)
        self.assertEqual(accepted["state"], "accepted")

    async def test_final_journal_oserror_holds_without_an_attempt(self):
        context = self._create_run("final-journal-oserror")
        entry = self._text_entry(context.run_id, "call-final-journal-oserror")
        real_journal_row = runner._journal_row
        calls = 0

        async def journal_row(key):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic local journal read failure")
            return await real_journal_row(key)

        resolve, text, file = self._network()
        with (patch.object(runner, "_journal_row", side_effect=journal_row),
              patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            await runner._direct_outbox_once()
        self.assertEqual(calls, 2)
        text.assert_not_awaited()
        file.assert_not_awaited()
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
        self.assertEqual(runner._direct_outbox().dead_letters(), ())

    async def test_directory_fsync_failure_makes_attempt_durability_uncertain(self):
        context = self._create_run("attempt-directory-fsync")
        entry = self._text_entry(context.run_id, "call-attempt-directory-fsync")
        outbox = runner._direct_outbox()
        real_open, real_fsync = telegram_outbox.os.open, telegram_outbox.os.fsync
        directory_fds = set()

        def open_with_directory_tracking(path, flags, *args):
            fd = real_open(path, flags, *args)
            if str(path) == str(outbox.entries_dir):
                directory_fds.add(fd)
            return fd

        def fail_directory_fsync(fd):
            if fd in directory_fds:
                raise OSError("synthetic entries directory fsync failure")
            return real_fsync(fd)

        with (patch.object(telegram_outbox.os, "open", side_effect=open_with_directory_tracking),
              patch.object(telegram_outbox.os, "fsync", side_effect=fail_directory_fsync)):
            with self.assertRaises(telegram_outbox.TelegramOutboxAttemptWriteError):
                outbox.begin_attempt(entry["key"])

    async def test_attempt_precedes_text_and_file_sending_transport(self):
        context = self._create_run("attempt-before-any-wire")
        text_entry = self._text_entry(context.run_id, "call-attempt-before-resolve")
        observed = []

        async def resolve(_peer):
            state = self._state(text_entry)
            observed.append(("resolve", state["state"], state["attempts"]))
            return types.SimpleNamespace(id=100)

        async def text_transport(*args, **kwargs):
            state = self._state(text_entry)
            observed.append(("text_transport", state["state"], state["attempts"]))
            return types.SimpleNamespace(id=91), int(text_entry["random_id"])

        with (patch.object(runner, "_resolve_entity", side_effect=resolve),
              patch.object(runner, "_send_message_idempotent", text_transport)):
            await runner._send_direct_outbox_entry(dict(text_entry))

        file_entry = self._file_entry(context.run_id, "call-attempt-before-upload")

        async def file_transport(*args, **kwargs):
            state = self._state(file_entry)
            observed.append(("file_transport", state["state"], state["attempts"]))
            return types.SimpleNamespace(id=94), int(file_entry["random_id"])

        with patch.object(runner, "_send_file_idempotent", side_effect=file_transport):
            await runner._send_direct_outbox_entry(
                dict(file_entry), entity=types.SimpleNamespace(id=100))
        # Cold recovery must reserve the durable attempt before even the
        # network-capable entity lookup. Final authority/cancel still run at
        # before_send immediately before the mutating transport.
        self.assertEqual(observed, [("resolve", "in_flight", 0),
                                    ("text_transport", "in_flight", 0),
                                    ("file_transport", "in_flight", 0)])

    async def test_defer_between_final_door_and_attempt_is_atomic(self):
        context = self._create_run("defer-at-attempt")
        entry = self._text_entry(context.run_id, "call-defer-at-attempt")
        outbox = runner._direct_outbox()
        real_final = runner._final_direct_outbox_door
        wire = False

        async def final_door(entry, purpose, *, expected=None, attempt_event_id=""):
            result = await real_final(
                entry, purpose, expected=expected, attempt_event_id=attempt_event_id)
            if expected is None:
                outbox.record_retry(
                    entry["key"], "defer between final door and attempt",
                    retry_after_seconds=60, now=outbox.clock())
            return result

        async def text(_entity, _body, **kwargs):
            nonlocal wire
            await kwargs["before_send"]()
            wire = True
            return types.SimpleNamespace(id=92), entry["random_id"]

        with (patch.object(runner, "_final_direct_outbox_door", side_effect=final_door),
              patch.object(runner, "_send_message_idempotent", side_effect=text)):
            with self.assertRaises(agent.DurableSideEffectPending):
                await runner._send_direct_outbox_entry(
                    dict(entry), entity=types.SimpleNamespace(id=100))
        self.assertFalse(wire)
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("retry", 1))
        self.assertGreater(state["next_attempt_at"], outbox.clock())

    async def test_direct_cancel_of_in_flight_attempt_stays_unknown(self):
        context = self._create_run("in-flight-direct-cancel")
        call_id = "call-in-flight-direct-cancel"
        entry = self._text_entry(context.run_id, call_id)
        client = self._blocked_raw_client()
        with (patch.object(runner, "client", client),
              patch.object(agent, "project_direct_outbox_acceptance", return_value=True)):
            sending = asyncio.create_task(runner._send_direct_outbox_entry(
                dict(entry), entity=types.SimpleNamespace(id=100)))
            await asyncio.wait_for(client.started.wait(), 1)
            self.manager.request_cancel(
                context.run_id, actor="desk:owner", reason="прервано из окна")
            direct_error = None
            try:
                await runner._send_direct_outbox_entry(
                    dict(entry), entity=types.SimpleNamespace(id=100))
            except Exception as exc:
                direct_error = exc
            after_cancel = self._state(entry)
            client.release.set()
            accepted = await asyncio.wait_for(sending, 1)
            await runner._direct_outbox_once()

        self.assertIsInstance(direct_error, agent.DurableSideEffectPending)
        self.assertEqual(after_cancel["state"], "in_flight")
        self.assertTrue(agent.direct_outbox_acceptance_unknown(after_cancel))
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(self._status(context.run_id), "cancelled")
        self.assertNotIn("tool_failed", [row["kind"] for row in
                                         self._call_rows(context.run_id, call_id)])
        self.emit.assert_not_called()

    async def test_first_journal_read_and_ready_errors_hold_without_attempt(self):
        for stage in ("read", "ready"):
            with self.subTest(stage=stage):
                context = self._create_run(f"first-{stage}-error")
                runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
                    self.base / f"outbox-first-{stage}-error")
                outbox = runner._direct_outbox()
                entry = self._text_entry(context.run_id, f"call-first-{stage}-error")
                resolve, text, file = self._network()
                patches = [patch.object(runner, "_resolve_entity", resolve),
                           patch.object(runner, "_send_message_idempotent", text),
                           patch.object(runner, "_send_file_idempotent", file)]
                if stage == "read":
                    patches.append(patch.object(
                        runner, "_journal_row",
                        side_effect=OSError("first local journal read failed")))
                else:
                    patches.append(patch.object(
                        outbox, "ready",
                        side_effect=[True, OSError("first direct ready failed")]))
                with contextlib.ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    await runner._direct_outbox_once()
                text.assert_not_awaited()
                file.assert_not_awaited()
                state = self._state(entry)
                self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
                self.assertEqual(outbox.dead_letters(), ())

    async def test_final_door_read_error_recovers_own_attempt_before_wire(self):
        for stage in ("cold_entity", "before_send"):
            with self.subTest(stage=stage):
                runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
                    self.base / f"outbox-prewrite-read-{stage}")
                context = self._create_run(f"prewrite-read-{stage}")
                entry = self._text_entry(context.run_id, f"call-prewrite-read-{stage}")
                outbox = runner._direct_outbox()
                real_state = outbox._state_for_key_locked
                fail_next_read = False
                wire = False

                def state_for_key(key):
                    nonlocal fail_next_read
                    if fail_next_read:
                        fail_next_read = False
                        raise OSError("local journal read failed after durable attempt")
                    return real_state(key)

                async def resolve(_peer):
                    nonlocal fail_next_read
                    fail_next_read = True
                    return types.SimpleNamespace(id=100)

                async def text(_entity, _body, **kwargs):
                    nonlocal fail_next_read, wire
                    if stage == "before_send":
                        fail_next_read = True
                    await kwargs["before_send"]()
                    wire = True
                    return types.SimpleNamespace(id=92), entry["random_id"]

                with (patch.object(outbox, "_state_for_key_locked", side_effect=state_for_key),
                      patch.object(runner, "_resolve_entity", side_effect=resolve),
                      patch.object(runner, "_send_message_idempotent", side_effect=text)):
                    with self.assertRaises(agent.DurableSideEffectPending):
                        await runner._send_direct_outbox_entry(dict(entry))

                self.assertFalse(wire)
                state = self._state(entry)
                self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
                self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)
                self.assertEqual(outbox.dead_letters(), ())

    async def test_prewire_release_never_dead_letters_even_at_attempt_limit(self):
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
            self.base / "outbox-prewire-attempt-limit", max_attempts=1)
        outbox = runner._direct_outbox()
        entry = self._text_entry(
            self._create_run("prewire-attempt-limit").run_id,
            "call-prewrite-attempt-limit")
        attempt = outbox.begin_attempt(entry["key"])

        state, recovered = outbox.recover_attempt(
            entry["key"], attempt["attempt_event_id"],
            runner._DIRECT_OUTBOX_PREWIRE_HOLD, prewire=True)

        self.assertTrue(recovered)
        self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
        self.assertEqual(outbox.dead_letters(), ())
        self.assertEqual(outbox.ready(entry["key"]), True)

    async def test_uncertain_attempt_write_releases_without_wire(self):
        context = self._create_run("uncertain-attempt-write")
        entry = self._text_entry(context.run_id, "call-uncertain-attempt-write")
        outbox = runner._direct_outbox()
        real_append = outbox._append_event_locked
        wire = False

        def append_with_uncertain_marker(path, row):
            real_append(path, row)
            if row["kind"] == "attempt":
                raise OSError("directory fsync failed after the complete attempt row")

        async def text(_entity, _body, **kwargs):
            nonlocal wire
            await kwargs["before_send"]()
            wire = True
            return types.SimpleNamespace(id=92), entry["random_id"]

        with (patch.object(outbox, "_append_event_locked",
                           side_effect=append_with_uncertain_marker),
              patch.object(runner, "_send_message_idempotent", side_effect=text)):
            with self.assertRaises(agent.DurableSideEffectPending):
                await runner._send_direct_outbox_entry(
                    dict(entry), entity=types.SimpleNamespace(id=100))
        state = self._state(entry)
        self.assertFalse(wire)
        self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
        self.assertFalse(agent.direct_outbox_acceptance_unknown(state))
        self.assertTrue(outbox.ready(entry["key"]))

    async def test_uncertain_recovery_cannot_finish_another_attempt(self):
        context = self._create_run("uncertain-other-owner")
        entry = self._text_entry(context.run_id, "call-uncertain-other-owner")
        outbox = runner._direct_outbox()
        real_append = outbox._append_event_locked
        real_to_thread = asyncio.to_thread
        own_append_failed = False
        owner_switched = False
        wire = False

        def append(path, row):
            nonlocal own_append_failed
            if row["kind"] == "attempt" and not own_append_failed:
                own_append_failed = True
                raise OSError("own attempt row was not written")
            return real_append(path, row)

        async def to_thread(func, /, *args, **kwargs):
            nonlocal owner_switched
            recovery_reader = getattr(outbox, "recover_attempt", None)
            if own_append_failed and not owner_switched and (
                    func == outbox.get or func == recovery_reader):
                owner_switched = True
                outbox.begin_attempt(entry["key"])
            return await real_to_thread(func, *args, **kwargs)

        async def text(_entity, _body, **kwargs):
            nonlocal wire
            await kwargs["before_send"]()
            wire = True
            return types.SimpleNamespace(id=92), entry["random_id"]

        with (patch.object(outbox, "_append_event_locked", side_effect=append),
              patch.object(runner.asyncio, "to_thread", side_effect=to_thread),
              patch.object(runner, "_send_message_idempotent", side_effect=text)):
            with self.assertRaises(agent.DurableSideEffectPending):
                await runner._send_direct_outbox_entry(
                    dict(entry), entity=types.SimpleNamespace(id=100))
        self.assertTrue(owner_switched)
        self.assertFalse(wire)
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("in_flight", 0))
        self.assertEqual(state["next_attempt_at"], entry["next_attempt_at"])
        self.assertEqual(outbox.dead_letters(), ())

    async def test_failed_attempt_recovery_is_reached_by_direct_and_scan(self):
        for stage in ("read", "write"):
            with self.subTest(stage=stage):
                context = self._create_run(f"recovery-reachable-{stage}")
                runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
                    self.base / f"outbox-recovery-reachable-{stage}")
                outbox = runner._direct_outbox()
                entry = self._text_entry(context.run_id, f"call-recovery-reachable-{stage}")
                real_append = outbox._append_event_locked
                real_state = outbox._state_for_key_locked
                marker_written = False
                read_failed = False
                write_failed = False
                wire = False

                def append(path, row):
                    nonlocal marker_written, write_failed
                    if row["kind"] == "attempt":
                        real_append(path, row)
                        marker_written = True
                        raise OSError("marker directory fsync failed")
                    if stage == "write" and row["kind"] == "released" and not write_failed:
                        write_failed = True
                        raise OSError("first recovery write failed")
                    return real_append(path, row)

                def state_for_key(key):
                    nonlocal read_failed
                    if stage == "read" and marker_written and not read_failed:
                        read_failed = True
                        raise OSError("first recovery read failed")
                    return real_state(key)

                async def text(_entity, _body, **kwargs):
                    nonlocal wire
                    await kwargs["before_send"]()
                    wire = True
                    return types.SimpleNamespace(id=92), entry["random_id"]

                with (patch.object(outbox, "_append_event_locked", side_effect=append),
                      patch.object(outbox, "_state_for_key_locked", side_effect=state_for_key),
                      patch.object(runner, "_send_message_idempotent", side_effect=text)):
                    with self.assertLogs(runner.log, level="ERROR"):
                        with self.assertRaises(agent.DurableSideEffectPending):
                            await runner._send_direct_outbox_entry(
                                dict(entry), entity=types.SimpleNamespace(id=100))
                    self.assertEqual(self._state(entry)["state"], "in_flight")
                    with patch.object(outbox, "ready", return_value=False):
                        if stage == "read":
                            with self.assertRaises(agent.DurableSideEffectPending):
                                await runner._send_direct_outbox_entry(
                                    dict(entry), entity=types.SimpleNamespace(id=100))
                            self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)
                        else:
                            await runner._direct_outbox_once()

                self.assertFalse(wire)
                state = self._state(entry)
                self.assertEqual((state["state"], state["attempts"]), ("pending", 0))
                self.assertTrue(outbox.ready(entry["key"]))
                self.assertEqual(outbox.dead_letters(), ())

    async def test_failed_transport_and_failed_retry_write_remain_recoverable(self):
        context = self._create_run("retry-write-marker")
        entry = self._text_entry(context.run_id, "call-retry-write-marker")
        outbox = runner._direct_outbox()

        async def transport(_entity, _body, **kwargs):
            await kwargs["before_send"]()
            raise RuntimeError("synthetic transport failure after the final door")

        with (patch.object(runner, "_resolve_entity", AsyncMock(return_value=100)),
              patch.object(runner, "_send_message_idempotent", side_effect=transport) as send,
              patch.object(outbox, "record_retry", side_effect=OSError("retry journal unavailable"))):
            await runner._direct_outbox_once()
            self.assertEqual(self._state(entry)["state"], "in_flight")
            self.assertIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)

            # The next pass reconciles the exact RAM marker before enumeration, even
            # though pending() alone cannot see an in_flight row.
            await runner._direct_outbox_once()

        send.assert_awaited_once()
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("retry", 1))
        self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)

    async def test_empty_transport_result_with_retry_write_failure_remains_recoverable(self):
        context = self._create_run("empty-result-retry-write-marker")
        entry = self._file_entry(context.run_id, "call-empty-result-retry-write-marker")
        outbox = runner._direct_outbox()

        async def transport(_entity, _body, **kwargs):
            await kwargs["before_send"]()
            return [], kwargs["random_id"]

        with (patch.object(runner, "_resolve_entity", AsyncMock(return_value=100)),
              patch.object(runner, "_send_file_idempotent", side_effect=transport) as send):
            with patch.object(outbox, "record_retry", side_effect=OSError("retry write unavailable")):
                await runner._direct_outbox_once()
                self.assertEqual(self._state(entry)["state"], "in_flight")
                self.assertIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)
            await runner._direct_outbox_once()

        send.assert_awaited_once()
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("retry", 1))
        self.assertTrue(agent.direct_outbox_acceptance_unknown(state))
        self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)

    async def test_max_attempt_recovery_settles_dead_letter_exactly_once(self):
        context = self._create_run("recovery-max-attempts")
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
            self.base / "outbox-recovery-max-attempts", max_attempts=1)
        entry = self._text_entry(context.run_id, "call-recovery-max-attempts")
        real_announce = runner._announce_direct_outbox_dead_letter
        announce = Mock(side_effect=real_announce)
        wire = False

        async def text(_entity, _body, **kwargs):
            nonlocal wire
            await kwargs["before_send"]()
            wire = True
            raise asyncio.CancelledError  # RPC outcome is unknown

        with (patch.object(runner, "_announce_direct_outbox_dead_letter", announce),
              patch.object(runner, "_send_message_idempotent", side_effect=text)):
            with self.assertRaises(asyncio.CancelledError):
                await runner._send_direct_outbox_entry(
                    dict(entry), entity=types.SimpleNamespace(id=100))
            await runner._direct_outbox_once()
            await runner._direct_outbox_once()
            with patch.object(agent, "current_tool_execution", return_value={
                    "run_id": context.run_id, "call_id": entry["call_id"],
                    "tool": "send_message", "replay": "idempotency_key"}):
                with self.assertRaises(runner.DirectOutboxUnsendable):
                    await runner._send_direct_outbox_entry(
                        dict(entry), entity=types.SimpleNamespace(id=100))

        self.assertTrue(wire)
        state = self._state(entry)
        self.assertEqual((state["state"], state["attempts"]), ("dead_letter", 1))
        self.assertEqual(self.manager.outstanding_tools(context.run_id), {})
        announce.assert_called_once()
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.kwargs["outcome"], "needs_input")
        self.assertIn("Исход неизвестен", self.emit.call_args.kwargs["title"])
        rows = self._call_rows(context.run_id, entry["call_id"])
        self.assertEqual(len([row for row in rows
                              if row["kind"] == "direct_outbox_dead_letter"]), 1)
        self.assertNotIn("tool_failed", [row["kind"] for row in rows])

    async def test_failed_announce_is_retried_without_duplicate_receipts(self):
        for failure_mode in ("before", "after"):
            with self.subTest(failure_mode=failure_mode):
                context = self._create_run(f"announce-retry-{failure_mode}")
                runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
                    self.base / f"outbox-announce-retry-{failure_mode}", max_attempts=1)
                entry = self._text_entry(context.run_id, f"call-announce-retry-{failure_mode}")
                real_announce = runner._announce_direct_outbox_dead_letter
                announce_calls = []
                actual_notices = []
                notice_keys = set()
                failed = False
                wire = False

                def announce_once_by_key(*_args, **kwargs):
                    key = str(kwargs.get("dedupe_key") or "")
                    if key and key in notice_keys:
                        return {"id": "receipt"}
                    if key:
                        notice_keys.add(key)
                    actual_notices.append(kwargs)
                    return {"id": "receipt"}

                def faulty_announce(entry, error):
                    nonlocal failed
                    announce_calls.append(entry["key"])
                    if not failed:
                        failed = True
                        if failure_mode == "after":
                            real_announce(entry, error)
                        raise RuntimeError("injected announce failure")
                    return real_announce(entry, error)

                async def text(_entity, _body, **kwargs):
                    nonlocal wire
                    await kwargs["before_send"]()
                    wire = True
                    raise asyncio.CancelledError  # RPC outcome is unknown

                self.emit.side_effect = announce_once_by_key
                with (patch.object(runner, "_announce_direct_outbox_dead_letter", faulty_announce),
                      patch.object(runner, "_send_message_idempotent", side_effect=text)):
                    with self.assertRaises(asyncio.CancelledError):
                        await runner._send_direct_outbox_entry(
                            dict(entry), entity=types.SimpleNamespace(id=100))
                    await runner._direct_outbox_once()  # first settlement, with injected failure
                    if failure_mode == "before":
                        await runner._direct_outbox_once()
                    else:
                        with self.assertRaises(runner.DirectOutboxUnsendable):
                            await runner._send_direct_outbox_entry(
                                dict(entry), entity=types.SimpleNamespace(id=100))
                    await runner._direct_outbox_once()
                    with patch.object(agent, "current_tool_execution", return_value={
                            "run_id": context.run_id, "call_id": entry["call_id"],
                            "tool": "send_message", "replay": "idempotency_key"}):
                        with self.assertRaises(runner.DirectOutboxUnsendable):
                            await runner._send_direct_outbox_entry(
                                dict(entry), entity=types.SimpleNamespace(id=100))

                self.assertTrue(wire)
                self.assertEqual(self.manager.outstanding_tools(context.run_id), {})
                self.assertEqual(len(announce_calls), 2)
                self.assertEqual(len(actual_notices), 1)
                rows = self._call_rows(context.run_id, entry["call_id"])
                self.assertEqual(len([row for row in rows
                                      if row["kind"] == "direct_outbox_dead_letter"]), 1)
                self.assertEqual(runner._direct_outbox().dead_letters()[0]["state"],
                                 "dead_letter")

    async def test_internal_settlement_failures_are_retried_exactly_once(self):
        for failure_target in ("close", "owner", "durable"):
            with self.subTest(failure_target=failure_target):
                context = self._create_run(f"internal-settlement-{failure_target}")
                runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
                    self.base / f"outbox-internal-settlement-{failure_target}", max_attempts=1)
                entry = self._text_entry(context.run_id, f"call-internal-settlement-{failure_target}")
                real_close = agent.close_direct_outbox_call_unknown
                real_durable = agent.record_direct_outbox_dead_letter
                failed = False
                wire = False
                actual_notices = []
                notice_keys = set()

                def close(run_id, call_id, row):
                    nonlocal failed
                    if failure_target == "close" and not failed:
                        failed = True
                        raise RuntimeError("injected close failure")
                    return real_close(run_id, call_id, row)

                def durable(run_id, call_id, row):
                    nonlocal failed
                    if failure_target == "durable" and not failed:
                        failed = True
                        raise RuntimeError("injected durable receipt failure")
                    return real_durable(run_id, call_id, row)

                def owner_notice(*_args, **kwargs):
                    nonlocal failed
                    if failure_target == "owner" and not failed:
                        failed = True
                        raise RuntimeError("injected owner receipt failure")
                    key = str(kwargs.get("dedupe_key") or "")
                    if key and key in notice_keys:
                        return {"id": "receipt"}
                    if key:
                        notice_keys.add(key)
                    actual_notices.append(kwargs)
                    return {"id": "receipt"}

                async def text(_entity, _body, **kwargs):
                    nonlocal wire
                    await kwargs["before_send"]()
                    wire = True
                    raise asyncio.CancelledError  # RPC outcome is unknown

                self.emit.side_effect = owner_notice
                with (patch.object(agent, "close_direct_outbox_call_unknown", close),
                      patch.object(agent, "record_direct_outbox_dead_letter", durable),
                      patch.object(runner, "_send_message_idempotent", side_effect=text)):
                    with self.assertRaises(asyncio.CancelledError):
                        await runner._send_direct_outbox_entry(
                            dict(entry), entity=types.SimpleNamespace(id=100))
                    if failure_target == "owner":
                        with self.assertRaises(runner.DirectOutboxUnsendable):
                            await runner._send_direct_outbox_entry(
                                dict(entry), entity=types.SimpleNamespace(id=100))
                    else:
                        await runner._direct_outbox_once()
                    await runner._direct_outbox_once()

                self.assertTrue(wire)
                self.assertEqual(self.manager.outstanding_tools(context.run_id), {})
                self.assertEqual(len(actual_notices), 1)
                rows = self._call_rows(context.run_id, entry["call_id"])
                self.assertEqual(len([row for row in rows
                                      if row["kind"] == "direct_outbox_dead_letter"]), 1)
                self.assertNotIn("tool_failed", [row["kind"] for row in rows])
                self.assertNotIn(entry["key"], runner._DIRECT_OUTBOX_RECOVERY)

    async def test_missing_fresh_entry_at_the_final_door_never_falls_back_to_stale(self):
        context = self._create_run("missing-fresh")
        entry = self._text_entry(context.run_id, "call-missing-fresh")
        resolve, text, file = self._network()
        with (patch.object(runner, "_journal_row", new_callable=AsyncMock,
                           side_effect=[dict(entry), None]),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            with self.assertRaises(agent.DurableSideEffectPending):
                await runner._send_direct_outbox_entry(dict(entry), entity=resolve.return_value)
        text.assert_not_awaited()
        file.assert_not_awaited()

    async def test_final_door_uses_the_fresh_entry_payload_not_the_stale_snapshot(self):
        context = self._create_run("fresh-payload")
        entry = self._text_entry(context.run_id, "call-fresh-payload")
        fresh = dict(entry)
        fresh["payload"] = {"text": "fresh replacement text"}
        resolve, text, file = self._network()
        with (patch.object(runner, "_journal_row", new_callable=AsyncMock,
                           side_effect=[dict(entry), fresh]),
              patch.object(runner, "_require_direct_outbox_proof", return_value=None),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            accepted = await runner._send_direct_outbox_entry(dict(entry), entity=resolve.return_value)
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(text.await_args.args[1], "fresh replacement text")

    async def test_cancel_during_the_final_proof_wait_sends_nothing(self):
        context = self._create_run("cancel-during-proof")
        entry = self._text_entry(context.run_id, "call-cancel-during-proof")

        def proof(_entry, final=False):
            if final:
                self.manager.request_cancel(
                    context.run_id, actor="desk:owner", reason="прервано из окна")

        resolve, text, file = self._network()
        with (patch.object(runner, "_require_direct_outbox_proof", side_effect=proof),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            retired = await runner._send_direct_outbox_entry(dict(entry), entity=resolve.return_value)
        self.assertEqual((retired["state"], retired["attempts"]), ("dead_letter", 0))
        text.assert_not_awaited()
        file.assert_not_awaited()

    async def test_held_neighbours_neither_block_a_good_entry_nor_spend_attempts(self):
        good = self._text_entry(self._create_run("neighbour-good").run_id, "call-good")
        waiting = await self._unconfirmed("text", "neighbour-waiting")
        doubted = self._text_entry(self._create_run("neighbour-doubted").run_id, "call-doubted")
        self.manager.transition(
            doubted["run_id"], "in_doubt", expected="running", reason="synthetic unknown outcome")
        resolve, text, file = self._network()
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            await runner._direct_outbox_once()
            await runner._direct_outbox_once()
        # Только добрая запись ушла в сеть; две другие ждут с прежней историей.
        text.assert_awaited_once()
        self.assertEqual(text.await_args.kwargs["random_id"], good["random_id"])
        self.assertEqual(self._state(good)["state"], "accepted")
        self.assertEqual((self._state(waiting)["state"], self._state(waiting)["attempts"]),
                         ("retry", 1))
        self.assertEqual((self._state(doubted)["state"], self._state(doubted)["attempts"]),
                         ("pending", 0))
        self.assertEqual(len(runner._direct_outbox().dead_letters()), 0)
    async def test_ready_error_isolates_entry_and_preserves_final_reconciliation(self):
        for failure_type in (OSError, telegram_outbox.TelegramOutboxIntegrityError):
            with self.subTest(failure_type=failure_type.__name__):
                runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
                    self.base / f"outbox-ready-neighbour-{failure_type.__name__}")
                outbox = runner._direct_outbox()
                bad = self._text_entry(
                    self._create_run(f"ready-bad-{failure_type.__name__}").run_id,
                    f"call-ready-bad-{failure_type.__name__}")
                good = self._text_entry(
                    self._create_run(f"ready-good-{failure_type.__name__}").run_id,
                    f"call-ready-good-{failure_type.__name__}")
                real_ready = outbox.ready
                real_accepted_scan = runner._accepted_despite_unreadable
                accepted_scan = Mock(side_effect=real_accepted_scan)
                reconcile = AsyncMock()

                def ready(key):
                    if key == bad["key"]:
                        raise failure_type("synthetic per-entry readiness failure")
                    return real_ready(key)

                resolve, text, file = self._network()
                with (patch.object(outbox, "ready", side_effect=ready),
                      patch.object(runner, "_resolve_entity", resolve),
                      patch.object(runner, "_send_message_idempotent", text),
                      patch.object(runner, "_send_file_idempotent", file),
                      patch.object(runner, "_accepted_despite_unreadable", accepted_scan),
                      patch.object(runner, "_reconcile_direct_outbox_entry", reconcile)):
                    await runner._direct_outbox_once()
                text.assert_awaited_once()
                self.assertEqual(text.await_args.kwargs["random_id"], good["random_id"])
                file.assert_not_awaited()
                self.assertEqual((self._state(bad)["state"], self._state(bad)["attempts"]),
                                 ("pending", 0))
                self.assertEqual(self._state(good)["state"], "accepted")
                accepted_scan.assert_called_once_with(outbox)
                self.assertEqual(reconcile.await_count, 2)

    async def test_startup_torn_tail_repair_failure_isolates_journal_and_reconciles_receipts(self):
        for operation in ("quarantine", "rewrite"):
            with self.subTest(operation=operation):
                root = self.base / operation
                runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(root)
                outbox = runner._direct_outbox()
                context = self._create_run(f"torn-tail-{operation}")
                bad = self._text_entry(context.run_id, f"call-torn-{operation}")
                good = self._text_entry(context.run_id, f"call-intact-{operation}")
                accepted = self._text_entry(context.run_id, f"call-accepted-{operation}")
                outbox.begin_attempt(accepted["key"])
                outbox.mark_accepted(accepted["key"], message_id=90)
                journal = outbox.entries_dir / f"{bad['id']}.jsonl"
                with journal.open("ab") as handle:
                    handle.write(b'{"torn":')
                damaged = journal.read_bytes()
                atomic_bytes = telegram_outbox._atomic_bytes

                def write(path, payload):
                    if (operation == "rewrite" and path == journal or
                            operation == "quarantine" and path.suffix == ".bin"
                            and path.parent == outbox.quarantine_dir):
                        raise OSError("torn-tail repair write failed")
                    return atomic_bytes(path, payload)

                resolve, text, file = self._network()
                runner._DIRECT_OUTBOX = None
                with (patch.object(telegram_outbox, "_atomic_bytes", side_effect=write),
                      patch.object(runner, "_resolve_entity", resolve),
                      patch.object(runner, "_send_message_idempotent", text),
                      patch.object(runner, "_send_file_idempotent", file),
                      patch.object(runner, "_reconcile_direct_outbox_entry", new_callable=AsyncMock) as reconcile):
                    recovered = telegram_outbox.TelegramOutbox(root)
                    runner._DIRECT_OUTBOX = outbox = recovered
                    recovery = recovered.recover()
                    self.assertEqual(
                        {key: recovery[key] for key in ("entries", "pending", "accepted")},
                        {"entries": 2, "pending": 1, "accepted": 1},
                    )
                    self.assertEqual(
                        {row["key"] for row in recovered.pending(verify_files=False, skip_unreadable=True)},
                        {good["key"]},
                    )
                    self.assertEqual(
                        {row["key"] for row in recovered.accepted(skip_unreadable=True)}, {accepted["key"]},
                    )
                    self.assertEqual(recovered.dead_letters(skip_unreadable=True), ())
                    await runner._direct_outbox_once()
                    text.assert_awaited_once()
                    self.assertEqual(text.await_args.kwargs["random_id"], good["random_id"])
                    self.assertEqual(
                        {row.args[0]["key"] for row in reconcile.await_args_list},
                        {accepted["key"], good["key"]},
                    )
                    self.assertEqual(journal.read_bytes(), damaged)
                    with self.assertRaises(telegram_outbox.TelegramOutboxIntegrityError):
                        outbox.get(bad["key"], verify_file=False)
                # The intact prefix can be used only once the recovery write succeeds.
                self.assertEqual((self._state(bad)["state"], self._state(bad)["attempts"]),
                                 ("pending", 0))
                self.assertEqual(self._state(good)["state"], "accepted")

    async def test_first_use_directory_chain_and_sidecar_directory_are_fsynced(self):
        root = (self.base / "first-use" / "nested" / "outbox").resolve()
        real_fsync = telegram_outbox._fsync_directory
        seen: list[Path] = []

        def observe(path):
            seen.append(Path(path))
            return real_fsync(path)

        with patch.object(telegram_outbox, "_fsync_directory", side_effect=observe):
            outbox = telegram_outbox.TelegramOutbox(root)
        self.assertTrue(
            {self.base, root.parent.parent, root.parent, root}.issubset(set(seen)),
            f"new directory names were not all persisted: {seen}",
        )

        seen.clear()
        with patch.object(telegram_outbox, "_fsync_directory", side_effect=observe):
            outbox.prepare_text(
                "telegram-outbox:first-use-sidecar", peer_id=100, text="один раз",
                run_id="run-first-use-sidecar", call_id="call-first-use-sidecar",
                purpose="tool:send_message",
            )
        self.assertIn(root, seen, "creating turn_dedupe must fsync its parent outbox root")

    async def test_stale_turn_sidecar_with_missing_journal_is_a_dedupe_miss(self):
        root = self.base / "stale-turn-sidecar"
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(root)
        outbox = runner._direct_outbox()
        context = self._create_run("stale-turn-sidecar")
        first = self._text_entry(
            context.run_id, "call-stale-sidecar-original", text="те же слова"
        )
        outbox._event_path(first["id"]).unlink()

        replacement = outbox.prepare_text(
            f"telegram-outbox:{context.run_id}:tool:call-stale-sidecar-replacement",
            peer_id=100, text="те же слова", run_id=context.run_id,
            call_id="call-stale-sidecar-replacement", purpose="tool:send_message",
        )
        self.assertNotEqual(replacement["id"], first["id"])
        self.assertEqual(replacement["state"], "pending")
        self.assertEqual(
            {row["key"] for row in outbox.pending(verify_files=False)},
            {replacement["key"]},
        )

    async def test_invalid_turn_sidecar_entry_is_a_cache_miss_not_a_send_blocker(self):
        root = self.base / "invalid-turn-sidecar"
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(root)
        outbox = runner._direct_outbox()
        context = self._create_run("invalid-turn-sidecar")
        text = "одни и те же слова"
        first = self._text_entry(context.run_id, "call-invalid-sidecar-original", text=text)
        turn_key = telegram_outbox._turn_duplicate_key(
            context.run_id, 100, None, text, call_id="call-invalid-sidecar-original")
        outbox._turn_key_path(turn_key).write_text(
            '{"entry_id":"not-an-outbox-entry"}\n', encoding="utf-8")

        replacement = outbox.prepare_text(
            f"telegram-outbox:{context.run_id}:tool:call-invalid-sidecar-replacement",
            peer_id=100, text=text, run_id=context.run_id,
            call_id="call-invalid-sidecar-replacement", purpose="tool:send_message")

        self.assertNotEqual(replacement["id"], first["id"])
        self.assertEqual(replacement["state"], "pending")

    async def test_sidecar_twin_requires_stored_turn_key_and_full_delivery_identity(self):
        outbox = runner._direct_outbox()
        for label, wrong_key, changes in (
            ("key", True, {}),
            ("body", False, {"text": "different words"}),
            ("peer", False, {"peer_id": 200}),
            ("topic", False, {"topic_id": 11}),
            ("reply", False, {"reply_to": 22}),
            ("purpose", False, {"purpose": "other-purpose"}),
        ):
            with self.subTest(label=label):
                run_id = f"synthetic-twin-{label}"
                expected = dict(run_id=run_id, peer_id=100, text="expected words",
                                purpose="tool:send_message", topic_id=10, reply_to=21,
                                addressed_observed_message_ids=[30])
                foreign = outbox.prepare_text(f"foreign:{label}", call_id="old", **(expected | changes))
                outbox.begin_attempt(foreign["key"])
                outbox.mark_accepted(foreign["key"], message_id=987)
                turn_key = telegram_outbox._turn_duplicate_key(run_id, 100, 10, expected["text"])
                outbox._turn_key_path(turn_key).write_text(json.dumps({
                    "entry_id": foreign["id"], "turn_key": ("foreign-turn" if wrong_key else turn_key),
                }), encoding="utf-8")

                needed = outbox.prepare_text(f"needed:{label}", call_id="new", **expected)
                self.assertEqual((needed["key"], needed["state"]), (f"needed:{label}", "pending"))
                self.assertEqual(outbox.get(foreign["key"])["receipt"]["message_id"], 987)
                twin = outbox.prepare_text(f"duplicate:{label}", call_id="repeat", **expected)
                self.assertEqual(twin["id"], needed["id"])

    async def test_unreadable_staged_blob_is_isolated_in_every_verified_listing(self):
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(self.base / "blob-read-isolation")
        outbox = runner._direct_outbox()
        context = self._create_run("blob-read-isolation")
        rows = {}
        for state in ("pending", "accepted", "dead"):
            for health in ("bad", "good"):
                label = f"blob-{state}-{health}"
                entry = self._file_entry(context.run_id, f"call-{label}")
                if state == "accepted":
                    outbox.begin_attempt(entry["key"])
                    outbox.mark_accepted(entry["key"], message_id=90)
                elif state == "dead":
                    outbox.dead_letter(entry["key"], "synthetic test dead letter")
                rows[(state, health)] = entry
        bad_paths = {
            outbox._blob_path(entry["id"])
            for (_state, health), entry in rows.items() if health == "bad"
        }
        real_sha256 = telegram_outbox._sha256_path

        def sha256(path):
            if Path(path) in bad_paths:
                raise OSError("synthetic staged blob read failure")
            return real_sha256(path)

        with patch.object(telegram_outbox, "_sha256_path", side_effect=sha256):
            self.assertEqual({row["key"] for row in outbox.pending(skip_unreadable=True)},
                             {rows[("pending", "good")]["key"]})
            self.assertEqual({row["key"] for row in outbox.accepted(verify_files=True, skip_unreadable=True)},
                             {rows[("accepted", "good")]["key"]})
            self.assertEqual({row["key"] for row in outbox.dead_letters(verify_files=True, skip_unreadable=True)},
                             {rows[("dead", "good")]["key"]})

    async def test_in_flight_recovery_write_failure_isolates_journal(self):
        root = self.base / "in-flight-recovery-write-failure"
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(root)
        outbox = runner._direct_outbox()
        context = self._create_run("in-flight-recovery-write-failure")
        good = self._text_entry(context.run_id, "call-recovery-write-good")
        accepted = self._text_entry(context.run_id, "call-recovery-write-accepted")
        bad = self._file_entry(context.run_id, "call-recovery-write-bad")
        staged = Path(bad["payload"]["staged_path"])
        outbox.begin_attempt(bad["key"])
        outbox.begin_attempt(accepted["key"])
        outbox.mark_accepted(accepted["key"], message_id=90)
        real_append = telegram_outbox.TelegramOutbox._append_event_locked

        def append(instance, path, row):
            if row["entry_id"] == bad["id"] and row["kind"] in {"retry", "dead_letter"}:
                raise OSError("synthetic recovery-retry write failure")
            return real_append(instance, path, row)

        resolve, text, file = self._network()
        runner._DIRECT_OUTBOX = None
        with (patch.object(telegram_outbox.TelegramOutbox, "_append_event_locked", new=append),
              patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file),
              patch.object(runner, "_reconcile_direct_outbox_entry", new_callable=AsyncMock) as reconcile):
            recovered = telegram_outbox.TelegramOutbox(root)
            runner._DIRECT_OUTBOX = outbox = recovered
            recovery = recovered.recover()
            self.assertEqual(
                {key: recovery[key] for key in ("entries", "pending", "accepted")},
                {"entries": 2, "pending": 1, "accepted": 1},
            )
            await runner._direct_outbox_once()
            text.assert_awaited_once()
            self.assertEqual(text.await_args.kwargs["random_id"], good["random_id"])
            self.assertEqual(
                {row.args[0]["key"] for row in reconcile.await_args_list},
                {accepted["key"], good["key"]},
            )
            self.assertEqual(self._state(bad)["state"], "in_flight")
            self.assertEqual(staged.read_text(encoding="utf-8"), "payload")
            self.assertEqual(self._state(good)["state"], "accepted")
            self.assertEqual(self._state(accepted)["state"], "accepted")

        # No manual recover() or reopen after the failing storage becomes writable.
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file),
              patch.object(runner, "_reconcile_direct_outbox_entry", new_callable=AsyncMock)):
            await runner._direct_outbox_once()
        text.assert_awaited_once()
        file.assert_not_awaited()
        self.assertEqual((self._state(bad)["state"], self._state(bad)["attempts"]),
                         ("retry", 1))
        self.assertEqual(staged.read_text(encoding="utf-8"), "payload")

    async def test_post_replace_fsync_failure_keeps_repaired_prefix_closed_until_durable(self):
        root = self.base / "post-replace-fsync"
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(root)
        outbox = runner._direct_outbox()
        context = self._create_run("torn-tail-post-replace-fsync")
        bad = self._text_entry(context.run_id, "call-torn-post-replace-fsync")
        good = self._text_entry(context.run_id, "call-intact-post-replace-fsync")
        accepted = self._text_entry(context.run_id, "call-accepted-post-replace-fsync")
        outbox.begin_attempt(accepted["key"])
        outbox.mark_accepted(accepted["key"], message_id=90)
        journal = outbox.entries_dir / f"{bad['id']}.jsonl"
        torn_tail = b'{"torn":'
        with journal.open("ab") as handle:
            handle.write(torn_tail)
        damaged = journal.read_bytes()
        fsync_directory = telegram_outbox._fsync_directory
        atomic_bytes = telegram_outbox._atomic_bytes
        confirm_repair = telegram_outbox.TelegramOutbox._confirm_repaired_journal_locked
        failing = True
        repairing = False
        confirming = False

        def atomic_write(path, payload, **kwargs):
            nonlocal repairing
            if Path(path) != journal:
                return atomic_bytes(path, payload, **kwargs)
            repairing = True
            try:
                return atomic_bytes(path, payload, **kwargs)
            finally:
                repairing = False

        def confirm(path, guard):
            nonlocal confirming
            confirming = True
            try:
                return confirm_repair(path, guard)
            finally:
                confirming = False

        def directory_fsync(path):
            if (failing and Path(path) == outbox.entries_dir
                    and (repairing or confirming)):
                raise OSError("post-replace directory fsync failed")
            return fsync_directory(path)

        resolve, text, file = self._network()
        runner._DIRECT_OUTBOX = None
        with (patch.object(telegram_outbox, "_atomic_bytes", side_effect=atomic_write),
              patch.object(telegram_outbox.TelegramOutbox, "_confirm_repaired_journal_locked",
                           side_effect=confirm),
              patch.object(telegram_outbox, "_fsync_directory", side_effect=directory_fsync),
              patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file),
              patch.object(runner, "_reconcile_direct_outbox_entry", new_callable=AsyncMock) as reconcile):
            recovered = telegram_outbox.TelegramOutbox(root)
            runner._DIRECT_OUTBOX = recovered
            # The fault is specifically after replacement: the valid prefix is already
            # visible, but its new directory entry has not been confirmed durable.
            self.assertNotEqual(journal.read_bytes(), damaged)
            self.assertFalse(journal.read_bytes().endswith(torn_tail))
            with self.assertRaises(telegram_outbox.TelegramOutboxIntegrityError):
                recovered.get(bad["key"], verify_file=False)
            self.assertEqual(
                {row["key"] for row in recovered.pending(verify_files=False, skip_unreadable=True)},
                {good["key"]},
            )
            self.assertEqual(
                {row["key"] for row in recovered.accepted(skip_unreadable=True)}, {accepted["key"]},
            )
            recovery = recovered.recover()
            self.assertEqual(
                {key: recovery[key] for key in ("entries", "pending", "accepted")},
                {"entries": 2, "pending": 1, "accepted": 1},
            )
            await runner._direct_outbox_once()
            text.assert_awaited_once()
            self.assertEqual(text.await_args.kwargs["random_id"], good["random_id"])
            self.assertEqual(self._state(good)["state"], "accepted")
            self.assertEqual(
                {row.args[0]["key"] for row in reconcile.await_args_list},
                {accepted["key"], good["key"]},
            )

            # A fresh object must not mistake the visible repaired prefix for a durable
            # repair while the very same directory failure persists.
            repeated = telegram_outbox.TelegramOutbox(root)
            with self.assertRaises(telegram_outbox.TelegramOutboxIntegrityError):
                repeated.get(bad["key"], verify_file=False)
            self.assertEqual(repeated.pending(verify_files=False, skip_unreadable=True), ())
            self.assertEqual(
                {row["key"] for row in repeated.accepted(skip_unreadable=True)},
                {accepted["key"], good["key"]},
            )
            self.assertEqual(self._state(accepted)["state"], "accepted")
            quarantined_tails = [
                record for record in repeated.quarantine_records()
                if record.get("reason") == "unterminated crash tail"
            ]
            self.assertTrue(quarantined_tails)
            for record in quarantined_tails:
                self.assertEqual(
                    (repeated.quarantine_dir / record["artifact"]).read_bytes(), torn_tail)

        text.reset_mock()
        reconcile.reset_mock()
        repaired = telegram_outbox.TelegramOutbox(root)
        runner._DIRECT_OUTBOX = repaired
        released = repaired.get(bad["key"], verify_file=False)
        self.assertEqual((released["state"], released["attempts"]), ("pending", 0))
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file),
              patch.object(runner, "_reconcile_direct_outbox_entry", new_callable=AsyncMock) as reconcile):
            await runner._direct_outbox_once()
        text.assert_awaited_once()
        self.assertEqual(text.await_args.kwargs["random_id"], bad["random_id"])
        self.assertEqual(self._state(bad)["state"], "accepted")
        file.assert_not_awaited()

    async def test_post_replace_fsync_failure_preserves_staged_file_until_durable(self):
        root = self.base / "post-replace-fsync-file"
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(root)
        outbox = runner._direct_outbox()
        context = self._create_run("torn-file-post-replace-fsync")
        entry = self._file_entry(context.run_id, "call-torn-file-post-replace-fsync")
        journal = outbox.entries_dir / f"{entry['id']}.jsonl"
        blob = Path(entry["payload"]["staged_path"])
        staged = blob.read_bytes()
        with journal.open("ab") as handle:
            handle.write(b'{"torn":')
        fsync_directory = telegram_outbox._fsync_directory
        atomic_bytes = telegram_outbox._atomic_bytes
        confirm_repair = telegram_outbox.TelegramOutbox._confirm_repaired_journal_locked
        repairing = False
        confirming = False

        def atomic_write(path, payload, **kwargs):
            nonlocal repairing
            if Path(path) != journal:
                return atomic_bytes(path, payload, **kwargs)
            repairing = True
            try:
                return atomic_bytes(path, payload, **kwargs)
            finally:
                repairing = False

        def confirm(path, guard):
            nonlocal confirming
            confirming = True
            try:
                return confirm_repair(path, guard)
            finally:
                confirming = False

        def directory_fsync(path):
            if Path(path) == outbox.entries_dir and (repairing or confirming):
                raise OSError("post-replace directory fsync failed")
            return fsync_directory(path)

        resolve, text, file = self._network()
        runner._DIRECT_OUTBOX = None
        with (patch.object(telegram_outbox, "_atomic_bytes", side_effect=atomic_write),
              patch.object(telegram_outbox.TelegramOutbox, "_confirm_repaired_journal_locked",
                           side_effect=confirm),
              patch.object(telegram_outbox, "_fsync_directory", side_effect=directory_fsync),
              patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            recovered = telegram_outbox.TelegramOutbox(root)
            recovered.clock = lambda: entry["not_before"]
            runner._DIRECT_OUTBOX = recovered
            self.assertTrue(blob.is_file())
            self.assertEqual(blob.read_bytes(), staged)
            with self.assertRaises(telegram_outbox.TelegramOutboxIntegrityError):
                recovered.get(entry["key"])
            recovered.recover()
            self.assertEqual(blob.read_bytes(), staged)
            await runner._direct_outbox_once()
            file.assert_not_awaited()

            repeated = telegram_outbox.TelegramOutbox(root)
            repeated.clock = lambda: entry["not_before"]
            self.assertTrue(blob.is_file())
            self.assertEqual(blob.read_bytes(), staged)
            with self.assertRaises(telegram_outbox.TelegramOutboxIntegrityError):
                repeated.get(entry["key"])

        repaired = telegram_outbox.TelegramOutbox(root)
        repaired.clock = lambda: entry["not_before"]
        runner._DIRECT_OUTBOX = repaired
        pending = repaired.get(entry["key"])
        self.assertEqual((pending["state"], pending["attempts"]), ("pending", 0))
        self.assertEqual(blob.read_bytes(), staged)
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            await runner._direct_outbox_once()
        file.assert_awaited_once()
        text.assert_not_awaited()
        self.assertEqual(self._state(entry)["state"], "accepted")

    async def test_held_entries_do_not_consume_the_pass_limit_before_a_good_entry(self):
        held = [{"key": f"held-{number}", "kind": "text", "run_id": ""}
                for number in range(100)]
        good = {"key": "good", "kind": "text", "run_id": ""}
        outbox = Mock()
        outbox.pending.return_value = tuple(held + [good])
        outbox.accepted.return_value = ()
        outbox.ready.return_value = True

        async def send(entry):
            if entry["key"] == "good":
                return {"key": "good", "state": "accepted"}
            raise agent.DurableSideEffectPending(entry["key"], "authority still unavailable")

        with (patch.object(runner, "_direct_outbox", return_value=outbox),
              patch.object(runner, "_send_direct_outbox_entry", side_effect=send) as send_mock,
              patch.object(runner, "_reconcile_direct_outbox_entry", new_callable=AsyncMock)):
            await runner._direct_outbox_once()
        self.assertEqual(send_mock.await_args_list[-1].args[0]["key"], "good")


class DeadLetterOutcomeTests(_JoinScaffold, unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._install()

    async def test_in_doubt_call_plus_dead_letter_is_not_turned_into_failed(self):
        # One failed attempt is enough to close the entry here (capped journal).
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
            self.base / "outbox-capped", max_attempts=1)
        context = self._create_run("indoubt")
        call_id = "call-uncertain"
        entry = self._file_entry(context.run_id, call_id)
        self.manager.transition(
            context.run_id, "in_doubt", expected="running", reason="synthetic unknown outcome")
        state = await runner._retry_direct_outbox_entry(entry, ConnectionError("offline"))
        self.assertEqual((state["state"], state["attempts"]), ("dead_letter", 1))
        kinds = [row["kind"] for row in self._call_rows(context.run_id, call_id)]
        self.assertNotIn("tool_failed", kinds, "dead_letter приписал неизвестному вызову провал")
        self.assertIn("direct_outbox_dead_letter", kinds)
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.kwargs["outcome"], "needs_input")
        self.assertIn("Исход неизвестен", self.emit.call_args.kwargs["title"])
        self.assertNotIn("Не доставлено", self.emit.call_args.kwargs["title"])
        self.assertEqual(self._status(context.run_id), "in_doubt")
        # The call is still open for the one who is allowed to settle it.
        self.assertIn(call_id, self.manager.outstanding_tools(context.run_id))
        self.manager.resolve_in_doubt(
            context.run_id, call_id, "not_applied", evidence={"chat": "checked by owner"},
            reason="owner checked the chat", actor="test")
        self.assertEqual(self._status(context.run_id), "paused")

    async def test_restart_reconciliation_never_turns_an_unknown_dead_letter_into_failed(self):
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
            self.base / "outbox-restart-unknown", max_attempts=1)
        context = self._create_run("restart-unknown")
        call_id = "call-restart-unknown"
        entry = self._text_entry(context.run_id, call_id)
        retired = runner._direct_outbox().record_retry(
            entry["key"], "connection lost after send; no receipt", now=runner._direct_outbox().clock())
        self.assertEqual((retired["state"], retired["attempts"]), ("dead_letter", 1))
        self.manager.transition(
            context.run_id, "in_doubt", expected="running", reason="restart before acceptance")

        reports = agent.reconcile_in_doubt_from_receipts(run_ids=[context.run_id])

        self.assertEqual(reports, [])
        self.assertEqual(self._status(context.run_id), "in_doubt")
        self.assertIn(call_id, self.manager.outstanding_tools(context.run_id))
        kinds = [row["kind"] for row in self._call_rows(context.run_id, call_id)]
        self.assertNotIn("tool_reconciled", kinds)
        self.assertNotIn("tool_failed", kinds)

    async def test_cancel_after_an_unconfirmed_attempt_proves_nothing_about_delivery(self):
        context = self._create_run("cancel-unknown")
        call_id = "call-cancel"
        entry = self._file_entry(context.run_id, call_id)
        outbox = runner._direct_outbox()
        outbox.record_retry(entry["key"], "timeout, no answer", now=outbox.clock())
        self.manager.request_cancel(context.run_id, actor="desk:owner", reason="прервано из окна")
        self.assertEqual(self._status(context.run_id), "paused")
        resolve, text, file = self._network()
        with (patch.object(runner, "_resolve_entity", resolve),
              patch.object(runner, "_send_message_idempotent", text),
              patch.object(runner, "_send_file_idempotent", file)):
            retired = await runner._send_direct_outbox_entry(dict(entry))
        self.assertEqual((retired["state"], retired["attempts"]), ("dead_letter", 1))
        text.assert_not_awaited()
        file.assert_not_awaited()
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.kwargs["outcome"], "needs_input")
        self.assertIn("Исход неизвестен", self.emit.call_args.kwargs["title"])
        self.assertNotIn("Не доставлено", self.emit.call_args.kwargs["title"])
        rows = self._call_rows(context.run_id, call_id)
        self.assertNotIn("tool_failed", [row["kind"] for row in rows])
        closed = [row for row in rows if row["kind"] == "tool_result"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["metadata"]["outcome"], "in_doubt")
        # ...and the authorized cancel is not left waiting forever.
        self.manager.request_cancel(context.run_id, actor="desk:owner", reason="прервано из окна")
        self.assertEqual(self._status(context.run_id), "cancelled")

    async def test_cancel_before_any_attempt_still_says_not_delivered(self):
        context = self._create_run("cancel-fresh")
        call_id = "call-fresh"
        entry = self._file_entry(context.run_id, call_id)
        self.manager.request_cancel(context.run_id, actor="desk:owner", reason="прервано из окна")
        with patch.object(runner, "_resolve_entity", new_callable=AsyncMock) as resolve:
            retired = await runner._send_direct_outbox_entry(dict(entry))
        resolve.assert_not_awaited()
        self.assertEqual(retired["state"], "dead_letter")
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.kwargs["outcome"], "failure")
        self.assertIn("tool_failed", [row["kind"] for row in self._call_rows(context.run_id, call_id)])
        self.manager.request_cancel(context.run_id, actor="desk:owner", reason="прервано из окна")
        self.assertEqual(self._status(context.run_id), "cancelled")

    async def test_unknown_outcome_is_decided_by_evidence_not_by_the_closing_reason(self):
        run_id = self._create_run("evidence").run_id

        def unknown(**fields):
            return agent.direct_outbox_acceptance_unknown(
                {"purpose": "tool:send_message", "run_id": run_id, **fields})
        # No journaled attempt and a clean ledger: the entry never crossed the network.
        self.assertFalse(unknown(attempts=0, call_id="call-clean"))
        # The run's own WAL says a send of this call was left without an answer.
        self.manager.append_event(
            run_id, "tool_side_effect_pending", call_id="call-pending", tool="send_message")
        self.assertTrue(unknown(attempts=0, call_id="call-pending"))
        # One journaled attempt is enough by itself, whatever the closing reason says.
        self.assertTrue(unknown(attempts=2, call_id="call-clean"))
        self.assertTrue(unknown(attempts=1, call_id="call-clean",
                                last_error="cancelled by owner before acceptance"))
        self.assertTrue(unknown(attempts="many"))
        # Outside a tool run (a scheduled row) only the outbox journal can speak.
        scheduled = {"attempts": 0, "run_id": "schedule:t", "call_id": "occurrence:x",
                     "purpose": "task:email-disabled"}
        self.assertFalse(agent.direct_outbox_acceptance_unknown(scheduled))
        self.assertTrue(agent.direct_outbox_acceptance_unknown({**scheduled, "attempts": 1}))
        # A tool row whose run ledger cannot be read proves nothing either way.
        self.assertTrue(agent.direct_outbox_acceptance_unknown(
            {"attempts": 0, "run_id": "run-never-existed", "call_id": "call-x",
             "purpose": "tool:send_message"}))
        # The run itself is in doubt: none of its calls may be called undelivered.
        self.manager.transition(
            run_id, "in_doubt", expected="running", reason="synthetic unknown outcome")
        self.assertTrue(unknown(attempts=0, call_id="call-clean"))

    async def test_hand_words_name_an_unknown_outcome_as_unknown(self):
        unknown = {"state": "dead_letter", "attempts": 3, "last_error": "timeout"}
        words = runner._dead_entry_refusal("сообщение", dict(unknown), reached="дошло")
        self.assertIn("НЕ ЗНАЮ, дошло ли сообщение", words)
        self.assertIn("3 попыток", words)
        self.assertNotIn("отменён владельцем", words)
        self.assertNotIn("закрыто без отправки", words)
        fresh = {"state": "dead_letter", "attempts": 0,
                 "last_error": "cancelled by owner before acceptance"}
        cancel = runner._dead_entry_refusal("файл «a.txt»", dict(fresh), reached="дошёл")
        self.assertIn("ход отменён владельцем до приёмки", cancel)
        self.assertIn("файл «a.txt»", cancel)
        other = {"state": "dead_letter", "attempts": 0,
                 "last_error": "unsendable by construction: proof missing"}
        self.assertIn("до сети", runner._dead_entry_refusal("сообщение", other, reached="дошло"))
        self.assertNotIn("отменён владельцем",
                         runner._dead_entry_refusal("сообщение", other, reached="дошло"))

    async def test_agent_error_handler_does_not_turn_an_unknown_dead_letter_into_failed(self):
        entry = {"state": "dead_letter", "attempts": 2, "last_error": "timeout",
                 "run_id": "run-unknown", "call_id": "call-unknown",
                 "purpose": "tool:send_message", "key": "telegram-outbox:run-unknown:tool:call-unknown"}
        with (patch.object(agent, "current_tool_execution", return_value={
                  "idempotency_key": entry["key"]}),
              patch.object(agent, "_direct_outbox_state", return_value=entry),
              patch.object(agent.tool_report, "note") as note):
            words = agent._direct_send_outcome("Сообщение", RuntimeError("ledger write failed"))
        self.assertIn("НЕ ЗНАЮ", words)
        self.assertNotIn("НЕ ушло", words)
        self.assertEqual(note.call_args.kwargs["outcome"], "in_doubt")


class DirectOutboxReplayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix="praxis-direct-outbox-")
        self.clock = MutableClock()
        self.old_outbox = runner._DIRECT_OUTBOX
        self.old_reconciled = runner._DIRECT_OUTBOX_RECONCILED
        self.old_email_ledger = runner._SCHEDULED_EMAIL_LEDGER
        runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
            Path(self.tempdir.name) / "outbox",
            clock=self.clock,
            base_backoff_seconds=1.0,
            max_backoff_seconds=10.0,
        )
        runner._DIRECT_OUTBOX_RECONCILED = set()
        runner._SCHEDULED_EMAIL_LEDGER = scheduled_email.ScheduledEmailLedger(
            Path(self.tempdir.name) / "scheduled-email", clock=self.clock,
        )

    async def asyncTearDown(self):
        runner._DIRECT_OUTBOX = self.old_outbox
        runner._SCHEDULED_EMAIL_LEDGER = self.old_email_ledger
        runner._DIRECT_OUTBOX_RECONCILED = self.old_reconciled
        self.tempdir.cleanup()

    async def test_periodic_recovery_reopens_a_journal_unreadable_at_startup(self):
        outbox = runner._direct_outbox()
        entry = outbox.prepare_text('telegram-outbox:startup-read-retry', peer_id=42,
                                    text='Reminder', run_id='run-startup', call_id='call-startup',
                                    purpose='test')
        active = outbox.begin_attempt(entry['key'])
        load = telegram_outbox.TelegramOutbox._load_state_locked

        def unavailable(store, path):
            if path.stem == entry['id']:
                raise telegram_outbox.TelegramOutboxIntegrityError('temporary I/O failure')
            return load(store, path)

        with patch.object(telegram_outbox.TelegramOutbox, '_load_state_locked', unavailable):
            reopened = telegram_outbox.TelegramOutbox(outbox.root, clock=self.clock)
            self.assertEqual(reopened.held_recovery_attempts(), {})

        self.assertEqual(reopened.held_recovery_attempts(), {entry['key']: active['attempt_event_id']})
        await runner._recover_startup_outbox_attempts(reopened)
        self.assertEqual(reopened.held_recovery_attempts(), {})
        self.assertEqual(reopened.pending()[0]['state'], 'retry')

    async def test_ordinary_dead_letter_receipt_remains_due_after_opening_the_store(self):
        root = runner._direct_outbox().root
        outbox = telegram_outbox.TelegramOutbox(root, clock=self.clock, max_attempts=1)
        entry = outbox.prepare_text('telegram-outbox:ordinary-final-failure', peer_id=42,
                                    text='Fixture', run_id='run-terminal', call_id='call-terminal',
                                    purpose='test')
        outbox.begin_attempt(entry['key'])
        failed = outbox.record_retry(entry['key'], 'ordinary terminal failure')
        reopened = telegram_outbox.TelegramOutbox(root, clock=self.clock)
        pending, = reopened.unsettled_dead_letters()
        self.assertEqual(pending['pending_settlement_id'], failed['pending_settlement_id'])
        reopened.settle_dead_letter(entry['key'], pending['pending_settlement_id'])
        again = telegram_outbox.TelegramOutbox(root, clock=self.clock)
        self.assertEqual(again.unsettled_dead_letters(), ())
        self.assertEqual(again.get(entry['key'])['state'], 'dead_letter')

    async def test_cancelled_entry_and_corrupt_marker_are_isolated_after_restart(self):
        outbox = runner._direct_outbox()
        cancelled = outbox.prepare_text('telegram-outbox:cancel-sidecar', peer_id=42,
                                        text='Fixture', run_id='run-cancel', call_id='cancel',
                                        purpose='test')
        neighbor = outbox.prepare_text('telegram-outbox:healthy-neighbor', peer_id=42,
                                       text='Fixture', run_id='run-healthy', call_id='healthy',
                                       purpose='test')
        retired = outbox.cancel(cancelled['key'], 'owner cancelled before sending')
        self.assertIn('pending_settlement_id', retired)
        outbox._settlement_path(retired['id']).write_text('{torn', encoding='utf-8')
        reopened = telegram_outbox.TelegramOutbox(outbox.root, clock=self.clock)
        pending, = reopened.unsettled_dead_letters()
        self.assertEqual(pending['pending_settlement_id'], retired['pending_settlement_id'])
        self.assertEqual([row['key'] for row in reopened.pending()], [neighbor['key']])
        reopened.settle_dead_letter(cancelled['key'], pending['pending_settlement_id'])
        self.assertEqual(reopened.unsettled_dead_letters(), ())

    async def test_startup_dead_letter_stays_visible_to_recovery_after_second_restart(self):
        outbox = runner._direct_outbox()
        entry = outbox.prepare_text('telegram-outbox:startup-last-attempt', peer_id=42,
                                    text='Reminder', run_id='run-startup', call_id='call-last',
                                    purpose='test')
        outbox.begin_attempt(entry['key'])
        telegram_outbox.TelegramOutbox(outbox.root, clock=self.clock, max_attempts=1)
        original_load = telegram_outbox.TelegramOutbox._load_state_locked

        def unavailable(store, path):
            if path.stem == entry['id']:
                raise telegram_outbox.TelegramOutboxIntegrityError('temporary I/O failure')
            return original_load(store, path)

        for unreadable in (True, False):
            with patch.object(telegram_outbox.TelegramOutbox, '_load_state_locked',
                              unavailable if unreadable else original_load):
                reopened = telegram_outbox.TelegramOutbox(outbox.root, clock=self.clock, max_attempts=1)
            with patch.object(runner, '_announce_direct_outbox_dead_letter', return_value=True) as announce:
                await runner._recover_startup_outbox_attempts(reopened)
                await runner._recover_startup_outbox_attempts(reopened)
            self.assertEqual(announce.call_count, int(unreadable))
        self.assertEqual(reopened.get(entry['key'])['state'], 'dead_letter')

    async def test_restart_recovers_dead_letter_written_by_the_runtime_recovery(self):
        outbox = runner._direct_outbox()
        entry = outbox.prepare_text('telegram-outbox:runtime-last-attempt', peer_id=42,
                                    text='Reminder', run_id='run-last', call_id='call-last',
                                    purpose='test')
        store = telegram_outbox.TelegramOutbox(outbox.root, clock=self.clock, max_attempts=1)
        active = store.begin_attempt(entry['key'])
        state, recovered = store.recover_attempt(entry['key'], active['attempt_event_id'],
                                                telegram_outbox.INTERRUPTED_TRANSPORT_REASON)
        self.assertTrue(recovered)
        self.assertEqual(state['state'], 'dead_letter')
        reopened = telegram_outbox.TelegramOutbox(outbox.root, clock=self.clock, max_attempts=1)
        with patch.object(runner, '_announce_direct_outbox_dead_letter', return_value=True) as announce:
            await runner._recover_startup_outbox_attempts(reopened)
        announce.assert_called_once()

    async def test_late_attempt_failure_does_not_change_the_new_owner(self):
        outbox = runner._direct_outbox()
        entry = outbox.prepare_text('telegram-outbox:late-failure', peer_id=42,
                                    text='Reminder', run_id='run-last', call_id='call-last',
                                    purpose='test')
        first = outbox.begin_attempt(entry['key'])
        outbox.recover_attempt(entry['key'], first['attempt_event_id'], 'fixture', prewire=True)
        current = outbox.begin_attempt(entry['key'])
        self.assertNotEqual(first['attempt_event_id'], current['attempt_event_id'])
        for error in (OSError('late failure'), runner.DirectOutboxUnsendable('late refusal')):
            error.outbox_attempt_event_id = first['attempt_event_id']
            permanent, _ = runner._record_direct_outbox_failure(entry['key'], error)
            self.assertFalse(permanent)
            self.assertEqual(outbox.get(entry['key']), current)

    async def test_accepted_text_is_never_sent_again(self):
        entry = runner._direct_outbox().prepare_text(
            "telegram-outbox:run-1:tool:call-1",
            peer_id=42,
            topic_id=101,
            reply_to=101,
            text="hello",
            run_id="run-1",
            call_id="call-1",
            purpose="tool:send_message",
        )
        entity = types.SimpleNamespace(id=42)
        send = AsyncMock(return_value=(
            types.SimpleNamespace(id=91), entry["random_id"],
        ))
        resolve = AsyncMock(return_value=entity)
        with (
            patch.object(agent, "direct_outbox_prepared", return_value=True),
            patch.object(runner, "_resolve_entity", resolve),
            patch.object(runner, "_send_message_idempotent", send),
        ):
            accepted = await runner._send_direct_outbox_entry(entry)
            replay = await runner._send_direct_outbox_entry(accepted)

        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(replay["receipt"]["message_id"], 91)
        self.assertEqual(send.await_count, 1)
        self.assertEqual(resolve.await_count, 1)
        self.assertEqual(send.await_args.kwargs["random_id"], entry["random_id"])
        self.assertEqual(send.await_args.kwargs["reply_to"], 101)

    async def test_exact_accepted_tool_replay_precedes_recent_text_dedup(self):
        entry = runner._direct_outbox().prepare_text(
            "telegram-outbox:run-replay-dedup:tool:call-1",
            peer_id=42, text="the accepted words", run_id="run-replay-dedup",
            call_id="call-1", purpose="tool:send_message",
        )
        entry = runner._direct_outbox().mark_accepted(
            entry["key"], message_id=191, random_id=entry["random_id"])
        execution = {
            "run_id": entry["run_id"], "call_id": entry["call_id"],
            "tool": "send_message", "idempotency_key": entry["key"],
            "replay": "idempotency_key",
        }
        entity = types.SimpleNamespace(
            id=42, first_name="Replay", last_name=None, username=None, title=None)
        with (
            patch.object(agent, "current_tool_execution", return_value=execution),
            patch.object(runner, "_threadsafe_result", return_value=entity),
            patch.object(runner.rooms, "is_frozen", return_value=False),
            patch.object(runner.telegram_followups.LEDGER, "recent_same_text",
                         return_value={"sent_at": 0, "id": "own-follow-up"}) as dedup,
            patch.object(runner, "_bind_direct_outbox_proof"),
            patch.object(agent, "project_direct_outbox_acceptance"),
        ):
            result = runner._sync_send_message("42", "the accepted words")

        self.assertNotIsInstance(result, agent.DirectSendRefusal)
        self.assertIn("191", str(result))
        dedup.assert_not_called()

    async def test_new_text_intent_still_uses_recent_text_dedup(self):
        execution = {
            "run_id": "run-new-dedup", "call_id": "call-new", "tool": "send_message",
            "idempotency_key": "telegram-outbox:run-new-dedup:tool:call-new",
        }
        entity = types.SimpleNamespace(
            id=42, first_name="Fresh", last_name=None, username=None, title=None)
        with (
            patch.object(agent, "current_tool_execution", return_value=execution),
            patch.object(runner, "_threadsafe_result", return_value=entity),
            patch.object(runner.rooms, "is_frozen", return_value=False),
            patch.object(runner.telegram_followups.LEDGER, "recent_same_text",
                         return_value={"sent_at": 0, "id": "existing-thread"}) as dedup,
        ):
            result = runner._sync_send_message("42", "a genuinely new repeat")

        self.assertIsInstance(result, agent.DirectSendRefusal)
        dedup.assert_called_once()
        self.assertEqual(runner._direct_outbox().pending(), ())

    async def test_explicit_file_and_media_refuse_a_frozen_peer_before_staging(self):
        source = Path(self.tempdir.name) / "frozen-source.txt"
        source.write_text("safe fixture", encoding="utf-8")
        entity = types.SimpleNamespace(
            id=42, first_name="Frozen", last_name=None, username=None, title=None)
        route = runner._route_from_reference("42")
        for media_kind in ("document", "photo"):
            with self.subTest(media_kind=media_kind):
                key = f"telegram-outbox:run-frozen-{media_kind}:tool:call-1"
                execution = {
                    "run_id": f"run-frozen-{media_kind}", "call_id": "call-1",
                    "tool": "send_file", "idempotency_key": key,
                }
                calls = []

                def resolve_only(_fn, _timeout):
                    calls.append("threadsafe")
                    if len(calls) == 1:
                        return route, entity, ""
                    raise AssertionError("frozen file reached the send boundary")

                with (
                    patch.object(agent, "current_tool_execution", return_value=execution),
                    patch.object(runner, "OWNER_ID", 42),
                    patch.object(runner, "_threadsafe_result", side_effect=resolve_only),
                    patch.object(runner.rooms, "is_frozen", return_value=True),
                    patch.object(runner, "_bind_direct_outbox_proof"),
                ):
                    result = runner._sync_send_file(
                        str(source), to="42", media_kind=media_kind)

                self.assertIsInstance(result, agent.DirectSendRefusal)
                self.assertIn("заморожен", str(result))
                self.assertEqual(calls, ["threadsafe"])
                self.assertIsNone(runner._direct_outbox().get(key, verify_file=False))

    async def test_final_outbox_door_holds_a_newly_frozen_file_without_an_attempt(self):
        source = Path(self.tempdir.name) / "frozen-final.txt"
        source.write_text("safe fixture", encoding="utf-8")
        entry = runner._direct_outbox().prepare_file(
            "telegram-outbox:run-frozen-final:tool:call-1",
            peer_id=42, source=source, visible_filename=source.name,
            mime="text/plain", caption="", run_id="run-frozen-final",
            call_id="call-1", purpose="tool:send_file",
        )
        self.clock.value = max(entry["not_before"], entry["next_attempt_at"]) + 1
        with (
            patch.object(runner.rooms, "is_frozen", return_value=True),
            patch.object(runner, "_run_cancel_requested", return_value=False),
            patch.object(runner, "_require_direct_outbox_proof"),
        ):
            with self.assertRaises(agent.DurableSideEffectPending):
                await runner._final_direct_outbox_door(entry, "tool:send_file")

        current = runner._direct_outbox().get(entry["key"])
        self.assertEqual((current["state"], current["attempts"]), ("pending", 0))

    async def test_frozen_room_does_not_destroy_an_accepted_file_replay(self):
        source = Path(self.tempdir.name) / "accepted-frozen.txt"
        source.write_text("safe fixture", encoding="utf-8")
        entry = runner._direct_outbox().prepare_file(
            "telegram-outbox:run-accepted-frozen:tool:call-1",
            peer_id=42, source=source, visible_filename=source.name,
            mime="text/plain", caption="", run_id="run-accepted-frozen",
            call_id="call-1", purpose="tool:send_file",
        )
        entry = runner._direct_outbox().mark_accepted(
            entry["key"], message_id=292, random_id=entry["random_id"])
        execution = {
            "run_id": entry["run_id"], "call_id": entry["call_id"],
            "tool": "send_file", "idempotency_key": entry["key"],
            "replay": "idempotency_key",
        }
        entity = types.SimpleNamespace(
            id=42, first_name="Frozen", last_name=None, username=None, title=None)
        route = runner._route_from_reference("42")
        with (
            patch.object(agent, "current_tool_execution", return_value=execution),
            patch.object(runner, "OWNER_ID", 42),
            patch.object(runner, "_threadsafe_result", return_value=(route, entity, "")),
            patch.object(runner.rooms, "is_frozen", return_value=True) as frozen,
            patch.object(runner, "_bind_direct_outbox_proof"),
            patch.object(agent, "project_direct_outbox_acceptance"),
        ):
            result = runner._sync_send_file(str(source), to="42")
            with self.assertRaises(runner._DirectOutboxSettled) as settled:
                await runner._final_direct_outbox_door(entry, "tool:send_file")

        self.assertIn("292", str(result))
        self.assertEqual(settled.exception.entry["receipt"]["message_id"], 292)
        frozen.assert_not_called()

    async def test_upgrade_retires_legacy_pending_task_message_without_network(self):
        """Pre-rail scheduled delivery has no fresh decision and is quarantined."""
        pending = runner._direct_outbox().prepare_text(
            "telegram-task:t1:occurrence-pending",
            peer_id=42, text="scheduled pending", run_id="schedule:t1",
            call_id="occurrence:pending", purpose="task:message",
        )
        retry = runner._direct_outbox().prepare_text(
            "telegram-task:t1:occurrence-retry",
            peer_id=42, text="scheduled retry", run_id="schedule:t1",
            call_id="occurrence:retry", purpose="task:message",
        )
        runner._direct_outbox().record_retry(retry["key"], "offline", now=self.clock.value)
        self.clock.value += 2.0
        resolve = AsyncMock(side_effect=AssertionError("legacy row reached network resolution"))
        send = AsyncMock(side_effect=AssertionError("legacy row reached Telegram transport"))
        with (
            patch.object(runner, "_resolve_entity", resolve),
            patch.object(runner, "_send_message_idempotent", send),
            patch.object(runner, "_announce_direct_outbox_dead_letter"),
        ):
            await runner._direct_outbox_once()
            await runner._direct_outbox_once()

        for entry in (pending, retry):
            retired = runner._direct_outbox().get(entry["key"])
            self.assertEqual(retired["state"], "dead_letter")
            self.assertIn("fresh due-time model decision", retired["last_error"])
        self.assertEqual(resolve.await_count, 0)
        self.assertEqual(send.await_count, 0)
        self.assertEqual(runner._direct_outbox().accepted(), ())

    async def test_clock_still_retries_fresh_send_tool_intent_without_model(self):
        entry = runner._direct_outbox().prepare_text(
            "telegram-outbox:run-1:tool:call-1",
            peer_id=42,
            text="fresh model-decided send",
            run_id="run-1",
            call_id="call-1",
            purpose="tool:send_message",
        )
        runner._direct_outbox().record_retry(entry["key"], "offline", now=self.clock.value)
        self.clock.value += 2.0
        resolve = AsyncMock(return_value=types.SimpleNamespace(id=42))
        send = AsyncMock(return_value=(types.SimpleNamespace(id=92), entry["random_id"]))
        with (
            patch.object(agent, "direct_outbox_prepared", return_value=True),
            patch.object(agent, "run_direct_outbox_accepted", return_value=True),
            patch.object(runner, "_resolve_entity", resolve),
            patch.object(runner, "_send_message_idempotent", send),
        ):
            await runner._direct_outbox_once()

        self.assertEqual(runner._direct_outbox().get(entry["key"])["state"], "accepted")
        self.assertEqual(resolve.await_count, 1)
        self.assertEqual(send.await_count, 1)

    async def test_file_replay_uses_staged_blob_but_visible_original_name(self):
        source = Path(self.tempdir.name) / "report.txt"
        source.write_text("result", encoding="utf-8")
        entry = runner._direct_outbox().prepare_file(
            "telegram-outbox:run-file:tool:call-file",
            peer_id=-10042,
            topic_id=7,
            reply_to=7,
            source=source,
            visible_filename="report.txt",
            mime="text/plain",
            caption="ready",
            run_id="run-file",
            call_id="call-file",
            purpose="tool:send_file",
        )
        self.assertTrue(runner._direct_outbox().ready(entry["key"]))
        send = AsyncMock(return_value=(
            types.SimpleNamespace(id=93), entry["random_id"],
        ))
        with (
            patch.object(agent, "direct_outbox_prepared", return_value=True),
            patch.object(runner, "_send_file_idempotent", send),
        ):
            accepted = await runner._send_direct_outbox_entry(
                entry, entity=types.SimpleNamespace(id=42),
            )

        item = send.await_args.args[1]
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(item.kind, "document")
        self.assertEqual(item.path.name, f"{entry['id']}.blob")
        self.assertEqual(send.await_args.kwargs["visible_filename"], "report.txt")
        self.assertEqual(send.await_args.kwargs["random_id"], entry["random_id"])
        self.assertEqual(send.await_args.kwargs["reply_to"], 7)

    async def test_startup_receipt_reconciles_before_strict_resume_care(self):
        entry = runner._direct_outbox().prepare_text(
            "telegram-outbox:run-recover:tool:call-send",
            peer_id=42,
            text="already accepted",
            run_id="run-recover",
            call_id="call-send",
            purpose="tool:send_message",
        )
        runner._direct_outbox().mark_accepted(
            entry["key"], message_id=96, random_id=entry["random_id"],
        )
        order = []

        def reconcile(accepted):
            order.append(("receipt", accepted["run_id"]))
            return True

        def resume(*, limit):
            order.append(("resume", limit))
            return [{
                "run_id": "run-recover", "plan_kind": "continue_checkpoint",
                "status": "completed", "phase": "checkpoint",
            }]

        with (
            patch.object(agent, "run_direct_outbox_accepted", side_effect=reconcile),
            patch.object(agent, "resume_durable_runs", side_effect=resume),
        ):
            await runner._direct_outbox_once()
            await runner._durable_resume_once()

        self.assertEqual(order, [("receipt", "run-recover"), ("resume", 20)])

    async def test_owner_file_acceptance_projects_one_pwa_delivery(self):
        source = Path(self.tempdir.name) / "voice-result.txt"
        source.write_text("result", encoding="utf-8")
        entry = runner._direct_outbox().prepare_file(
            "telegram-outbox:run-owner-file:tool:call-file",
            peer_id=42,
            source=source,
            visible_filename="voice-result.txt",
            mime="text/plain",
            caption="Готово",
            run_id="run-owner-file",
            call_id="call-file",
            purpose="tool:send_file",
        )
        accepted = runner._direct_outbox().mark_accepted(
            entry["key"], message_id=101, random_id=entry["random_id"],
        )
        emit = Mock(return_value={"id": "delivery-test"})
        with (
            patch.object(runner, "OWNER_ID", 42),
            patch.object(agent, "run_direct_outbox_accepted", return_value=True),
            patch.object(runner.owner_delivery.LEDGER, "emit", emit),
        ):
            self.assertTrue(await runner._reconcile_direct_outbox_entry(accepted))
            self.assertTrue(await runner._reconcile_direct_outbox_entry(accepted))
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[0], "file_ready")
        self.assertEqual(emit.call_args.kwargs["transports"], ("pwa",))
        self.assertEqual(emit.call_args.kwargs["correlation"]["run_id"], "run-owner-file")

    async def test_a_note_to_herself_wakes_her_and_never_reaches_the_owner(self):
        """⚠ КОНТРАКТ ИЗМЕНЁН 13.08, И ЭТО ПОЧИНКА ЖИВОГО ДЕФЕКТА.

        Раньше `note` уходил Егору в личку текстом «[напоминание] {goal}». 13.08 в 17:19
        так к нему приехала её инженерная заметка СЕБЕ: «вернуться к предложенной починке
        отправки медиа только при новом подтверждённом дефекте — спроектировать
        read-after-write проверку message.media/type, отдельно записывать RPC acceptance
        и не допускать дубликатов при таймаутах». Она писала себе; прочитал он, да ещё с
        машинным префиксом в её собственном канале.

        Корень был в словаре видов: `note` описан как «напоминание себе/владельцу», то
        есть с двумя адресатами разом, — и раннер разрешал двусмысленность в пользу
        владельца ВСЕГДА. Сказать что-то человеку к сроку уже умеет `message` со своим
        `target`. Значит `note` — про неё: он будит её, как `wake`.
        """
        task = {
            "id": "note-1",
            "kind": "note",
            "goal": "вернуться к починке медиа при новом подтверждённом дефекте",
            "when": "2030-01-01T10:00",
            "created": "2029-12-01T10:00",
        }
        woken = []
        send = AsyncMock(side_effect=AssertionError("заметка себе ушла человеку"))

        async def _wake(goal, **kwargs):
            woken.append(goal)
            await kwargs["on_open"]()
            kwargs["on_run"]("run-note")

        with (
            patch.object(runner, "OWNER_ID", 42),
            patch.object(runner, "_send_message_idempotent", send),
            patch.object(runner, "_wake_pass", side_effect=_wake),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "claim_open"),
            patch.object(tasks, "mark_fired") as mark,
        ):
            await runner._fire_due_tasks()

        self.assertEqual(woken, [task["goal"]])
        mark.assert_called_once_with(task["id"])
        self.assertEqual(send.await_count, 0)
        self.assertEqual(runner._direct_outbox().accepted(), ())

    async def test_a_timed_word_to_a_person_requires_a_fresh_cognitive_decision(self):
        """A due social intention never creates transport merely because time elapsed."""
        task = {
            "id": "msg-1",
            "kind": "message",
            "goal": "Happy birthday — I hope today is kind to you.",
            "target": "@friend_fixture",
            "target_id": 4242,
            "when": "2030-01-01T10:00",
            "created": "2029-12-01T10:00",
            "author": "app",
        }
        woken = []
        send = AsyncMock(side_effect=AssertionError("old intention bypassed reassessment"))

        async def _wake(goal, **kwargs):
            woken.append((goal, kwargs["source_id"], kwargs.get("scheduled_target_id")))
            await kwargs["on_open"]()
            kwargs["on_run"]("run-message-reassessment")

        with (
            patch.object(runner, "_send_message_idempotent", send),
            patch.object(runner, "_claim_scheduled_text",
                         AsyncMock(side_effect=AssertionError("old intent entered outbox"))),
            patch.object(runner, "_wake_pass", side_effect=_wake),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "claim_open") as claim,
            patch.object(tasks, "mark_fired") as mark,
        ):
            await runner._fire_due_tasks()

        prompt, source, principal = woken[0]
        self.assertIs(source, task)
        self.assertEqual(principal, task["target_id"],
                         "due-time frame must bind the addressed person's live dossier")
        for evidence in (task["target"], task["goal"], task["created"], task["author"]):
            self.assertIn(str(evidence), prompt)
        self.assertIn("Old intention is evidence, not a command", prompt)
        self.assertIn("relationship, moderation, or boundary changes", prompt)
        self.assertIn("Make a fresh decision now", prompt)
        claim.assert_called_once_with(task["id"], "message")
        mark.assert_called_once_with(task["id"])
        self.assertEqual(send.await_count, 0)
        self.assertEqual(runner._direct_outbox().accepted(), ())
        production = (Path(tasks.__file__).read_text(encoding="utf-8")
                      + Path(runner.__file__).read_text(encoding="utf-8"))
        self.assertNotIn("Alex", production)

    async def test_email_disabled_notification_is_claimed_before_mark_fired(self):
        task = {
            "id": "email-1",
            "kind": "email",
            "goal": "send the report",
            "target": "owner@example.invalid",
            "when": "2030-01-01T10:00",
            "created": "2029-12-01T10:00",
            "status": "pending",
        }
        tasks._save([row for row in tasks._load() if row.get('id') != task['id']] + [task])
        observed = []

        def mark_fired(task_id):
            rows = runner._direct_outbox().accepted()
            observed.append((task_id, len(rows), rows[0]["purpose"] if rows else ""))

        send = AsyncMock(side_effect=lambda _entity, _text, **kwargs: (
            types.SimpleNamespace(id=95), kwargs["random_id"],
        ))
        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "0", "PRAXIS_OWNER_ID": "42"}),
            patch.object(runner, "OWNER_ID", 42),
            patch.object(runner, "_send_message_idempotent", send),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "mark_fired", side_effect=mark_fired),
        ):
            await runner._fire_due_tasks()

        self.assertEqual(observed, [("email-1", 1, "task:email-disabled")])
        self.assertEqual(send.await_count, 1)

    async def test_recurring_email_disabled_notices_survive_same_text_dedupe(self):
        first = {
            "id": "email-recurring",
            "kind": "email",
            "goal": "send the report",
            "target": "owner@example.invalid",
            "when": "2030-01-01T10:00",
            "created": "2029-12-01T10:00",
            "status": "pending",
        }
        second = {**first, "when": "2030-01-02T10:00"}
        send = AsyncMock(side_effect=lambda _entity, _text, **kwargs: (
            types.SimpleNamespace(id=95), kwargs["random_id"],
        ))
        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "0", "PRAXIS_OWNER_ID": "42"}),
            patch.object(runner, "OWNER_ID", 42),
            patch.object(runner, "_send_message_idempotent", send),
            patch.object(tasks, "due", side_effect=[[first], [second], [second]]),
            patch.object(tasks, "mark_fired") as mark,
        ):
            other = [row for row in tasks._load() if row.get('id') != first['id']]
            tasks._save(other + [first])
            await runner._fire_due_tasks()
            tasks._save(other + [second])
            await runner._fire_due_tasks()
            await runner._fire_due_tasks()

        self.assertEqual(send.await_count, 2)
        self.assertEqual([call.args[0] for call in mark.call_args_list],
                         ["email-recurring"] * 3)
        accepted = runner._direct_outbox().accepted()
        self.assertEqual(len(accepted), 2)
        self.assertEqual(len({entry["call_id"] for entry in accepted}), 2)

        ordinary = dict(peer_id=42, text="same words", run_id="run-ordinary",
                        purpose="tool:reply")
        first_call = runner._direct_outbox().prepare_text(
            "ordinary-call-1", call_id="call-1", **ordinary)
        repeated_call = runner._direct_outbox().prepare_text(
            "ordinary-call-2", call_id="call-2", **ordinary)
        self.assertEqual(repeated_call["key"], first_call["key"])

    async def test_cancelled_email_reminder_snapshot_cannot_claim_telegram(self):
        task = self._scheduled_email_task('cancelled-reminder')
        tasks._save([dict(row, status='cancelled') if row.get('id') == task['id'] else row
                     for row in tasks._load()])
        with (patch.dict(os.environ, {'PRAXIS_EMAIL_AUTONOMOUS': '0', 'PRAXIS_OWNER_ID': '42'}),
              patch.object(runner, 'OWNER_ID', 42),
              patch.object(runner, '_send_message_idempotent', new_callable=AsyncMock) as send):
            self.assertFalse(await runner._fire_task(task))
        send.assert_not_awaited()
        self.assertEqual(runner._direct_outbox().pending(), ())

    async def test_deferred_email_disabled_notice_rechecks_owner_at_the_wire(self):
        for rotation in ("before_scan", "during_transport_preparation"):
            with self.subTest(rotation=rotation):
                task = self._scheduled_email_task(f"email-disabled-{rotation}")
                runner._DIRECT_OUTBOX = telegram_outbox.TelegramOutbox(
                    Path(self.tempdir.name) / rotation, clock=self.clock)
                outbox = runner._direct_outbox()
                key, _, _ = runner._scheduled_outbox_identity(task, "email-disabled")
                old_owner, new_owner = 42, 43

                with (patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "0",
                                              "PRAXIS_OWNER_ID": str(old_owner)}),
                      patch.object(runner, "OWNER_ID", old_owner),
                      patch.object(runner, "_send_message_idempotent",
                                   new_callable=AsyncMock) as first_send,
                      patch.object(outbox, "ready", return_value=False)):
                    self.assertTrue(await runner._fire_task(task))
                    first_send.assert_not_awaited()
                pending = outbox.get(key)
                self.assertEqual(pending["peer_id"], old_owner)
                self.assertNotIn(pending["state"], {"accepted", "dead_letter"})
                self.clock.value = pending["next_attempt_at"] + 1
                wire = AsyncMock(return_value=(types.SimpleNamespace(id=96), pending["random_id"]))
                prepared = []

                def rotate():
                    runner.OWNER_ID = new_owner
                    os.environ["PRAXIS_OWNER_ID"] = str(new_owner)
                    self.assertEqual(runner._owner_dm(), (new_owner, ""))

                async def transport(*_args, **kwargs):
                    prepared.append(outbox.get(key)["state"])
                    if rotation == "during_transport_preparation":
                        rotate()
                    await kwargs["before_send"]()
                    return await wire()

                with (patch.dict(os.environ, {"PRAXIS_OWNER_ID": str(old_owner)}),
                      patch.object(runner, "OWNER_ID", old_owner),
                      patch.object(runner, "_resolve_entity", new_callable=AsyncMock,
                                   return_value=old_owner) as resolve,
                      patch.object(runner, "_send_message_idempotent", side_effect=transport)):
                    if rotation == "before_scan":
                        rotate()
                    await runner._direct_outbox_once()
                wire.assert_not_awaited()
                current = outbox.get(key)
                self.assertNotEqual(current["state"], "accepted")
                self.assertEqual(current["peer_id"], old_owner)
                self.assertEqual(current["random_id"], pending["random_id"])
                if rotation == "during_transport_preparation":
                    self.assertEqual(prepared, ["in_flight"])
                else:
                    resolve.assert_not_awaited()

    def _scheduled_email_task(self, task_id="email-2"):
        task = {
            "id": task_id, "kind": "email", "goal": "send the report",
            "target": "owner@example.invalid", "when": "2030-01-01T10:00",
            "status": "pending",
        }
        rows = [row for row in tasks._load() if row.get("id") != task_id]
        rows.append(task)
        tasks._save(rows)
        return task

    async def test_autonomous_email_has_durable_intent_and_attempt_at_send_boundary(self):
        task = self._scheduled_email_task()
        key = scheduled_email.occurrence_key(task)
        observed = []

        def send_email(*args):
            entry = runner._scheduled_email_ledger().get(key)
            observed.append((entry["state"], entry["attempts"], entry["intent"], args))
            return "Отправлено → owner@example.invalid"

        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "1"}),
            patch.object(agent, "tool_send_email", side_effect=send_email),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "mark_fired") as mark,
        ):
            await runner._fire_due_tasks()
            await runner._fire_due_tasks()  # even a failed prior task mark cannot resend

        entry = runner._scheduled_email_ledger().get(key)
        self.assertEqual(entry["state"], "accepted")
        self.assertEqual([row[:2] for row in observed], [("in_flight", 1)])
        self.assertEqual(observed[0][2], entry["intent"])
        self.assertEqual(observed[0][3], (task["target"], task["goal"][:80], task["goal"]))
        self.assertEqual(mark.call_count, 2)

    async def test_disabling_autosend_retains_the_existing_occurrence_outcome(self):
        ledger = runner._scheduled_email_ledger()
        for state in ('accepted', 'in_flight', 'pending'):
            with self.subTest(state=state):
                task = self._scheduled_email_task('flag-change-' + state)
                key = ledger.prepare(task)['key']
                attempt = ledger.begin_attempt(key) if state != 'pending' else None
                if state == 'accepted':
                    ledger.finish(key, attempt['attempt_id'], 'accepted', 'fixture receipt')
                with (patch.dict(os.environ, {'PRAXIS_EMAIL_AUTONOMOUS': '0'}),
                      patch.object(runner, '_claim_scheduled_text', new_callable=AsyncMock) as notify,
                      patch.object(agent, 'tool_send_email') as send,
                      patch.object(tasks, 'due', return_value=[task]),
                      patch.object(tasks, 'mark_fired') as mark):
                    await runner._fire_due_tasks()
                if state == 'pending':
                    mark.assert_not_called()
                else:
                    mark.assert_called_once_with(task['id'])
                notify.assert_not_awaited()
                send.assert_not_called()
                self.assertEqual(ledger.get(key)['state'], 'unknown' if state == 'in_flight' else state)

    async def test_enabling_autosend_keeps_an_existing_telegram_occurrence_claim(self):
        task = self._scheduled_email_task('flag-change-telegram')
        key, run, call = runner._scheduled_outbox_identity(task, 'email-disabled')
        outbox = runner._direct_outbox()
        outbox.prepare_text(key, peer_id=42, text='Reminder', run_id=run, call_id=call,
                            purpose='task:email-disabled')
        with (patch.dict(os.environ, {'PRAXIS_EMAIL_AUTONOMOUS': '1'}),
              patch.object(agent, 'tool_send_email') as send,
              patch.object(tasks, 'due', return_value=[task]),
              patch.object(tasks, 'mark_fired') as mark):
            await runner._fire_due_tasks()
        mark.assert_called_once_with(task['id'])
        send.assert_not_called()
        self.assertEqual(outbox.get(key)['state'], 'pending')

    async def test_autonomous_email_exception_becomes_unknown_receipt_not_silent_done(self):
        task = self._scheduled_email_task("email-exception")
        key = scheduled_email.occurrence_key(task)
        send = Mock(side_effect=RuntimeError("synthetic post-claim failure"))
        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "1"}),
            patch.object(agent, "tool_send_email", send),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "mark_fired") as mark,
        ):
            await runner._fire_due_tasks()
            await runner._fire_due_tasks()

        entry = runner._scheduled_email_ledger().get(key)
        self.assertEqual(entry["state"], "unknown")
        self.assertIn("synthetic post-claim failure", entry["receipt"]["detail"])
        self.assertEqual(send.call_count, 1)
        self.assertEqual(mark.call_count, 2)

    async def test_recovered_in_flight_email_is_unknown_and_never_resent(self):
        task = self._scheduled_email_task("email-restart")
        ledger = runner._scheduled_email_ledger()
        prepared = ledger.prepare(task)
        ledger.begin_attempt(prepared["key"])
        send = Mock(side_effect=AssertionError("blind SMTP retry after restart"))
        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "1"}),
            patch.object(agent, "tool_send_email", send),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "mark_fired") as mark,
        ):
            await runner._fire_due_tasks()
            await runner._fire_due_tasks()

        entry = ledger.get(prepared["key"])
        self.assertEqual(entry["state"], "unknown")
        self.assertEqual(entry["attempts"], 1)
        self.assertIn("interrupted", entry["receipt"]["detail"])
        send.assert_not_called()
        self.assertEqual(mark.call_count, 2)

    async def test_unknown_email_outcome_is_terminal_without_duplicate(self):
        task = self._scheduled_email_task("email-unknown")
        key = scheduled_email.occurrence_key(task)
        send = Mock(return_value="НЕ ЗНАЮ, ушло ли письмо: synthetic timeout")
        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "1"}),
            patch.object(agent, "tool_send_email", send),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "mark_fired"),
        ):
            await runner._fire_due_tasks()
            await runner._fire_due_tasks()

        self.assertEqual(runner._scheduled_email_ledger().get(key)["state"], "unknown")
        self.assertEqual(send.call_count, 1)

    async def test_ambiguous_negative_email_outcome_is_unknown_not_pre_wire_retry(self):
        task = self._scheduled_email_task("email-ambiguous-negative")
        key = scheduled_email.occurrence_key(task)
        send = Mock(return_value=(
            "Не отправилось: SMTPServerDisconnected после DATA; "
            "фраза «до передачи письма» не подтверждает no-effect"))
        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "1"}),
            patch.object(agent, "tool_send_email", send),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "mark_fired") as mark,
        ):
            await runner._fire_due_tasks()
            await runner._fire_due_tasks()

        entry = runner._scheduled_email_ledger().get(key)
        self.assertEqual(entry["state"], "unknown")
        self.assertEqual(entry["attempts"], 1)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(mark.call_count, 2)

    async def test_pre_wire_email_refusal_retries_the_same_immutable_intent(self):
        task = self._scheduled_email_task("email-pre-wire")
        key = scheduled_email.occurrence_key(task)
        send = Mock(side_effect=[
            "Не отправилось (упало на стадии «соединение с SMTP», до передачи письма): offline",
            "Отправлено → owner@example.invalid",
        ])
        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "1"}),
            patch.object(agent, "tool_send_email", send),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "mark_fired") as mark,
        ):
            await runner._fire_due_tasks()
            pending = runner._scheduled_email_ledger().get(key)
            self.assertEqual(pending["state"], "pending")
            self.assertEqual(pending["attempts"], 1)
            mark.assert_not_called()
            original_intent = dict(pending["intent"])

            await runner._fire_due_tasks()

        accepted = runner._scheduled_email_ledger().get(key)
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(accepted["attempts"], 2)
        self.assertEqual(accepted["intent"], original_intent)
        self.assertEqual(send.call_count, 2)
        mark.assert_called_once_with(task["id"])
    async def test_cancel_after_email_attempt_claim_suppresses_smtp(self):
        task = self._scheduled_email_task("email-cancel-after-claim")
        ledger = runner._scheduled_email_ledger()
        key = scheduled_email.occurrence_key(task)
        real_begin = ledger.begin_attempt

        def begin_and_cancel(occurrence_key):
            claimed = real_begin(occurrence_key)
            self.assertTrue(tasks.cancel(task["id"]))
            return claimed

        send = Mock()
        with (
            patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "1"}),
            patch.object(agent, "tool_send_email", send),
            patch.object(ledger, "begin_attempt", side_effect=begin_and_cancel),
            patch.object(tasks, "due", return_value=[task]),
            patch.object(tasks, "mark_fired") as mark,
        ):
            await runner._fire_due_tasks()

        send.assert_not_called()
        mark.assert_not_called()
        entry = ledger.get(key)
        self.assertEqual((entry["state"], entry["attempts"]), ("pending", 1))
        self.assertIn("cancelled", entry["events"][-1]["detail"])

    async def test_scheduled_email_first_use_fsyncs_root_chain_before_smtp(self):
        base = Path(self.tempdir.name)
        root = base / "scheduled-root" / "nested" / "ledger"
        real_sync = scheduled_email.sync_directory
        real_replace = scheduled_email.replace_text
        seen: list[Path] = []

        def observe(path):
            seen.append(Path(path))
            return real_sync(path)

        def replace(path, text):
            seen.append(Path(path).parent)
            return real_replace(path, text)

        with (patch.object(scheduled_email, "sync_directory", side_effect=observe),
              patch.object(scheduled_email, "replace_text", side_effect=replace)):
            ledger = scheduled_email.ScheduledEmailLedger(root)
            ledger.prepare(self._scheduled_email_task("email-root-durability"))

        self.assertTrue({base, root.parent.parent, root.parent, root}.issubset(seen),
                        f"scheduled email root chain was not persisted: {seen}")

    async def test_scheduled_email_reopen_confirms_ancestors_before_smtp(self):
        base = Path(self.tempdir.name)
        root = base / "reopen-root" / "nested" / "ledger"
        task = self._scheduled_email_task("email-root-reopen")
        synced = set()
        real_sync = scheduled_email.sync_directory

        def sync(path):
            real_sync(path)
            synced.add(Path(path))

        with patch.object(scheduled_email, "sync_directory", side_effect=OSError("first fsync failed")):
            with self.assertRaisesRegex(OSError, "first fsync failed"):
                scheduled_email.ScheduledEmailLedger(root)
        self.assertTrue(root.is_dir(), "names are visible but not confirmed durable")
        observed = []

        def smtp(*_args):
            observed.append(set(synced))
            return "Отправлено → owner@example.invalid"

        with (patch.object(scheduled_email, "sync_directory", side_effect=sync),
              patch.object(agent, "tool_send_email", side_effect=smtp) as send,
              patch.dict(os.environ, {"PRAXIS_EMAIL_AUTONOMOUS": "1"}),
              patch.object(tasks, "due", return_value=[task]),
              patch.object(tasks, "mark_fired")):
            runner._SCHEDULED_EMAIL_LEDGER = scheduled_email.ScheduledEmailLedger(root)
            await runner._fire_due_tasks()

        send.assert_called_once()
        self.assertTrue({base, root.parent.parent, root.parent}.issubset(observed[0]), observed)
        self.assertEqual(runner._SCHEDULED_EMAIL_LEDGER.get(scheduled_email.occurrence_key(task))["state"],
                         "accepted")


if __name__ == "__main__":
    unittest.main()
