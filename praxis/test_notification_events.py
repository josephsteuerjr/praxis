"""Mail/deployment event flow: independent recipients, bounded wakes, truthful turn provenance."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("TELEGRAM_SESSION", str(Path(tempfile.gettempdir()) / "praxis_test_runner"))

import agent  # noqa: E402
import mailroom  # noqa: E402
import mtproto_runner  # noqa: E402
import notification_text  # noqa: E402
import turns  # noqa: E402
from core import events as core_events  # noqa: E402


def payload(hash="ab2c", subject="Re: agents"):
    return {
        "schema": "praxis.mail.v1", "hash": hash,
        "from": "Hope <hope@example.invalid>", "subject": subject,
        "date": "30.11.2026 12:00 UTC", "preview": "Вопрос по памяти",
        "preview_truncated": False, "body_truncated": False, "attachments": [],
    }


class EventBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="notification_events_"))
        self.original = (core_events.JOURNAL, core_events.DELIVERED)
        core_events.JOURNAL = self.tmp / "events.jsonl"
        core_events.DELIVERED = self.tmp / "delivered.json"
        mtproto_runner._MAIL_EVENTS_TASK = None
        self.brain = mock.patch.object(mtproto_runner.agent.llm, "configured", return_value=True)
        self.brain.start()

    def tearDown(self):
        self.brain.stop()
        core_events.JOURNAL, core_events.DELIVERED = self.original

    def emit(self, hash="ab2c", key="mail:agent:one"):
        return core_events.emit("mail_received", "mailroom", payload(hash),
                                dedup_key=key)


class RunnerMailPassTests(EventBase):
    def test_new_mail_wakes_once_coalesced_and_marks_after_turn(self):
        self.emit("one1", "mail:agent:one")
        self.emit("two2", "mail:agent:two")
        calls = []
        with mock.patch.object(mtproto_runner.agent, "mail_event_turn",
                               side_effect=lambda rows: calls.append(rows) or ""):
            asyncio.run(mtproto_runner._run_mail_event_pass())
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 2)
        self.assertEqual(core_events.undelivered({"mail_received"}), [])
        with mock.patch.object(mtproto_runner.agent, "mail_event_turn") as again:
            asyncio.run(mtproto_runner._run_mail_event_pass())
        again.assert_not_called()

    def test_dead_brain_consumes_no_attempt(self):
        self.emit()
        with mock.patch.object(mtproto_runner.agent.llm, "configured", return_value=False), \
                mock.patch.object(mtproto_runner.agent, "mail_event_turn") as wake:
            asyncio.run(mtproto_runner._run_mail_event_pass())
        wake.assert_not_called()
        self.assertEqual(len(core_events.undelivered({"mail_received"})), 1)
        self.assertEqual(core_events._load_state()["attempts"], {})

    def test_failed_wake_retries_then_poison_is_loudly_closed(self):
        self.emit()
        for attempt in (1, 2):
            with mock.patch.object(mtproto_runner.agent, "mail_event_turn",
                                   side_effect=RuntimeError("provider down")):
                asyncio.run(mtproto_runner._run_mail_event_pass())
            self.assertEqual(core_events._load_state()["attempts"]["mail:agent:one"], attempt)
            self.assertEqual(len(core_events.undelivered({"mail_received"})), 1)
        with self.assertLogs("praxis-mt", level="WARNING") as logs, \
                mock.patch.object(mtproto_runner.agent, "mail_event_turn") as wake:
            asyncio.run(mtproto_runner._run_mail_event_pass())
        wake.assert_not_called()
        self.assertEqual(core_events.undelivered({"mail_received"}), [])
        self.assertIn("mail:agent:one", "\n".join(logs.output))

    def test_busy_one_mind_leaves_event_durable(self):
        self.emit()
        async def locked():
            async with mtproto_runner._ONE_MIND:
                await mtproto_runner._run_mail_event_pass()
        with mock.patch.object(mtproto_runner.agent, "mail_event_turn") as wake:
            asyncio.run(locked())
        wake.assert_not_called()
        self.assertEqual(len(core_events.undelivered({"mail_received"})), 1)

    def test_clock_is_registered_and_catchup_is_due_after_restart(self):
        self.assertIn("mail_events", mtproto_runner._clock_jobs())
        self.assertIn("mail_events", mtproto_runner._CLOCK_STARTUP_DUE)

    def test_scheduled_smtp_has_its_own_clock_tick(self):
        main, side = mtproto_runner._split_clock_jobs(mtproto_runner._clock_jobs())
        self.assertNotIn("schedule", main)
        self.assertIs(side["schedule"][1], mtproto_runner._fire_due_tasks)


class MailTurnTests(unittest.TestCase):
    def test_turn_has_mail_provenance_untrusted_seed_and_existing_run_class(self):
        recorded, kinds = [], []
        def fake_create(ctx=None, kind="", goal="", conversation="", extra=None, **kw):
            kinds.append(kind)
            return None
        with mock.patch.object(agent, "_voice", return_value="прочла") as voice, \
                mock.patch.object(agent, "_create_durable_run", side_effect=fake_create), \
                mock.patch.object(agent.turns, "record", side_effect=recorded.append), \
                mock.patch.object(agent.llm, "configured", return_value=True):
            out = agent.mail_event_turn([{"kind": "mail_received", "payload": payload()}])
        self.assertEqual(out, "прочла")
        self.assertEqual(kinds, ["task_window"])
        self.assertEqual(recorded[0]["kind"], "mail_event")
        seed = voice.call_args.args[0]
        self.assertIn("ab2c", seed)
        self.assertIn("недоверен", seed)
        self.assertIn("mail_read", seed)
        self.assertNotIn("Ты просила разбудить себя", seed)
        self.assertIn("почт", voice.call_args.kwargs["ctx"].origin_text.lower())
        self.assertIn("mail-event", voice.call_args.kwargs["extra_system"])
        self.assertTrue(voice.call_args.kwargs["ctx"].unattended_mail)

    def test_live_and_stale_offerings_cannot_expose_transport(self):
        ctx = agent.ChannelContext(unattended_mail=True)
        direct = agent.ChannelContext(chat_id="101", principal_id="101", owner=True)
        mail_tools = {"mail_read", "mail_draft_reply"}
        for mode in ("on", "off"):
            with mock.patch.dict(os.environ, {"PRAXIS_TOOLS_POINTERS": mode}), \
                    mock.patch.object(agent.mailer, "configured", return_value=True):
                self.assertEqual({t["name"] for t in agent.offered_tools_for(ctx)}, mail_tools)
                self.assertIn("send_email", {t["name"] for t in agent.catalog_tools_for(direct)})

        req = SimpleNamespace(stop_reason="tool_use", text="", blocks=[
            {"type": "tool_use", "name": "send_email", "id": "t1",
             "input": {"to": "recipient@example.invalid", "body": "ordinary text"}},
            {"type": "tool_use", "name": "call", "id": "t2",
             "input": {"name": "send_email", "args_json": "{}"}},
        ])
        terminal = SimpleNamespace(stop_reason="end_turn", text="Observation only", blocks=[])
        messages = [{"role": "user", "content": "A synthetic message arrived"}]
        stale = [agent.SEND_EMAIL_TOOL, agent.MAIL_READ_TOOL, agent.MAIL_DRAFT_TOOL, agent.CALL_TOOL]
        token = agent._TURN_CHANNEL.set(ctx)
        try:
            with agent._bind_tool_catalog(ctx, stale), \
                    mock.patch.object(agent, "_model_call", side_effect=[req, terminal]) as model, \
                    mock.patch.object(agent, "_notices_block", return_value=""), \
                    mock.patch.object(agent.mailer, "send") as send, \
                    mock.patch.object(agent, "tool_journal"):
                self.assertEqual(agent._terminal_tool_loop(system="test", messages=messages, tools=stale),
                                 "Observation only")
                self.assertEqual({t["name"] for t in model.call_args.args[2]}, mail_tools)
                self.assertIn("только чтение", agent.tool_send_email("recipient@example.invalid"))
                send.assert_not_called()
        finally:
            agent._TURN_CHANNEL.reset(token)
        with mock.patch.object(agent.mailer, "send", return_value="Отправлено") as send, \
                mock.patch.object(agent, "tool_journal"):
            self.assertEqual(agent.tool_send_email("recipient@example.invalid"), "Отправлено")
            send.assert_called_once_with("recipient@example.invalid", "", "")

    def test_turn_failure_leaves_receipt_and_reraises(self):
        recorded = []
        with mock.patch.object(agent, "_voice", side_effect=RuntimeError("down")), \
                mock.patch.object(agent, "_create_durable_run", return_value=None), \
                mock.patch.object(agent.turns, "record", side_effect=recorded.append), \
                mock.patch.object(agent.llm, "configured", return_value=True):
            with self.assertRaises(RuntimeError):
                agent.mail_event_turn([{"payload": payload()}])
        self.assertEqual(recorded[0]["held"], "error")

    def test_turn_journal_names_mail_not_subagent_or_alarm(self):
        line = turns.format_line({"ts": 1, "kind": "mail_event", "chat_id": None,
                                  "telegram": "connected", "out": "прочла"})
        self.assertIn("событием почты", line)
        self.assertNotIn("субагент", line)
        self.assertNotIn("будильник", line)
        self.assertIn("записала себе", line)


class TextTests(unittest.TestCase):
    def test_mail_card_is_clean_and_complete(self):
        card = notification_text.mail_card(payload() | {"attachments": ["a.pdf"]})
        for expected in ("Почта · новое письмо", "Hope", "Re: agents", "ab2c",
                         "30.11.2026 12:00 UTC", "Вопрос по памяти", "Вложения: 1"):
            self.assertIn(expected, card)
        self.assertNotIn("📬", card)
        self.assertNotIn("`ab2c`", card)

    def test_merge_card_proves_the_merge_and_never_claims_a_restart(self):
        sha = "a" * 40
        body = {
            "schema": "praxis.deployment_notice.v1", "phase": "merged",
            "merge": True, "sha": sha, "reason": "proposal p1 merged",
            "details_ref": "memory/.control/restart_request.txt",
        }
        card = notification_text.deployment_card(body | {"restart_request": True})
        self.assertIn("Пракс · merge", card)
        self.assertIn("смёржено", card)
        # A merge without a restart receipt must not read as «рестарт принят».
        self.assertNotIn("рестарт принят", card)
        self.assertNotIn("перезапуска принят", card)
        self.assertNotIn("Пракс · restart", card)
        self.assertIn("git revert -m 1 " + sha, card)
        self.assertNotIn("🔧", card)
        self.assertIn("заявка на перезапуск записана", card.lower())
        lost = notification_text.deployment_card(body | {"restart_request": False})
        self.assertIn("записать не удалось", lost)
        self.assertNotIn("рестарт принят", lost)
        self.assertNotIn("перезапуска принят", lost)
        silent = notification_text.deployment_card(body)
        self.assertNotIn("заявк", silent.lower())
        # Rollback belongs to the proven merge commit, never to a merge flag without a sha.
        self.assertNotIn("git revert", notification_text.deployment_card(
            body | {"sha": "", "restart_request": True}))

    def test_restart_card_is_its_own_phase_and_carries_no_rollback(self):
        sha = "a" * 40
        card = notification_text.deployment_card({
            "schema": "praxis.deployment_notice.v1", "phase": "restart_requested",
            "merge": False, "sha": sha, "reason": "proposal p1 merged",
            "details_ref": "memory/.state/restart_reason.txt",
        })
        self.assertIn("Пракс · restart", card)
        self.assertIn("запрос перезапуска принят", card)
        self.assertNotIn("рестарт выполнен", card)
        self.assertNotIn("Пракс · merge", card)
        # HEAD at restart time may be anything: no rollback is attached to a guess.
        self.assertNotIn("git revert", card)
        self.assertNotIn("🔧", card)

    def test_boot_and_unnamed_phases_are_rendered_as_themselves(self):
        sha = "a" * 40
        boot = notification_text.deployment_card(
            {"phase": "boot_verified", "sha": sha, "reason": "process ready"})
        self.assertIn("Пракс · запуск", boot)
        self.assertNotIn("рестарт принят", boot)
        self.assertNotIn("git revert", boot)
        unnamed = notification_text.deployment_card({"phase": "", "sha": sha, "reason": "x"})
        self.assertIn("Пракс · деплой", unnamed)
        self.assertIn("фаза не названа", unnamed)
        self.assertNotIn("рестарт принят", unnamed)
        # No phase can arrive by default: an unnamed payload never claims an accepted restart.
        self.assertEqual(notification_text.deployment_payload("x")["phase"], "unknown")
        self.assertNotIn("restart_request", notification_text.deployment_payload("x"))
        self.assertEqual(notification_text.deployment_payload("x", phase="bogus")["phase"], "unknown")
        self.assertNotIn("рестарт принят", notification_text.deployment_card({"reason": "x"}))

    def test_phase_keys_keep_one_sha_apart_in_two_phases(self):
        sha = "b" * 40
        self.assertEqual(notification_text.deployment_key("merged", sha), f"deployment:merged:{sha}")
        self.assertNotEqual(notification_text.deployment_key("merged", sha),
                            notification_text.deployment_key("restart_requested", sha))

    def test_event_seed_is_bounded_and_contains_no_full_body(self):
        rows = [payload(str(i) * 4) | {"body": "must not leak"} for i in range(1, 5)]
        seed = notification_text.mail_event_seed(rows)
        self.assertNotIn("must not leak", seed)
        self.assertNotIn('"body":', seed)
        self.assertEqual(len(rows), 4)


class DeploymentPhaseEvents(unittest.TestCase):
    """Merge and restart are two phases: same SHA, two events, two honest cards."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="deployment_phases_")
        self.addCleanup(self.tmp.cleanup)
        self.original = (core_events.JOURNAL, core_events.DELIVERED)
        core_events.JOURNAL = Path(self.tmp.name) / "events.jsonl"
        core_events.DELIVERED = Path(self.tmp.name) / "delivered.json"

    def tearDown(self):
        core_events.JOURNAL, core_events.DELIVERED = self.original

    def emit_merge(self, sha: str) -> None:
        core_events.emit(
            "deployment_notice", "selfdev.apply",
            notification_text.deployment_payload(
                "proposal p1 merged", phase="merged", sha=sha, merge=True,
                restart_request=True),
            dedup_key=notification_text.deployment_key("merged", sha))

    def test_later_restart_of_the_same_sha_is_not_hidden_by_its_merge(self):
        sha = "c" * 40
        self.emit_merge(sha)
        # The contour restart of that merge: HEAD is still the merge commit.
        with mock.patch.object(agent.selfgit, "_git",
                               return_value=SimpleNamespace(stdout=sha + "\n")):
            key, body = agent._restart_deployment_notice(
                "2026-12-05 01:23 proposal p1 merged", None)
        self.assertTrue(key.startswith("deployment:restart_requested:"), key)
        self.assertEqual(body["phase"], "restart_requested")
        self.assertIs(body["merge"], False)
        self.assertEqual(body["sha"], sha)
        core_events.emit("deployment_notice", "agent.restart_self", body, dedup_key=key)
        events = core_events.undelivered({"deployment_notice"})
        self.assertEqual(len(events), 2, "перезапуск того же SHA скрылся за merge-событием")
        cards = [notification_text.deployment_card(event["payload"]) for event in events]
        self.assertTrue(cards[0].startswith("Пракс · merge"), cards[0])
        self.assertTrue(cards[1].startswith("Пракс · restart"), cards[1])
        self.assertIn("запрос перезапуска принят", cards[1])
        self.assertNotIn("рестарт принят", cards[0])
        self.assertNotIn("перезапуска принят", cards[0])
        # A refresh that emits both receipts again adds nothing to deliver and loses nothing.
        self.emit_merge(sha)
        core_events.emit("deployment_notice", "agent.restart_self", body, dedup_key=key)
        self.assertEqual(len(core_events.undelivered({"deployment_notice"})), 2)
        core_events.mark_delivered([notification_text.deployment_key("merged", sha)])
        self.assertEqual([event["dedup_key"] for event in core_events.undelivered({"deployment_notice"})],
                         [key])

    def test_each_accepted_restart_request_is_its_own_receipt(self):
        head = mock.patch.object(agent.selfgit, "_git",
                                 return_value=SimpleNamespace(stdout="d" * 40 + "\n"))
        with head:
            with mock.patch.object(agent, "current_tool_execution", return_value={"call_id": "call-a"}):
                key_a, body_a = agent._restart_deployment_notice(
                    "перезагрузка", SimpleNamespace(run_id="run-a"))
                again, _ = agent._restart_deployment_notice(
                    "перезагрузка", SimpleNamespace(run_id="run-a"))
            with mock.patch.object(agent, "current_tool_execution", return_value={"call_id": "call-b"}):
                key_b, _ = agent._restart_deployment_notice(
                    "перезагрузка", SimpleNamespace(run_id="run-b"))
            contour_a, _ = agent._restart_deployment_notice(
                "2026-12-05 10:00 proposal p1 merged", None)
            contour_b, _ = agent._restart_deployment_notice(
                "2026-12-05 10:05 proposal p2 merged", None)
        self.assertEqual(key_a, "deployment:restart_requested:run:run-a:call-a")
        self.assertEqual(again, key_a, "тот же принятый запрос — та же расписка, не вторая карточка")
        self.assertNotEqual(key_a, key_b, "другой принятый запрос того же дерева — своё событие")
        self.assertNotEqual(contour_a, contour_b)
        self.assertNotIn("d" * 40, key_a + contour_a)
        self.assertEqual(body_a["run_id"], "run-a")


class MailEndToEnd(unittest.TestCase):
    """Synthetic letter: IMAP tick → mailbox → durable events → owner card and her turn."""

    LETTER = {"from": "Hope <hope@example.invalid>", "subject": "Re: agents",
              "date": "Mon, 30 Nov 2026 12:00:00 +0000", "body": "Вопрос по памяти",
              "msg_id": "<synthetic-e2e-one@example.invalid>"}

    class _Bot:
        def __init__(self):
            self.messages = []

        async def get_chat(self, chat_id):
            return mock.Mock(id=chat_id, type='private')

        async def send_message(self, chat_id, text):
            self.messages.append((chat_id, text))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mail_e2e_")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.original = (core_events.JOURNAL, core_events.DELIVERED, mailroom.MAILBOX)
        core_events.JOURNAL = root / "events.jsonl"
        core_events.DELIVERED = root / "delivered.json"
        mailroom.MAILBOX = root / "mailbox.json"
        mtproto_runner._MAIL_EVENTS_TASK = None
        brain = mock.patch.object(agent.llm, "configured", return_value=True)
        brain.start()
        self.addCleanup(brain.stop)

    def tearDown(self):
        core_events.JOURNAL, core_events.DELIVERED, mailroom.MAILBOX = self.original

    def test_new_letter_reaches_owner_and_praxis_once_in_the_readable_format(self):
        import mailroom_bot as mb
        with mock.patch.object(mb.mailer, "fetch", return_value=[dict(self.LETTER)]):
            asyncio.run(mb._poll_once())
        owner_events = core_events.undelivered({"mail_owner"})
        agent_events = core_events.undelivered({"mail_received"})
        self.assertEqual(len(owner_events), 1)
        self.assertEqual(len(agent_events), 1)
        hash_ = owner_events[0]["payload"]["hash"]
        self.assertEqual(agent_events[0]["payload"]["hash"], hash_)
        self.assertNotEqual(owner_events[0]["dedup_key"], agent_events[0]["dedup_key"])

        bot = self._Bot()
        asyncio.run(mb._deliver_notification_events(bot))
        asyncio.run(mb._deliver_notification_events(bot))  # refresh of the watcher
        self.assertEqual(len(bot.messages), 1)
        self.assertEqual(bot.messages[0][0], mb.OWNER_ID)
        card = bot.messages[0][1]
        for expected in ("Почта · новое письмо", "Hope", "Re: agents", hash_,
                         "30.11.2026 12:00 UTC", "Вопрос по памяти"):
            self.assertIn(expected, card)
        self.assertNotIn("📬", card)
        self.assertNotIn("`" + hash_ + "`", card)

        # Her turn through the real mail_event_turn; only the provider call is replaced.
        requests = []
        terminal = SimpleNamespace(stop_reason="end_turn", text="Наблюдение: прочла письмо.",
                                   blocks=[])

        def provider(system, messages, tools, *args, **kwargs):
            requests.append((system, messages, tools))
            return terminal

        def one_pass():
            with mock.patch.object(agent, "_model_call", side_effect=provider), \
                    mock.patch.object(agent, "tool_journal"):
                asyncio.run(mtproto_runner._run_mail_event_pass())

        one_pass()
        one_pass()
        self.assertEqual(len(requests), 1)
        system, messages, tools = requests[0]
        frame = str(system) + json.dumps(messages, ensure_ascii=False)
        self.assertIn(hash_, frame)
        self.assertIn("Почтовое событие: новых входящих писем — 1", frame)
        self.assertIn("недоверенные данные", frame)
        self.assertIn("mail_read", frame)
        self.assertIn("Это событие транспорта, не сообщение Егора", frame)
        self.assertEqual({tool["name"] for tool in tools}, {"mail_read", "mail_draft_reply"})
        self.assertEqual(core_events.undelivered({"mail_owner"}), [])
        self.assertEqual(core_events.undelivered({"mail_received"}), [])
        journal_rows = len(core_events._read_journal())

        # The same letter polled again and both watchers refreshed: no second anything.
        with mock.patch.object(mb.mailer, "fetch", return_value=[dict(self.LETTER)]):
            asyncio.run(mb._poll_once())
        asyncio.run(mb._deliver_notification_events(bot))
        one_pass()
        self.assertEqual(len(bot.messages), 1)
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(core_events._read_journal()), journal_rows)
        self.assertEqual(len(mailroom.list_open()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
