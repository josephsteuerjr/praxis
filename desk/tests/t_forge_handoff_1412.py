"""Regression with the real local ledger, journal and acquisition callback."""
import hashlib
import json
import unittest
from unittest import mock

import t_continuity_core as fixture
from t_continuity_core import ForgeEvents, agent, events


class HandoffTests(unittest.TestCase):
    setUp = fixture.ContinuityTests.setUp
    forge_setup = fixture.ContinuityTests.forge_setup
    forge_run = fixture.ContinuityTests.forge_run

    def stale(self, *, effect=False, count=1, dedicated=False):
        self.pump = self.forge_setup()
        for i in range(1, count):
            events.emit("subagent_result", "forge", {"task_id": "old", "agent_id": str(i)},
                        dedup_key=f"forge:old:{i}")
        self.old = events.undelivered(limit=count)
        if dedicated:
            self.old[0]["payload"]["self_review"] = True
        def start(rows):
            ctx = agent.ChannelContext(chat_id=None, principal_id=agent.PRAXIS_SELF_PRINCIPAL,
                                       owner=False, known=True, _scope_override="owner")
            run = agent._create_durable_run(ctx=ctx, kind="task_window", goal="old",
                                            conversation="old")
            self.rid = run.run_id
            if effect:
                self.manager.start_tool(self.rid, "unresolved", "fs_write", {}, side_effect=True)
                self.manager.transition(self.rid, "paused", expected="running")
            else:
                self.manager.request_cancel(self.rid, actor="helene:owner", reason="stop")
                self.assertEqual(self.manager.manifest(self.rid)["status"], "cancelled")
        with self.adapter.activation(lambda context: None):
            start(self.old)
        self.pump._save(dict(schema="helene.forge-handoff.v1", owner_stamp="0" * 64,
                             run_id=self.rid, events=self.old))
        self.raw = self.pump.path.read_bytes()
        self.before = list(self.manager.iter_events(self.rid, strict=True))
        events.bump_attempts([row["dedup_key"] for row in self.old])
        self.attempts = events._load_state()["attempts"]
        self.fresh = [events.emit("subagent_result", "forge",
                                 {"task_id": "new", "agent_id": str(i)},
                                 dedup_key=f"forge:new:{i}") for i in range(24)]

    def exercise(self):
        def complete(batch):
            self.assertEqual(batch, self.fresh)
            self.forge_run()
        with mock.patch.object(agent, "forge_event_turn", side_effect=complete) as handler:
            self.pump.tick()
            self.pump = ForgeEvents(self.adapter, events, self.pump.forge, self.pump.perception)
            self.pump.tick()
            self.pump.tick()
            handler.assert_called_once_with(self.fresh)
        self.assertEqual(events._load_state()["attempts"], self.attempts)
        self.assertEqual(set(events._load_delivered()), {row["dedup_key"] for row in self.fresh})
        self.assertEqual(events.undelivered(limit=100)[0]["dedup_key"], "forge:fixture:reviewer")
        self.assertEqual(self.held().read_bytes(), self.raw)
        self.assertEqual(self.before, list(self.manager.iter_events(self.rid, strict=True)))

    def held(self):
        digest = hashlib.sha256(self.raw).hexdigest()
        return self.pump.path.with_name("helene-forge-held-" + digest + ".json")

    def test_cancelled_conflict_does_not_starve_next_24(self):
        self.stale(count=50)
        self.exercise()

    def test_unknown_effect_no_resume_no_replay(self):
        self.stale(effect=True)
        self.exercise()
        with mock.patch.object(agent, "resume_durable_run") as resume:
            self.adapter.resume_due()
            resume.assert_not_called()
        self.assertEqual(self.before, list(self.manager.iter_events(self.rid, strict=True)))
        self.assertIn("unresolved", self.manager.outstanding_tools(self.rid))

    def test_dedicated_mismatch_first_seen_by_resume(self):
        self.stale(effect=True, dedicated=True)
        self.assertFalse(self.pump.suppress_dedicated_handoff())
        self.exercise()

    def test_same_stamp_paused_unresolved_effect_preserved(self):
        self.stale(effect=True)
        self.pump._save(dict(json.loads(self.raw), owner_stamp=self.adapter.owner_stamp()))
        self.raw = self.pump.path.read_bytes()
        self.exercise()
        self.assertIn("unresolved", self.manager.outstanding_tools(self.rid))

    def test_move_failure_preserves_slot_and_attempts(self):
        self.stale()
        with mock.patch.object(type(self.pump.path), "replace", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.pump.tick()
        self.assertEqual(self.pump.path.read_bytes(), self.raw)
        self.assertEqual(events._load_state()["attempts"], self.attempts)
        self.exercise()

    def test_restart_after_hold_preserves_original_even_when_stamp_restored(self):
        self.stale(effect=True)
        self.assertEqual(self.pump.excluded_runs(), {self.rid})
        self.assertFalse(self.pump.path.exists())
        self.pump = ForgeEvents(self.adapter, events, self.pump.forge, self.pump.perception)
        self.assertEqual(agent.resume_durable_run(self.rid)["reason"], "forge_hold")
        with mock.patch.object(self.adapter, "owner_stamp", return_value="0" * 64):
            self.exercise()

    def test_damaged_hold_is_not_a_receipt(self):
        self.stale(effect=True)
        self.pump.excluded_runs()
        self.held().write_bytes(self.raw + b" ")
        with self.assertRaisesRegex(ValueError, "Damaged Forge hold"):
            self.pump.tick()
        self.assertFalse(events._load_delivered())
        self.assertEqual(events._load_state()["attempts"], self.attempts)

    def test_invalid_key_leaves_original_slot(self):
        self.stale()
        bad = dict(json.loads(self.raw), events=[{"kind": "subagent_result"}])
        self.pump._save(bad)
        with self.assertRaisesRegex(ValueError, "Invalid held"):
            self.pump.tick()
        self.assertEqual(json.loads(self.pump.path.read_bytes()), bad)
        self.assertFalse(events._load_delivered())

    def test_unrelated_resume_and_held_delivery_plans(self):
        self.stale(effect=True)
        self.pump.excluded_runs()
        other = self.forge_run(status="paused").run_id
        plan = dict(run_id=self.rid, conversation_id="123")
        with (mock.patch.object(agent, "run_pending_text_deliveries", return_value=[plan]),
              mock.patch.object(agent, "run_pending_media_deliveries", return_value=[plan]),
              mock.patch.object(self.adapter, "deliver_telegram_plan") as send,
              mock.patch.object(agent, "_resume_stale_guard", return_value="") as guard,
              mock.patch.object(agent, "resume_durable_run", return_value={"status": "noop"}) as resume):
            self.adapter.telegram = object()
            self.adapter.media_sender = mock.Mock()
            self.adapter.resume_due()
            send.assert_not_called()
            self.adapter.media_sender.assert_not_called()
            guard.assert_called_once_with(self.manager, other)
            resume.assert_called_once_with(other)
        self.assertEqual(self.before, list(self.manager.iter_events(self.rid, strict=True)))
