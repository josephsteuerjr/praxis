import json
import unittest
from unittest.mock import patch

from run_context import RunContext, bind_run
import work_hand as hand


def _context():
    return RunContext.create(kind="chat", goal="Обычное дело", principal_id="123",
                             scope="owner", origin_chat_id="123", origin_message_ids=[7])


class WorkHand(unittest.TestCase):
    def setUp(self):
        self.ctx = _context()

    def test_only_host_call_id_and_bound_run_reach_storage(self):
        row = {"id": "case-123", "revision": 1}
        with bind_run(self.ctx), patch.object(hand.work_cases, "enabled", return_value=True), \
                patch.object(hand.work_cases, "execute", return_value=row) as execute:
            result = json.loads(hand.invoke("trusted-call", action="accept", goal="Читать",
                                            next_move="Открыть", when=None))
            self.assertEqual(result, {**row, "ok": True})
            execute.assert_called_once_with(self.ctx, "accept", goal="Читать",
                                            next_move="Открыть", _call_id="trusted-call")
            for injected in ("_call_id", "ctx", "source", "chat_id"):
                self.assertFalse(json.loads(hand.tool_work(action="show", **{injected: "x"}))["ok"])
            execute.assert_called_once()

    def test_refusal_is_distinct_from_unknown_storage_failure(self):
        with bind_run(self.ctx), patch.object(hand.work_cases, "enabled", return_value=True), \
                patch.object(hand.work_cases, "execute", side_effect=ValueError("revision changed")) as execute:
            result = json.loads(hand.tool_work(action="finish", work_id="case-123", revision=2, evidence="e"))
            self.assertEqual(result, {"ok": False, "error": "revision changed"})
            execute.side_effect = OSError("write failed")
            with self.assertRaises(OSError):
                hand.tool_work(action="finish", work_id="case-123", revision=2, evidence="e")

    def test_disabled_or_unbound_never_reads_or_mutates_storage(self):
        with patch.object(hand.work_cases, "execute") as execute, patch.object(hand.work_cases, "rows") as rows:
            for enabled, ctx in ((False, self.ctx), (True, None)):
                with patch.object(hand.work_cases, "enabled", return_value=enabled), bind_run(ctx):
                    self.assertFalse(json.loads(hand.tool_work(action="show", work_id="case-123"))["ok"])
                    self.assertEqual(hand.agenda(), "")
        execute.assert_not_called()
        rows.assert_not_called()

    def test_agenda_shows_only_authorized_current_rows_and_no_payloads(self):
        before = [{"id": key, "goal": "STALE"} for key in ("case-a", "case-hidden", "case-closed")]
        visible = {"id": "case-a", "revision": 8, "status": "verifying", "goal": "Сделать",
                   "continuity": {"next_move": "Сверить", "wait_for": "time", "when": 1,
                                  "event": {"text": "EVENT PAYLOAD"}, "personal": False, "report_required": True,
                                  "report": {"state": "unknown", "text": "REPORT PAYLOAD"}}}
        with bind_run(self.ctx), patch.object(hand.work_cases, "enabled", return_value=True), \
                patch.object(hand.work_cases, "rows", return_value=before), \
                patch.object(hand.work_cases, "execute", side_effect=[
                    visible, ValueError("not visible"), {"status": "done"},
                ]) as execute:
            text = hand.agenda()
            self.assertEqual(json.loads(text.splitlines()[-1]), {"work": [{
                "id": "case-a", "revision": 8, "status": "verifying", "goal": "Сделать",
                "next_move": "Сверить", "wait_for": "time", "when": "1970-01-01T00:00:01+00:00",
                "report_state": "unknown", "personal": False, "report_required": True, "input_received": True,
            }]})
            self.assertEqual([c.args for c in execute.call_args_list], [(self.ctx, "show")] * 3)
            self.assertEqual([c.kwargs["work_id"] for c in execute.call_args_list],
                             [candidate["id"] for candidate in before])
