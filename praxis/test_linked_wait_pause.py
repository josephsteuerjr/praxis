"""A subscription is not a decision to lift a pause. Real linked pump, local model stub."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pytest

import agent
import forge
import forge_control
import forge_review
import mtproto_runner as runner
import run_manager
import tasks
import work_lifecycle as work
import work_receipts
import work_return as returns
from test_work_barrier_2112 import card, choose, claims, register, request
from test_work_lifecycle_1612 import bound, turn
from test_work_pump_1612 import ROOT, _pending, _publish, _tick, _write, pump


class LinkedWaitPause(unittest.TestCase):
    def setUp(self):
        self.patch = self.enterContext(pytest.MonkeyPatch.context())
        self.calls = pump.__wrapped__(Path(self.enterContext(TemporaryDirectory())), self.patch)
        self.patch.setenv("PRAXIS_WORK_LOOP", "off")
        self.patch.setattr(returns, "_next_scan", {})
        self.patch.setattr(returns, "_SUPPLIED", {})
        self.owner = turn(None)
        work.materialize(agent.BASE, ROOT)

    def wait(self, member, call="wait", kind="wake"):
        args = dict(kind=kind, goal="Read the result", after_forge_task=member["task_id"],
                    after_forge_agent=member["agent_id"])
        with bound(self.owner, "remind_self", args, call):
            return agent.tool_remind_self(**args)

    def assert_held(self, receipt):
        self.assertIs(receipt["wake_armed"], False)
        self.assertEqual(receipt["wake_state"], "paused")
        self.assertIn("resume", receipt["wake_note"])
        self.assertIs(receipt["timer_created"], False)
        self.assertFalse(tasks.list_open())
        self.assertEqual(receipt["revision"], card()["revision"])
        self.assertTrue(work._authored(card(), card()["history"][-1], "remind_self"))

    def test_three_blocked_subscriptions_ack_then_resume_one_real_turn(self):
        self.assertEqual(json.loads(choose(self.owner, "block"))["phase"], "blocked")
        original = work.last_decision(card())
        members = [request(n) for n in (11, 12, 13)]
        for n, member in enumerate(members):
            receipt = self.wait(member, str(n), kind="window" if n == 2 else "wake")
            self.assert_held(json.loads(receipt))
            self.assertEqual(work.last_decision(card()), original)
        facts = [_publish(ROOT, n)[1] for n in (11, 12, 13)]
        _tick()
        self.assertFalse(_pending() or self.calls or claims())
        self.assertEqual(card()["author_phase"], "blocked")
        self.assertEqual(len(card()["results"]), 3)
        self.assertTrue(all(i["muted"] and i["paused"] and not i["shown"] for i in card()["results"].values()))
        self.assertFalse(returns.scan_due(agent.BASE))
        self.patch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
        self.assertEqual(json.loads(choose(self.owner, "resume"))["phase"], "ready")
        # A replay returns its immutable old receipt, not a new pause or subscription.
        before = card()
        self.assertEqual(receipt, self.wait(members[-1], "2", kind="window"))
        self.assertEqual(before, card())
        self.assertTrue(returns.scan_due(agent.BASE))
        self.check_busy_then_idle_clock()
        _tick()
        rid, _, frame = self.calls[0]
        self.assertEqual((len(self.calls), len(claims())), (1, 1))
        self.assertEqual(set(claims()[0]["keys"]), {f["key"] for f in facts})
        for fact in facts:
            self.assertIn(fact["key"], frame)
            self.assertEqual(card()["results"][fact["key"]]["settled"], rid)
            self.assertTrue(returns.presentation_valid(agent._runs(), card(), fact["key"]))
        repeated = json.loads(self.wait(members[1], "repeat"))
        self.assertEqual((repeated["wake_armed"], repeated["wake_state"]), (False, "already_presented"))
        _tick()
        self.assertEqual(len(self.calls), 1)

    def check_busy_then_idle_clock(self):
        # Keep the real event scheduler and pass; no execution/maintenance processes.
        for module, name in ((forge_control, "consume_pending"), (forge, "tick_queued"),
                             (forge_review, "tick"), (forge, "reconcile_subagent_events")):
            self.patch.setattr(module, name, lambda *args: None)
        self.patch.setattr(runner, "_FORGE_EVENTS_TASK", None)
        self.patch.setattr(runner, "_debounce", {})
        self.patch.setattr(runner, "_passing", True)
        runner._FORGE_EVENT_LAST["ts"] = 0

        async def clock():
            await runner._forge_events_once()
            self.assertIsNone(runner._FORGE_EVENTS_TASK)
            self.patch.setattr(runner, "_passing", False)
            await runner._forge_events_once()
            self.assertIsNotNone(runner._FORGE_EVENTS_TASK)
            await runner._FORGE_EVENTS_TASK

        asyncio.run(clock())

    def test_all_ready_during_pause_is_not_a_wake(self):
        choose(self.owner, "defer")
        pair = [request(21), request(22)]
        for n in (21, 22):
            _publish(ROOT, n)
        _tick()  # both unexpected results are already retired from transport
        self.assertFalse(_pending() or self.calls)
        receipt = json.loads(register(self.owner, pair))
        self.assertEqual((receipt["state"], receipt["phase"]), ("ready", "deferred"))
        self.assert_held(receipt)
        _tick()
        self.assertFalse(self.calls)
        choose(self.owner, "resume")
        self.assertTrue(returns.scan_due(agent.BASE))
        _tick()
        _tick()
        self.assertEqual(len(self.calls), 1)
        self.assertIn(receipt["barrier_id"], self.calls[0][2])
        self.assertEqual(len(claims()[0]["keys"]), 2)

    def test_named_release_is_not_replaced_by_another_wait(self):
        a, b = request(31), request(32)
        first = json.loads(self.wait(a))
        self.assertEqual((first["wake_armed"], first["wake_state"]), (True, "waiting"))
        choose(self.owner, "defer", resume_on=first["target"])
        same = json.loads(self.wait(a, "again"))
        self.assertEqual((same["wake_armed"], same["wake_state"]), (True, "conditional"))
        self.assert_held(json.loads(self.wait(b, "different")))
        _publish(ROOT, 32)
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(card()["resume_on"], first["target"])
        _publish(ROOT, 31)
        _tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(claims()[0]["keys"]), 2)

    def test_quiet_is_not_a_pause_and_cannot_be_rearmed(self):
        m = request(41)
        _publish(ROOT, 41, quiet=True)
        _tick()
        choose(self.owner, "block")
        receipt = json.loads(self.wait(m))
        self.assertEqual((receipt["wake_armed"], receipt["wake_state"]), (False, "quiet"))
        choose(self.owner, "resume")
        _tick()
        self.assertTrue(next(iter(card()["results"].values()))["muted"])
        self.assertFalse(self.calls)

    def test_assignment_race_cannot_register_a_dead_target(self):
        m = request(51)
        path = forge.TASKS_DIR / ROOT / "agents" / m["agent_id"] / "request.json"
        original = card()
        lookup = work_receipts.lookup

        def replace(*args):
            result = lookup(*args)
            _write(path, dict(json.loads(path.read_bytes()), brief="other assignment"))
            return result

        with patch.object(work_receipts, "lookup", replace):
            self.assertIn("assignment changed", self.wait(m))
        self.assertEqual(card(), original)
        self.assertFalse(tasks.list_open())
