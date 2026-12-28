"""Mailroom-бот: headless runtime, restart signal and retired HTTP compatibility helpers."""
import asyncio
import hashlib
import hmac
import os
import sys
import tempfile
import json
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
    def test_non_owner_cannot_approve_and_unstructured_status_is_not_a_receipt(self):
        # The retired HTTP handler takes a mailbox hash, not the server's
        # expected_draft request. Real SMTP cases: test_mail_results_language_1511.
        request = mock.Mock(match_info={"hash": "abcd"})
        with mock.patch.object(mb.mailroom, "send_approved", return_value="Отправлено") as send:
            with mock.patch.object(mb, "_owner", return_value=False):
                self.assertIn(asyncio.run(mb.api_approve(request)).status, (401, 403))
                send.assert_not_called()
            with mock.patch.object(mb, "_owner", return_value=True):
                response = asyncio.run(mb.api_approve(request))
                send.assert_called_once_with("abcd")
                self.assertEqual(response.status, 502)
                self.assertEqual(json.loads(response.body)['outcome'], 'unknown')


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

    def setUp(self):
        self.flag = Path(self.enterContext(tempfile.TemporaryDirectory())) / '.restart_mailbot'
        self.enterContext(mock.patch.object(mb.agent, 'RESTART_MAILBOT_FLAG', self.flag))
        self.exit = self.enterContext(mock.patch.object(mb, '_exit_process'))
        self.bot = mock.Mock(send_message=mock.AsyncMock())

    def test_flag_consumed_bot_notified_and_exits(self):
        self.flag.write_text('fixture restart', encoding='utf8')
        order = []
        async def send(chat, text):
            self.assertFalse(self.flag.exists())
            self.assertEqual(chat, mb.OWNER_ID)
            self.assertIn('fixture restart', text)
            order.append('notice')
        self.bot.send_message.side_effect = send
        self.exit.side_effect = lambda: order.append('exit')
        self.assertTrue(asyncio.run(mb._check_restart_signal(self.bot)))
        self.assertEqual(order, ['notice', 'exit'])
        self.assertFalse(asyncio.run(mb._check_restart_signal(self.bot)))
        self.bot.send_message.assert_awaited_once()
        self.exit.assert_called_once_with()

    def test_restart_still_exits_when_direct_notification_fails(self):
        self.flag.write_text('fixture restart', encoding='utf8')
        self.bot.send_message.side_effect = OSError('synthetic notification failure')
        self.assertTrue(asyncio.run(mb._check_restart_signal(self.bot)))
        self.assertFalse(self.flag.exists())
        self.bot.send_message.assert_awaited_once()
        self.exit.assert_called_once_with()

    def test_no_flag_no_exit(self):
        self.assertFalse(asyncio.run(mb._check_restart_signal(self.bot)))
        self.exit.assert_not_called()
        self.bot.send_message.assert_not_awaited()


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
        bot = mock.Mock(send_message=mock.AsyncMock())
        with (mock.patch.object(mb.mailer, 'fetch', return_value=[]),
              mock.patch.object(mb.mailroom, 'ingest', return_value=[{'hash': 'fixture'}]),
              mock.patch.object(mb, '_mail_notice', return_value='preview'),
              mock.patch.object(mb.asyncio, 'sleep', side_effect=asyncio.CancelledError),
              self.assertRaises(asyncio.CancelledError)):
            asyncio.run(mb._poll(bot))
        bot.send_message.assert_awaited_once()
        args, kwargs = bot.send_message.await_args
        self.assertEqual(args, (mb.OWNER_ID, 'preview'))
        self.assertNotIn('reply_markup', kwargs)
        self.assertTrue(kwargs['link_preview_options'].is_disabled)


class TestNotificationDelivery(unittest.TestCase):
    """Shared journal only: the edition has no _deliver_notification_events,
    _owner_send or legacy merge watcher. Its independent clocks are exercised
    by desk/tests/t_mail_pilot_2612.py, not a server Bot API stub.
    """
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(core_events, 'JOURNAL', root / 'events.jsonl'))
        self.enterContext(mock.patch.object(core_events, 'DELIVERED', root / 'delivered.json'))

    def emit(self, kind="mail_owner", key="mail:owner:one"):
        body = {"schema": "praxis.mail.v1", "hash": "ab2c", "from": "Hope <h@x>",
                "subject": "Привет", "date": "30.11.2026 12:00 UTC", "preview": "Текст",
                "attachments": []}
        if kind == "deployment_notice":
            body = {"schema": "praxis.deployment_notice.v1", "phase": "merged",
                    "merge": True, "sha": "a" * 40, "reason": "proposal p1 merged",
                    "restart_request": True}
        return core_events.emit(kind, "test", body, dedup_key=key)

    def test_owner_reservation_visible_after_failed_sync_is_rolled_back(self):
        key = 'mail:owner:failed-sync'
        self.emit(key=key)
        save = core_events._save_state
        writes = []

        def fail_first_write(state):
            save(state)
            writes.append(state)
            if len(writes) == 1:
                raise OSError('synthetic failure after replacement')

        with mock.patch.object(core_events, '_save_state', side_effect=fail_first_write):
            with self.assertRaisesRegex(OSError, 'synthetic failure'):
                core_events.reserve_owner_transport(key, lambda: True)
        self.assertNotIn(key, core_events.unavailable_owner_transport())
        self.assertEqual(core_events.reserve_owner_transport(key, lambda: True), 1)

    def test_rate_limit_persists_retry_without_consuming_the_attempt_budget(self):
        key = 'mail:owner:throttled'
        self.emit(key=key)
        with mock.patch.object(core_events.time, 'time', return_value=100):
            self.assertEqual(core_events.reserve_owner_transport(key, lambda: True), 1)
            core_events.release_owner_transport(key, return_attempt=True, retry_after=10)
            self.assertIsNone(core_events.reserve_owner_transport(key, lambda: True))
            self.assertIn(key, core_events.unavailable_owner_transport())
        with mock.patch.object(core_events.time, 'time', return_value=110):
            self.assertNotIn(key, core_events.unavailable_owner_transport())
            self.assertEqual(core_events.reserve_owner_transport(key, lambda: True), 1)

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
        self.assertIn(key, core_events.known_keys(include_delivered=True))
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

    def test_agent_delivery_does_not_consume_owner_receipt(self):
        self.emit()
        core_events.emit("mail_received", "test", {"hash": "ab2c"},
                         dedup_key="mail:agent:one")
        core_events.mark_delivered(["mail:agent:one"])
        self.assertEqual([e["kind"] for e in core_events.undelivered()], ["mail_owner"])

    def test_proposal_text_and_buttons_bind_the_same_id(self):
        item = {"id": "p1", "title": "Test", "why": "Reason", "files": ["agent.py"],
                "diffstat": "1 file", "zone": "review", "tests": {"ok": True, "summary": "1 OK"}}
        card = mb._proposal_card(item)
        for field in ('#p1', 'Test', 'Reason', 'agent.py', '1 OK'):
            self.assertIn(field, card)
        buttons = [button.callback_data for row in mb._proposal_kb('p1').inline_keyboard for button in row]
        self.assertEqual(buttons, ['prop:ok:p1', 'prop:no:p1'])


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
