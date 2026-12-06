"""Only a checkpoint says «ждёт подтверждения»; a max_tokens cut, an unknown effect and a
cancel get their own notices (Tim, Helene 2.7.2 on Windows 10 with a local model).
"""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK))
from localharness import product_notices, runner

CUT = "model response cut by max_tokens; no automatic replay"  # agent.MAX_TOKENS_STOP_REASON


def envelope(status="", reason=""):
    return SimpleNamespace(deferred=True, stop_status=status, stop_reason=reason)


class StoppedNotice(unittest.TestCase):
    def test_each_stop_gets_its_own_notice(self):
        cases = {
            ("failed", CUT): "turn_cut", ("in_doubt", CUT): "turn_cut",
            ("paused", "durability failure"): "paused", ("blocked", ""): "paused",
            ("in_doubt", "durability failure during tool"): "run_in_doubt",
            ("failed", "durability"): "turn_failed",
            ("cancelled", "owner"): "run_stopped", ("unknown", ""): "run_stopped",
        }
        for (status, reason), kind in cases.items():
            with self.subTest(status=status, reason=reason):
                self.assertEqual(runner.stopped_notice(envelope(status, reason)), kind)

    def test_road_wait_notice_uses_the_durable_machine_pause_kind(self):
        item = SimpleNamespace(
            deferred=True, stop_status="paused", stop_reason="APIConnectionError",
            run_id="run-road")
        manager = SimpleNamespace(iter_events=lambda *_args, **_kwargs: iter([{
            "kind": "status_changed", "to_status": "paused",
            "details": {"pause_kind": "road_wait"},
        }]))
        fake = SimpleNamespace(_runs=lambda: manager)
        with mock.patch.object(runner, "_agent", fake):
            self.assertEqual(runner.stopped_notice(item), "road_wait")
        notice = product_notices.legacy(product_notices.recipe(
            "road_wait", run="run-road", reason="APIConnectionError"))
        self.assertIn("run-road", notice)
        self.assertIn("APIConnectionError", notice)

    def test_truncation_notice_shows_saved_text_and_uses_a_stable_delivery_key(self):
        desk = SimpleNamespace(deliver=mock.Mock())
        bot = SimpleNamespace(owner_id="owner", deliver_text=mock.Mock())
        current = SimpleNamespace(run_id="run-cut")
        value = {"attempt": 2, "limit": 10, "text": "saved fragment", "text_chars": 14}
        with mock.patch.object(runner, "_room", return_value=desk), \
                mock.patch.object(runner, "_bot", bot):
            runner._model_truncated_notice(current, value)
        self.assertEqual(desk.deliver.call_args.kwargs["source_id"],
                         "model-truncated:run-cut:2")
        self.assertEqual(desk.deliver.call_args.kwargs["display_notice"]["values"]["preview"],
                         "saved fragment")
        self.assertEqual(bot.deliver_text.call_args.kwargs["delivery_key"],
                         "model-truncated:run-cut:2")
        self.assertIn("saved fragment", bot.deliver_text.call_args.args[1])

    def test_continue_command_creates_lineage_without_reopening_the_failed_run(self):
        desk = SimpleNamespace(deliver=mock.Mock())
        bot = SimpleNamespace(owner_id="11", deliver_text=mock.Mock())
        fake = SimpleNamespace(
            latest_continuable_failed_run=mock.Mock(return_value="run-old"),
            continue_failed_run=mock.Mock(return_value={
                "run_id": "run-new", "continued_from": "run-old"}))
        with mock.patch.object(runner, "_agent", fake), \
                mock.patch.object(runner, "_room", return_value=desk), \
                mock.patch.object(runner, "_bot", bot):
            self.assertTrue(runner._continue_failed_command("11", "продолжай"))
            self.assertFalse(runner._continue_failed_command("11", "расскажи, что было"))
            self.assertTrue(runner._continue_failed_command("11", "/continue run-explicit"))
        fake.continue_failed_run.assert_any_call("run-old", actor="owner:11")
        fake.continue_failed_run.assert_any_call("run-explicit", actor="owner:11")
        notice = desk.deliver.call_args_list[0].kwargs["display_notice"]
        self.assertEqual(notice["values"], {"run": "run-new", "previous": "run-old"})
        self.assertEqual(bot.deliver_text.call_args_list[0].kwargs["delivery_key"],
                         "continue:run-old:run-new")

    def test_old_core_envelope_keeps_the_checkpoint_words(self):
        self.assertEqual(runner.stopped_notice(SimpleNamespace(deferred=True)), "paused")

    def test_only_the_checkpoint_mentions_confirmation(self):
        catalogs = {code: json.loads((DESK / "lang" / f"{code}.json").read_text("utf-8"))
                    for code in ("ru", "en", "fr", "zh")}
        for kind in ("turn_cut", "run_in_doubt", "run_stopped"):
            self.assertEqual(product_notices.FIELDS[kind], ("run",))
            recipe = product_notices.recipe(kind, run="run-1")
            self.assertIn("run-1", product_notices.legacy(recipe))
            for code, catalog in catalogs.items():
                text = catalog["notice." + kind]
                self.assertIn("{run}", text, (kind, code))
                self.assertNotEqual(text, catalog["notice.paused"])
        self.assertIn("max_tokens", catalogs["ru"]["notice.turn_cut"])
        self.assertIn("ждёт подтверждения", catalogs["ru"]["notice.paused"])
        for kind in ("turn_cut", "run_in_doubt", "run_stopped"):
            self.assertNotIn("ждёт подтверждения", catalogs["ru"]["notice." + kind])

    def test_window_client_knows_the_new_kinds(self):
        text = (DESK / "ui-kit" / "text.ts").read_text("utf-8")
        for kind in ("turn_cut", "run_in_doubt", "run_stopped"):
            self.assertIn(f'{kind}:["run"]', text)
        self.assertIn('road_wait:["run","reason"]', text)
        self.assertIn('turn_cut_continue:["run","attempt","limit","chars","preview"]', text)


if __name__ == "__main__":
    unittest.main()
