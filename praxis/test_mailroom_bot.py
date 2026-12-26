"""Mailroom-бот: headless runtime, restart signal and retired HTTP compatibility helpers."""
import asyncio
import hashlib
import hmac
import os
import sys
import tempfile
import inspect
import time
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

# Заглушки до импорта mailroom_bot (он импортирует agent → load_dotenv не должен тащить .env). §4
_fa = types.ModuleType("anthropic")
_fa.Anthropic = lambda **kw: None
sys.modules.setdefault("anthropic", _fa)
_fd = types.ModuleType("dotenv")
_fd.load_dotenv = lambda *a, **k: None
sys.modules.setdefault("dotenv", _fd)

import mailroom_bot as mb  # noqa: E402
from core import events as core_events  # noqa: E402

TOKEN = "123456:TEST-BOT-TOKEN"
OWNER = 123456789


def make_init(token=TOKEN, user_id=OWNER, auth_date=None, tamper=False) -> str:
    user = f'{{"id":{user_id},"first_name":"Yegor"}}'
    params = {"auth_date": str(auth_date if auth_date is not None else int(time.time())),
              "query_id": "AAExample", "user": user}
    dcs = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if tamper:
        h = ("0" if h[0] != "0" else "1") + h[1:]
    return urlencode({**params, "hash": h})


class TestApprovalBoundary(unittest.TestCase):
    def test_owner_must_supply_exact_draft_and_non_owner_cannot_approve(self):
        request = mock.Mock(match_info={"hash": "abcd"})
        with mock.patch.object(mb.mailroom, "send_approved", return_value="Отправлено") as send:
            with mock.patch.object(mb, "_owner", return_value=False):
                self.assertIn(asyncio.run(mb.api_approve(request)).status, (401, 403))
            with mock.patch.object(mb, "_owner", return_value=True):
                request.json = mock.AsyncMock(return_value={})
                self.assertEqual(asyncio.run(mb.api_approve(request)).status, 400)
                send.assert_not_called()
                request.json.return_value = {"draft": "reviewed synthetic reply"}
                self.assertEqual(asyncio.run(mb.api_approve(request)).status, 200)
                send.assert_called_once_with("abcd", expected_draft="reviewed synthetic reply")


class TestInitData(unittest.TestCase):
    def test_valid_returns_user(self):
        user = mb.check_init_data(make_init(), TOKEN)
        self.assertIsNotNone(user)
        self.assertEqual(user["id"], OWNER)

    def test_tampered_hash_rejected(self):
        self.assertIsNone(mb.check_init_data(make_init(tamper=True), TOKEN))

    def test_wrong_token_rejected(self):
        # подпись сделана правильным токеном, проверяем чужим → не сходится
        self.assertIsNone(mb.check_init_data(make_init(), "999:OTHER-TOKEN"))

    def test_missing_hash_rejected(self):
        self.assertIsNone(mb.check_init_data("auth_date=1&user=%7B%7D", TOKEN))

    def test_empty_rejected(self):
        self.assertIsNone(mb.check_init_data("", TOKEN))
        self.assertIsNone(mb.check_init_data(make_init(), ""))

    def test_stale_rejected_with_max_age(self):
        old = int(time.time()) - 10000
        self.assertIsNone(mb.check_init_data(make_init(auth_date=old), TOKEN, max_age=3600))
        # без max_age то же самое принимается (подпись-то верна)
        self.assertIsNotNone(mb.check_init_data(make_init(auth_date=old), TOKEN, max_age=0))

    def test_fresh_passes_max_age(self):
        self.assertIsNotNone(mb.check_init_data(make_init(), TOKEN, max_age=3600))


class TestRestartSignal(unittest.TestCase):
    """PASS 12.x: mailbot слушает файл-флаг от praxis (сопряжённый рестарт, не Docker-сокет)."""

    def test_flag_consumed_bot_notified_and_exits(self):
        tmp = Path(tempfile.mkdtemp()) / ".restart_mailbot"
        tmp.write_text("2026-07-06 03:40 -- тест (restart_mailbot)", encoding="utf-8")
        orig_flag, orig_exit = mb.agent.RESTART_MAILBOT_FLAG, mb._exit_process
        mb.agent.RESTART_MAILBOT_FLAG = tmp
        exited = {}
        mb._exit_process = lambda: exited.setdefault("hit", True)
        sent = {}

        class FakeBot:
            async def get_chat(self, chat_id):
                return mock.Mock(id=chat_id, type='private')

            async def send_message(self, chat_id, text):
                sent["chat_id"], sent["text"] = chat_id, text

        try:
            with (mock.patch.object(core_events, "JOURNAL", tmp.parent / "events.jsonl"),
                  mock.patch.object(core_events, "DELIVERED", tmp.parent / "delivered.json")):
                bot = FakeBot()
                did = asyncio.run(mb._check_restart_signal(bot))
                self.assertEqual(sent, {})
                self.assertEqual(len(core_events.undelivered({"deployment_notice"})), 1)
                asyncio.run(mb._deliver_notification_events(bot))
        finally:
            mb.agent.RESTART_MAILBOT_FLAG, mb._exit_process = orig_flag, orig_exit

        self.assertTrue(did)
        self.assertTrue(exited.get("hit"), "должна была выйти")
        self.assertFalse(tmp.exists(), "флаг должен быть снесён")
        self.assertEqual(sent.get("chat_id"), mb.OWNER_ID)
        self.assertIn("тест", sent.get("text", ""))
        self.assertTrue(sent.get("text", "").startswith("Пракс · mailbot"))
        self.assertNotIn("🔁", sent.get("text", ""))

    def test_restart_retries_the_claim_if_the_notification_write_fails(self):
        tmp = Path(tempfile.mkdtemp()) / ".restart_mailbot"
        tmp.write_text("fixture restart", encoding="utf-8")
        bot = mock.Mock()
        with (mock.patch.object(mb.agent, "RESTART_MAILBOT_FLAG", tmp),
              mock.patch.object(mb, "_exit_process") as exit_process,
              mock.patch.object(core_events, "emit", side_effect=[None, {"id": "confirmed"}]) as emit):
            self.assertFalse(asyncio.run(mb._check_restart_signal(bot)))
            exit_process.assert_not_called()
            self.assertTrue(tmp.with_name(tmp.name + ".processing").is_file())
            self.assertTrue(asyncio.run(mb._check_restart_signal(bot)))
        self.assertEqual(emit.call_args_list[0].kwargs["dedup_key"], emit.call_args_list[1].kwargs["dedup_key"])
        exit_process.assert_called_once()

    def test_restart_is_journaled_while_delivery_is_paused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flag = root / ".restart_mailbot"
            flag.write_text("fixture restart", encoding="utf-8")
            bot = mock.Mock()
            with (mock.patch.object(mb.agent, "RESTART_MAILBOT_FLAG", flag),
                  mock.patch.object(mb, "_exit_process"),
                  mock.patch.object(core_events, "JOURNAL", root / "events.jsonl"),
                  mock.patch.object(core_events, "DELIVERED", root / "delivered.json"),
                  mock.patch.object(core_events, "enabled", return_value=False)):
                self.assertTrue(asyncio.run(mb._check_restart_signal(bot)))
                self.assertIsNone(asyncio.run(mb._deliver_notification_events(bot)))
                event, = core_events.undelivered({"deployment_notice"})
            self.assertEqual(event["payload"]["phase"], "mailbot_restart")

    def test_restart_still_exits_when_sync_of_unlinked_claim_fails(self):
        from core import file_state

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flag = root / ".restart_mailbot"
            flag.write_text("fixture restart", encoding="utf-8")
            with (mock.patch.object(mb.agent, "RESTART_MAILBOT_FLAG", flag),
                  mock.patch.object(mb, "_exit_process") as exit_process,
                  mock.patch.object(core_events, "emit", return_value={"id": "queued"}),
                  mock.patch.object(file_state, "sync_directory",
                                    side_effect=[None, OSError("unlink sync failed")])):
                self.assertTrue(asyncio.run(mb._check_restart_signal(object())))
            exit_process.assert_called_once()

    def test_no_flag_no_exit(self):
        tmp = Path(tempfile.mkdtemp()) / ".restart_mailbot"  # намеренно не создаём
        orig_flag, orig_exit = mb.agent.RESTART_MAILBOT_FLAG, mb._exit_process
        mb.agent.RESTART_MAILBOT_FLAG = tmp
        mb._exit_process = lambda: self.fail("не должна выходить без флага")
        try:
            did = asyncio.run(mb._check_restart_signal(object()))
        finally:
            mb.agent.RESTART_MAILBOT_FLAG, mb._exit_process = orig_flag, orig_exit
        self.assertFalse(did)


class TestHeadlessRuntime(unittest.TestCase):
    """Production entrypoint must not resurrect the retired Mini App/PWA surface."""

    def test_main_has_no_http_listener_and_clears_menu(self):
        source = inspect.getsource(mb.main)
        self.assertNotIn("AppRunner", source)
        self.assertNotIn("TCPSite", source)
        self.assertIn("MenuButtonDefault", source)

    def test_reply_keyboard_has_no_webapp_button(self):
        keyboard = mb._reply_kb()
        buttons = [button for row in keyboard.keyboard for button in row]
        self.assertTrue(buttons)
        self.assertTrue(all(button.web_app is None for button in buttons))

    def test_mail_notification_has_no_webapp_keyboard(self):
        source = inspect.getsource(mb._poll)
        self.assertNotIn("_open_kb", source)
        self.assertNotIn("web_app", source)
        self.assertNotIn("send_message", source,
                         "poll только ingest/emit; отправка живёт в durable consumer")


class TestNotificationDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mailbot_events_"))
        self.original = (core_events.JOURNAL, core_events.DELIVERED)
        core_events.JOURNAL = self.tmp / "events.jsonl"
        core_events.DELIVERED = self.tmp / "delivered.json"
        self.confirm = mb._confirm_owner_user
        validation = mock.patch.object(mb, '_confirm_owner_user', new_callable=mock.AsyncMock, return_value=True)
        validation.start()
        self.addCleanup(validation.stop)

    def tearDown(self):
        core_events.JOURNAL, core_events.DELIVERED = self.original

    def test_owner_proof_requires_an_exact_private_chat_from_bot_api(self):
        bot = mock.Mock(get_chat=mock.AsyncMock())
        for chat_id, kind, expected in ((424242, 'private', True), (434343, 'private', False),
                                        (424242, 'group', False)):
            bot.get_chat.return_value = mock.Mock(id=chat_id, type=kind)
            self.assertIs(asyncio.run(self.confirm(bot, 424242)), expected)

    def emit(self, kind="mail_owner", key="mail:owner:one"):
        body = {"schema": "praxis.mail.v1", "hash": "ab2c", "from": "Hope <h@x>",
                "subject": "Привет", "date": "30.11.2026 12:00 UTC", "preview": "Текст",
                "attachments": []}
        if kind == "deployment_notice":
            body = {"schema": "praxis.deployment_notice.v1", "phase": "merged",
                    "merge": True, "sha": "a" * 40, "reason": "proposal p1 merged",
                    "restart_request": True}
        return core_events.emit(kind, "test", body, dedup_key=key)

    def test_owner_mail_and_deployment_are_delivered_once_with_clean_text(self):
        self.emit()
        self.emit("deployment_notice", "deployment:merged:" + "a" * 40)
        class Bot:
            def __init__(self): self.messages = []
            async def send_message(self, chat_id, text): self.messages.append((chat_id, text))
        bot = Bot()
        asyncio.run(mb._deliver_notification_events(bot))
        asyncio.run(mb._deliver_notification_events(bot))
        self.assertEqual(len(bot.messages), 2)
        texts = [text for _, text in bot.messages]
        self.assertTrue(any(text.startswith("Почта · новое письмо") for text in texts))
        self.assertTrue(any(text.startswith("Пракс · merge") for text in texts))
        self.assertNotIn("📬", "\n".join(texts))
        self.assertNotIn("🔧", "\n".join(texts))

    def test_explicit_telegram_rejection_is_not_marked_and_retry_delivers(self):
        self.emit()
        class Bot:
            def __init__(self): self.calls = 0
            async def send_message(self, chat_id, text):
                self.calls += 1
                if self.calls == 1:
                    raise mb.TelegramBadRequest(method=None, message='explicit rejection')
        bot = Bot()
        asyncio.run(mb._deliver_notification_events(bot))
        self.assertEqual(len(core_events.undelivered({"mail_owner"})), 1)
        asyncio.run(mb._deliver_notification_events(bot))
        self.assertEqual(bot.calls, 2)
        self.assertEqual(core_events.undelivered({"mail_owner"}), [])

    def test_persistent_failure_is_capped_without_blocking_other_events(self):
        self.emit(key="mail:owner:bad")
        self.emit(key="mail:owner:good")
        class Bot:
            def __init__(self): self.calls = []
            async def send_message(self, chat_id, text):
                self.calls.append(text)
                if len(self.calls) == 1:
                    raise mb.TelegramBadRequest(method=None, message='explicit rejection')
        bot = Bot()
        asyncio.run(mb._deliver_notification_events(bot))
        self.assertEqual(len(bot.calls), 2, "второе письмо не стоит за первым сбоем")
        self.assertEqual(len(core_events.undelivered({"mail_owner"})), 1)
        class AlwaysDown:
            def __init__(self): self.calls = 0
            async def send_message(self, chat_id, text):
                self.calls += 1
                raise mb.TelegramBadRequest(method=None, message='explicit rejection')
        down = AlwaysDown()
        asyncio.run(mb._deliver_notification_events(down))
        asyncio.run(mb._deliver_notification_events(down))
        self.assertEqual(down.calls, 1, "после второй неудачи третьей отправки нет")
        self.assertEqual(core_events.undelivered({"mail_owner"}), [])

    def test_ambiguous_send_is_held_without_blocking_a_later_event(self):
        key = 'mail:owner:uncertain'
        self.emit(key=key)
        self.emit(key='mail:owner:next')
        bot = mock.Mock(send_message=mock.AsyncMock(side_effect=[TimeoutError(), object()]))
        asyncio.run(mb._deliver_notification_events(bot))
        asyncio.run(mb._deliver_notification_events(bot))
        self.assertEqual(bot.send_message.await_count, 2)
        self.assertEqual(core_events.unavailable_owner_transport(), {key})
        self.assertEqual([event['dedup_key'] for event in core_events.undelivered({'mail_owner'})], [key])

    def test_owner_lookup_interruption_records_no_send_custody(self):
        key = 'mail:owner:lookup'
        self.emit(key=key)
        bot = mock.Mock(send_message=mock.AsyncMock())
        with mock.patch.object(mb, '_confirm_owner_user', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(mb._deliver_notification_events(bot))
        self.assertFalse(core_events.unavailable_owner_transport())
        bot.send_message.assert_not_awaited()
        asyncio.run(mb._deliver_notification_events(bot))
        bot.send_message.assert_awaited_once()

    def test_owner_reservation_visible_after_failed_sync_is_rolled_back(self):
        key = 'mail:owner:failed-sync'
        self.emit(key=key)
        bot = mock.Mock(send_message=mock.AsyncMock())
        save = core_events._save_state
        writes = []

        def fail_first_write(state):
            save(state)
            writes.append(state)
            if len(writes) == 1:
                raise OSError('synthetic failure after replacement')

        with mock.patch.object(core_events, '_save_state', side_effect=fail_first_write):
            asyncio.run(mb._deliver_notification_events(bot))
        bot.send_message.assert_not_awaited()
        self.assertNotIn(key, core_events.unavailable_owner_transport())
        asyncio.run(mb._deliver_notification_events(bot))
        bot.send_message.assert_awaited_once()

    def test_rate_limit_persists_retry_without_consuming_the_attempt_budget(self):
        key = 'mail:owner:throttled'
        self.emit(key=key)
        reject = mb.TelegramRetryAfter(method=None, message='fixture rate limit', retry_after=10)
        bot = mock.Mock(send_message=mock.AsyncMock(side_effect=[reject, reject, reject, None]))
        for attempt in range(3):
            now = 100 + 10 * attempt
            with mock.patch.object(core_events.time, 'time', return_value=now):
                asyncio.run(mb._deliver_notification_events(bot))
                asyncio.run(mb._deliver_notification_events(bot))
                self.assertEqual(bot.send_message.await_count, attempt + 1)
                self.assertNotIn(key, core_events._load_state()['attempts'])
                self.assertEqual(core_events._load_state()['owner_transport_retry_at'][key], now + 10)
        with mock.patch.object(core_events.time, 'time', return_value=130):
            asyncio.run(mb._deliver_notification_events(bot))
        self.assertFalse(core_events.undelivered({'mail_owner'}))

    def test_pending_merge_event_disables_the_legacy_card(self):
        for restart in (True, False, None):
            self.assertFalse(mb._legacy_self_merged_needed({'merge_notice_restart': restart}, set()))

    def test_legacy_merge_uses_the_durable_bot_transport(self):
        item = {'id': 'legacy-fixture', 'title': 'legacy merge', 'merge_commit': 'b' * 40}
        key = 'deployment:merged:' + 'b' * 40
        self.assertTrue(mb._queue_legacy_merge(item))
        bot = mock.Mock(send_message=mock.AsyncMock(side_effect=TimeoutError()))
        asyncio.run(mb._deliver_notification_events(bot))
        asyncio.run(mb._deliver_notification_events(bot))
        self.assertIn(key, core_events.unavailable_owner_transport())
        bot.send_message.assert_awaited_once()

    def test_owner_card_retries_the_producer_mark_without_repeating_bot_api(self):
        key = 'owner-card:proposal:fixture'
        bot = mock.Mock(send_message=mock.AsyncMock())
        self.assertTrue(asyncio.run(mb._owner_send(bot, 'fixture card', custody_key=key)))
        self.assertTrue(asyncio.run(mb._owner_send(bot, 'fixture card', custody_key=key)))
        bot.send_message.assert_awaited_once()

    def test_owner_card_keeps_an_unknown_outcome_after_compaction(self):
        key = 'owner-card:room:fixture'
        bot = mock.Mock(send_message=mock.AsyncMock(side_effect=TimeoutError()))
        with self.assertRaises(TimeoutError):
            asyncio.run(mb._owner_send(bot, 'fixture card', custody_key=key))
        for index in range(5):
            marker = f'mail:owner:newer:{index}'
            self.emit(key=marker)
            core_events.mark_delivered([marker])
        with mock.patch.object(core_events, 'KEEP', 1):
            core_events.compact()
        self.assertFalse(asyncio.run(mb._owner_send(bot, 'fixture card', custody_key=key)))
        bot.send_message.assert_awaited_once()


    def test_owner_binding_is_rechecked_after_attempt_reservation(self):
        self.emit()

        class Bot:
            def __init__(self): self.messages = []
            async def send_message(self, chat_id, text): self.messages.append((chat_id, text))

        bot = Bot()
        with mock.patch.object(mb, "_owner_dm", side_effect=[(424242, ""), (434343, "")]):
            asyncio.run(mb._deliver_notification_events(bot))
        self.assertEqual(bot.messages, [], "карточка ушла по адресу, снятому после await")
        self.assertEqual(len(core_events.undelivered({"mail_owner"})), 1)


    def test_owner_change_at_attempt_limit_holds_until_binding_returns(self):
        key = "mail:owner:limit-hold"
        self.emit(key=key)
        for _ in range(core_events.MAX_DELIVERY_ATTEMPTS):
            core_events.bump_attempts_if([key], lambda: True)
        bot = mock.Mock(send_message=mock.AsyncMock())
        with mock.patch.object(mb, "_owner_dm", side_effect=[(424242, ""), (434343, "")]):
            asyncio.run(mb._deliver_notification_events(bot))
        bot.send_message.assert_not_awaited()
        self.assertEqual([row["dedup_key"] for row in core_events.undelivered({"mail_owner"})], [key])
        self.assertEqual(core_events._load_state()["attempts"][key], core_events.MAX_DELIVERY_ATTEMPTS)
        with mock.patch.object(mb, "_owner_dm", return_value=(424242, "")):
            asyncio.run(mb._deliver_notification_events(bot))
        bot.send_message.assert_not_awaited()
        self.assertFalse(core_events.undelivered({"mail_owner"}))

    def _held_watcher(self, configured, bound, suffix=""):
        """Три тика вотчера над двумя свежими событиями. -> (бот, сколько ждут, счёт попыток).

        События — восстановленные: они лежат в журнале с прошлых «неудач». Бот отвечает
        как Bot API на адрес, который не бывает личным чатом.
        """
        class Bot:
            def __init__(self): self.messages = []
            async def send_message(self, chat_id, text):
                if not isinstance(chat_id, int) or chat_id <= 0:
                    raise RuntimeError("Bad Request: chat not found")
                self.messages.append((chat_id, text))
        bot = Bot()
        environment = dict(os.environ)
        if configured is None:
            environment.pop("PRAXIS_OWNER_ID", None)
        else:
            environment["PRAXIS_OWNER_ID"] = configured
        keys = {f"mail:owner:held:{suffix}", "deployment:merged:" + suffix}
        self.emit("mail_owner", f"mail:owner:held:{suffix}")
        self.emit("deployment_notice", "deployment:merged:" + suffix)
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(mb, "OWNER_ID", bound)):
            for _ in range(3):
                asyncio.run(mb._deliver_notification_events(bot))
            waiting = sum(1 for event in core_events.undelivered(
                {"mail_owner", "deployment_notice"}, 1000) if event.get("dedup_key") in keys)
            attempts = {key: count for key, count in core_events._load_state()["attempts"].items()
                        if key in keys}
        return bot, waiting, attempts

    def test_recovered_event_waits_until_the_owner_chat_is_proven(self):
        proven = mb.OWNER_ID or 424242
        other = 434343 if proven != 434343 else 424242
        for number, (configured, bound) in enumerate((
                (None, proven), ("", proven), ("0", 0), (str(proven), 0),
                ("-1001234567890", -1001234567890), (f"{proven} {other}", proven),
                (str(proven), other))):
            with self.subTest(configured=configured, bound=bound):
                bot, waiting, attempts = self._held_watcher(configured, bound, str(number))
                self.assertEqual(bot.messages, [], "событие ушло в недоказанный адрес")
                # Удержание — не неудачная доставка: попытки не расходуются, событие не гаснет.
                self.assertEqual(waiting, 2)
                self.assertEqual(attempts, {})
        # Адресат доказан — доходят и оба новых события, и все семь пар, что ждали
        # удержания: каждое по одному разу, все в доказанную личку. Удержание — не потеря.
        bot, waiting, attempts = self._held_watcher(str(proven), proven, "proven")
        self.assertEqual([chat for chat, _ in bot.messages], [proven] * 16)
        self.assertEqual((waiting, attempts), (0, {}))

    def test_owner_binding_change_after_the_async_wait_holds_without_an_attempt(self):
        self.emit(key="mail:owner:changed")
        proven = mb.OWNER_ID or 424242
        other = 434343 if proven != 434343 else 424242

        class Bot:
            def __init__(self): self.messages = []
            async def send_message(self, chat_id, text): self.messages.append((chat_id, text))

        bot = Bot()
        reserve = core_events.reserve_owner_transport

        def change_owner(key, predicate):
            count = reserve(key, predicate)
            mb.OWNER_ID = other
            return count

        with (mock.patch.object(mb, "OWNER_ID", proven),
              mock.patch.object(core_events, "reserve_owner_transport", side_effect=change_owner)):
            asyncio.run(mb._deliver_notification_events(bot))
            asyncio.run(mb._deliver_notification_events(bot))
        self.assertEqual(bot.messages, [])
        self.assertEqual(core_events._load_state()["attempts"].get("mail:owner:changed", 0), 0,
                         "два pre-send hold не должны исчерпать лимит доставки")
        self.assertEqual(len(core_events.undelivered({"mail_owner"})), 1)

    def test_merge_delivery_receipt_survives_compaction_and_reemission(self):
        key = 'deployment:merged:' + 'a' * 40
        self.emit('deployment_notice', key)
        core_events.mark_delivered([key])
        for index in range(6):
            entry = f'mail:owner:{index}'
            self.emit(key=entry)
            core_events.mark_delivered([entry])
        with mock.patch.object(core_events, 'KEEP', 1):
            core_events.compact()
        self.assertNotIn(key, core_events.known_keys())
        self.assertFalse(mb._legacy_self_merged_needed({'merge_commit': 'a' * 40},
                                                      core_events.known_keys(include_delivered=True)))
        self.emit('deployment_notice', key)
        self.assertFalse(core_events.undelivered({'deployment_notice'}))

    def test_mailbox_receipt_retry_does_not_repeat_a_compacted_delivery(self):
        key = 'mail:owner:stable'
        self.emit(key=key)
        core_events.mark_delivered([key])
        for index in range(5):
            newer = f'mail:owner:newer:{index}'
            self.emit(key=newer)
            core_events.mark_delivered([newer])
        with mock.patch.object(core_events, 'KEEP', 1):
            core_events.compact()
        self.assertNotIn(key, core_events.known_keys())
        self.emit(key=key)
        self.assertFalse(core_events.undelivered({'mail_owner'}))

    def test_owner_reservation_failure_is_atomic_and_spends_no_attempt(self):
        key = "mail:owner:atomic"
        self.emit(key=key)

        def unavailable():
            raise RuntimeError("owner proof unavailable")

        with self.assertRaisesRegex(RuntimeError, "owner proof unavailable"):
            core_events.bump_attempts_if([key], unavailable)
        self.assertEqual(core_events._load_state()["attempts"].get(key, 0), 0)
        self.assertEqual(len(core_events.undelivered({"mail_owner"})), 1)

    def test_owner_cards_wait_too_and_the_bot_is_not_called(self):
        class Bot:
            def __init__(self): self.messages = []
            async def send_message(self, chat_id, text, **kwargs):
                self.messages.append((chat_id, text))
        bot = Bot()
        proven = mb.OWNER_ID or 424242
        other = 434343 if proven != 434343 else 424242
        for configured, bound in (("-1001234567890", -1001234567890), (str(proven), other),
                                  (None, proven)):
            with self.subTest(configured=configured, bound=bound):
                environment = dict(os.environ)
                if configured is None:
                    environment.pop("PRAXIS_OWNER_ID", None)
                else:
                    environment["PRAXIS_OWNER_ID"] = configured
                with (mock.patch.dict(os.environ, environment, clear=True),
                      mock.patch.object(mb, "OWNER_ID", bound)):
                    self.assertFalse(asyncio.run(mb._owner_send(bot, "карточка")))
                self.assertEqual(bot.messages, [])
        with (mock.patch.dict(os.environ, {"PRAXIS_OWNER_ID": str(proven)}, clear=True),
              mock.patch.object(mb, "OWNER_ID", proven)):
            self.assertTrue(asyncio.run(mb._owner_send(bot, "карточка", reply_markup=None)))
        self.assertEqual(bot.messages, [(proven, "карточка")])
    def test_agent_delivery_does_not_consume_owner_receipt(self):
        self.emit()
        core_events.emit("mail_received", "test", {"hash": "ab2c"},
                         dedup_key="mail:agent:one")
        core_events.mark_delivered(["mail:agent:one"])
        self.assertEqual([e["kind"] for e in core_events.undelivered()], ["mail_owner"])

    def test_poll_once_only_ingests_and_repairs_events(self):
        with mock.patch.object(mb.mailer, "fetch", return_value=[]), \
                mock.patch.object(mb.mailroom, "ingest", return_value=[]), \
                mock.patch.object(mb.mailroom, "ensure_notifications") as repair:
            asyncio.run(mb._poll_once())
        repair.assert_called_once_with()

    def test_proposal_text_and_buttons_use_clean_format(self):
        item = {"id": "p1", "title": "Test", "why": "Reason", "files": ["agent.py"],
                "diffstat": "1 file", "zone": "review", "tests": {"ok": True, "summary": "1 OK"}}
        card = mb._proposal_card(item)
        self.assertTrue(card.startswith("Пракс · предложение"))
        self.assertNotIn("🛠", card)
        buttons = [button.text for row in mb._proposal_kb("p1").inline_keyboard for button in row]
        self.assertEqual(buttons, ["Смёржить", "Отклонить"])

    def test_self_merged_legacy_card_never_duplicates_deployment_event(self):
        sha = "b" * 40
        merge_key = "deployment:merged:" + sha
        self.assertFalse(mb._legacy_self_merged_needed({"merge_sha": sha}, {merge_key}))
        # Producer persists merge_commit, not the legacy synthetic merge_sha alias.
        self.assertFalse(mb._legacy_self_merged_needed({"merge_commit": sha}, {merge_key}))
        self.assertTrue(mb._legacy_self_merged_needed({"merge_sha": sha}, set()))
        self.assertTrue(mb._legacy_self_merged_needed({"id": "legacy"}, set()))
        # A restart receipt of the same SHA is another phase: it does not stand in for the merge.
        self.assertTrue(mb._legacy_self_merged_needed(
            {"merge_sha": sha}, {"deployment:restart_requested:request:abc"}))

    def test_merge_and_its_later_restart_are_two_cards_however_often_the_watcher_runs(self):
        sha = "c" * 40
        core_events.emit("deployment_notice", "test", {
            "schema": "praxis.deployment_notice.v1", "phase": "merged", "merge": True,
            "sha": sha, "reason": "proposal p1 merged", "restart_request": True,
        }, dedup_key="deployment:merged:" + sha)
        restart = {"schema": "praxis.deployment_notice.v1", "phase": "restart_requested",
                   "merge": False, "sha": sha, "reason": "2026-12-05 01:23 proposal p1 merged"}
        core_events.emit("deployment_notice", "test", restart,
                         dedup_key="deployment:restart_requested:request:one")
        core_events.emit("deployment_notice", "test", restart,
                         dedup_key="deployment:restart_requested:request:one")

        class Bot:
            def __init__(self): self.messages = []
            async def send_message(self, chat_id, text): self.messages.append(text)
        bot = Bot()
        for _ in range(3):
            asyncio.run(mb._deliver_notification_events(bot))
        self.assertEqual(len(bot.messages), 2)
        merge, restarted = bot.messages
        self.assertTrue(merge.startswith("Пракс · merge"), merge)
        self.assertTrue(restarted.startswith("Пракс · restart"), restarted)
        self.assertIn("запрос перезапуска принят", restarted)
        self.assertNotIn("перезапуска принят", merge)
        self.assertNotIn("рестарт принят", merge)
        self.assertIn("git revert -m 1 " + sha, merge)
        self.assertNotIn("git revert", restarted)

    def test_panel_toast_names_the_recorded_restart_request(self):
        html = (Path(mb.__file__).resolve().parent / "panelapp.html").read_text(encoding="utf-8")
        # The merge is proven; the restart is only what the recorded request says.
        self.assertNotIn('toast("смёржено — перезапустится")', html)
        self.assertIn("r.restart_requested === false", html)
        self.assertIn("смёржено — заявка на перезапуск записана", html)
        self.assertIn("перезапусти вручную", html)

    def test_button_verdict_names_the_restart_request_that_was_recorded(self):
        class Query:
            data = "prop:ok:p1"

            def __init__(self):
                self.from_user = types.SimpleNamespace(id=mb.OWNER_ID)
                self.message = types.SimpleNamespace(text="Пракс · предложение")
                self.answers = []

            async def answer(self, text=None, **kwargs):
                self.answers.append(text)

        for result, expected in (
                ({"ok": True, "restart_requested": True}, "заявка на перезапуск записана"),
                ({"ok": True, "restart_requested": False}, "перезапусти вручную"),
                ({"ok": False, "msg": "конфликт мержа"}, "Не смёржено")):
            with self.subTest(result=result):
                query = Query()

                async def edit_text(*args, **kwargs):
                    return None
                query.message.edit_text = edit_text
                with mock.patch.object(mb.panel, "proposal_apply", return_value=result):
                    asyncio.run(mb.on_proposal_button(query))
                self.assertEqual(len(query.answers), 1)
                self.assertIn(expected, query.answers[0])
                self.assertNotIn("перезапустится на новом коде", query.answers[0])

    def test_host_card_uses_the_same_clean_format(self):
        card = mb.hostops.card_text({"id": "h1", "path": "/etc/example", "reason": "test"})
        self.assertTrue(card.startswith("Пракс · хост"))
        self.assertNotIn("🖥", card)


HOME_TOKEN = "987654:HOME-BOT-TOKEN"


class TestMultiTokenAuth(unittest.TestCase):
    """A: initData, подписанная ЛЮБЫМ доверенным ботом, принимается; owner-гейт не ослаблен."""

    def test_multi_accepts_either_bot_signature(self):
        init_home = make_init(token=HOME_TOKEN)
        self.assertIsNone(mb.check_init_data(init_home, TOKEN))            # одиночная mail-проверка отвергает
        user = mb.check_init_data_multi(init_home, [TOKEN, HOME_TOKEN])    # мульти — принимает
        self.assertIsNotNone(user)
        self.assertEqual(user["id"], OWNER)
        self.assertIsNotNone(mb.check_init_data_multi(make_init(token=TOKEN), [TOKEN, HOME_TOKEN]))

    def test_multi_rejects_forged_across_all_tokens(self):
        self.assertIsNone(mb.check_init_data_multi(make_init(tamper=True), [TOKEN, HOME_TOKEN]))
        self.assertIsNone(mb.check_init_data_multi(make_init(token="000:UNKNOWN"), [TOKEN, HOME_TOKEN]))

    def test_multi_honours_max_age(self):
        old = int(time.time()) - 10000
        self.assertIsNone(mb.check_init_data_multi(
            make_init(token=HOME_TOKEN, auth_date=old), [TOKEN, HOME_TOKEN], max_age=3600))

    def test_app_bot_tokens_lists_mail_first_dedup(self):
        with mock.patch.object(mb, "TOKEN", TOKEN), \
             mock.patch.dict(os.environ, {"PRAXIS_APP_BOT_TOKENS": f" {HOME_TOKEN}, {TOKEN} "}):
            toks = mb._app_bot_tokens()
        self.assertEqual(toks[0], TOKEN)     # mail-бот всегда первый
        self.assertIn(HOME_TOKEN, toks)
        self.assertEqual(len(toks), 2)       # дубликат mail-токена схлопнут

    def test_non_owner_signature_valid_but_not_owner(self):
        # чужой пользователь второго бота: подпись верна, но owner-гейт (id==OWNER) отсечёт
        user = mb.check_init_data_multi(make_init(token=HOME_TOKEN, user_id=999), [TOKEN, HOME_TOKEN])
        self.assertEqual(user["id"], 999)
        self.assertNotEqual(user["id"], OWNER)


class TestPraxisAppShellLoadsSDK(unittest.TestCase):
    """B (корневая причина): мини-апп ОБЯЗАН грузить Telegram SDK — иначе initData есть только
    во фрагменте URL, который срезался на первом рендере → «нужна авторизация» на любом reload."""

    def test_praxisapp_html_loads_telegram_sdk(self):
        html = (Path(mb.__file__).resolve().parent / "praxisapp.html").read_text(encoding="utf-8")
        self.assertIn("telegram.org/js/telegram-web-app.js", html)

    def test_praxis_app_theme_is_dark_only(self):
        js = (Path(mb.__file__).resolve().parent / "praxis_static" / "app.js").read_text(
            encoding="utf-8",
        )
        apply_theme = js.split("function applyTheme()", 1)[1].split(
            "function attachSessionAuth", 1,
        )[0]
        self.assertIn('document.documentElement.dataset.theme = "dark";', apply_theme)
        self.assertIn('ambient.setState({ theme: "dark" });', apply_theme)
        self.assertNotIn("colorScheme", apply_theme)
        self.assertNotIn("prefers-color-scheme", apply_theme)


if __name__ == "__main__":
    unittest.main(verbosity=2)
