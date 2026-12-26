"""Private owner notes remain private, including after a tool or an interruption."""
import json
import unittest
from unittest.mock import patch

import agent
import test_reply_hand as h
import turns
from test_turns import TurnsBase


class PrivateFacts(TurnsBase):
    def previous(self, **values):
        fields = dict(chat_id="101", scope="owner", held="unspoken", note="private report",
                      out="", delivery="authored", run_id="run-a")
        self._mk(**dict(fields, **values))

    def evidence(self, ctx=None, budget=1200, lever="on"):
        with h._lever(lever), patch.object(agent.notes, "read", return_value=""):
            # Hélène owns a fixed recent-work budget. Exercise zero at the
            # actual reader instead of importing the server policy module.
            if not budget:
                self.assertFalse(turns.recent_work_note("101", "owner", budget=0))
                return []
            return [json.loads(line) for line in
                    agent._presence_evidence(ctx or h._owner_dm()).splitlines()]

    def test_last_unspoken_note_carries_a_fact_without_a_second_copy(self):
        self.previous()
        turns._reset()
        rows = self.evidence()
        item = next(x["content"] for x in rows if x["label"] == "recent_work_note")
        self.assertEqual(item["reply_status"], "unspoken")
        self.assertEqual(item["delivery"], "authored")
        self.assertEqual(item["run_id"], "run-a")
        self.assertEqual(json.dumps(rows).count("private report"), 1)
        self.assertNotIn("reply_status", str(self.evidence(lever="off")))
        self.assertNotIn("reply_status", str(self.evidence(budget=0)))
        self.assertNotIn("private report", str(self.evidence(h._stranger_dm())))
        self.previous(note="", run_id="run-b")
        self.assertNotIn("reply_status", str(self.evidence()))

    def test_no_inference_for_silence_or_other_delivery_states(self):
        for values in [dict(held="voice"), dict(held="privacy"), dict(held=""),
                       dict(out="something"), dict(delivery="partial"),
                       dict(delivery="accepted"), dict(delivery="blocked"),
                       dict(delivery="failed")]:
            with self.subTest(values=values):
                self.previous(**values)
                self.assertNotIn("reply_status", str(self.evidence()))

    def test_reminder_only_in_direct_human_owner_turn(self):
        marker = "reply_status"
        with h._lever():
            self.assertIn(marker, agent._presence_frame(h._owner_dm()))
            self.assertNotIn(marker, agent._presence_frame(h._stranger_dm()))
            for ctx in (agent.ChannelContext(owner=True, is_dm=False, chat_id="-120"),
                        agent.ChannelContext(owner=False, is_dm=True, _scope_override="owner",
                                             principal_id=agent.PRAXIS_SELF_PRINCIPAL, chat_id="101")):
                self.assertNotIn(marker, agent._presence_frame(ctx))
        with h._lever("off"):
            self.assertNotIn(marker, agent._presence_frame(h._owner_dm()))


class NoSecondDelivery(h._TurnHarness):
    def test_tool_then_private_report_stays_local(self):
        with patch.dict(agent.TOOL_IMPL, {"recent_turns": lambda **kw: "local fixture"}):
            env, model = self.turn(h._calls_tool("read", "recent_turns", {}),
                                   h._says("private report"))
        self.assertEqual(model.calls, 2)
        self.assertEqual(env.text, "")
        self.assertFalse(self.hands.by("reply"))
        self.assertEqual(self.recorded.last.get("held"), "unspoken")
        self.assertEqual(self.recorded.last.get("note"), "private report")

    def test_report_sent_once_is_not_marked_unspoken(self):
        self.turn(h._calls_reply("answer", "Отчёт готов."), h._says("private report"))
        self.assertEqual(len(self.hands.by("reply")), 1)
        self.assertNotEqual(self.recorded.last.get("held"), "unspoken")
