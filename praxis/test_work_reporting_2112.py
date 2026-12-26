"""Exercise both dispatch paths, the real work card, WAL, pump and disk outbox.

Only provider decisions and Telegram's final I/O are scripted. Run through
praxis_test.py test_work_reporting_2112 or the normal unittest shard loader.
"""
import asyncio
import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import pytest

import agent
import forge
import mtproto_runner as runner
import run_context
import run_manager
import run_resume
import telegram_outbox
import work_bridge
import work_lifecycle as work
import work_loop
from core import events
from test_work_lifecycle_1612 import execution
from test_work_pump_1612 import ROOT, _initial_profile, _pending, _publish, _tick, _write, pump
from test_work_continuation_1912 import _arrives, _say, _status, _tool, Crash


BODY = "158 checks passed. Four findings. Stopped without installation."


def pilot(patch):
    # The pilot flag is installed after the test loader imported agent.
    # Apply the real startup declaration and restore the exact objects on cleanup.
    session = next(t for t in agent.FORGE_TOOLS if t["name"] == "coding_session")
    if "work" not in session["input_schema"]["properties"]:
        patch.setitem(session, "input_schema", copy.deepcopy(session["input_schema"]))
        for t in (agent.REMIND_SELF_TOOL, agent.MY_AGENDA_TOOL):
            patch.setitem(t, "description", t["description"])
        patch.setitem(agent.REMIND_SELF_TOOL, "input_schema", agent.REMIND_SELF_TOOL["input_schema"])
        work_bridge.describe_pilot(agent.FORGE_TOOLS, agent.REMIND_SELF_TOOL, agent.MY_AGENDA_TOOL)


class Reporting(unittest.TestCase):
    def setup_case(self, *, promise=True, hand=True, profile=False, current_contract=False, research=None):
        self.tmp = self.enterContext(TemporaryDirectory())
        patch = self.patch = self.enterContext(pytest.MonkeyPatch.context())
        pump.__wrapped__(Path(self.tmp), patch)
        patch.setenv("PRAXIS_WORK_LOOP", "off")
        patch.setenv("PRAXIS_CHAT_REPLY_HAND", "on" if hand else "off")
        patch.setenv("PRAXIS_OWNER_ID", "42")
        patch.setenv("PRAXIS_TOOLS_POINTERS", "off")
        patch.setattr(runner, "OWNER_ID", 42)
        patch.setattr(runner.client, "is_connected", lambda: True, raising=False)
        patch.setattr(runner, "_DIRECT_OUTBOX_RECOVERY", {})
        patch.setattr(runner, "_DIRECT_OUTBOX_RECONCILED", set())
        pilot(patch)
        if profile:
            _initial_profile(patch)
        self.hand = hand
        self.box = telegram_outbox.TelegramOutbox()
        patch.setattr(runner, "_DIRECT_OUTBOX", self.box)
        patch.setitem(agent._TELETHON, "linked_report", getattr(runner, "_sync_linked_report", None))
        self.wire, self.calls, self.late = [], [], []
        self.stage = ""
        self.source = agent.ChannelContext(chat_id="42", room_id="42", principal_id="42",
                owner=True, is_dm=True, known=True, addressed=True, address_message_id=14026,
                origin_message_id=14026, address_kind="direct")
        ctx = agent._create_durable_run(ctx=self.source, kind="chat", goal="MXACK19",
                                        conversation="Please report the verdict here.")
        ctx = self.ctx = replace(ctx, forge_task_id=ROOT)
        choice = dict(action="accept", bounds="offline", next_move="review")
        if promise:
            choice["report_required"] = True
        if research:
            choice['requirements'] = [research]
        args = dict(action="start", goal=ctx.goal, success_criteria=["tests"], work=choice)
        row = dict(id=ROOT, root=str(agent.BASE) if research else "/offline", run_context=ctx.to_dict(),
                   goal=ctx.goal, success_criteria=["tests"])
        proof = work.accept(execution(ctx, "coding_session", args, "accept"), ctx, self.source,
                            goal=ctx.goal, criteria=["tests"], choice=choice)
        if not current_contract:
            # Dated cards predate interim blocker notices. Preserve their stamped
            # contract, including explicit renewal after the delivered report.
            proof.pop("reporting_choice", None)
        work.stamp(row, proof)
        _write(forge.TASKS_DIR / ROOT / "task.json", row)
        work.materialize(agent.BASE, ROOT)
        agent._runs().transition(ctx.run_id, "done", expected="running")
        if promise:
            self.assertTrue(self.card()["report"]["promise"]["required"])

        async def entity(peer):
            if self.stage == "authority":
                patch.setattr(runner, "OWNER_ID", 73)
            if self.stage == "stop":
                _write(forge.TASKS_DIR / ROOT / "control.json", {"action": "stop"})
            return peer

        async def send(peer, text, **kw):
            await kw["before_send"]()
            self.wire.append((peer, kw["reply_to"], text, kw["delivery_key"]))
            if self.stage == "timeout":
                raise TimeoutError("private detail")
            return SimpleNamespace(id=700), kw["random_id"]

        patch.setattr(runner, "_resolve_entity", entity)
        patch.setattr(runner, "_send_message_idempotent", send)
        patch.setattr(runner, "_threadsafe_result", lambda fn, timeout: asyncio.run(fn()))
        self.event, self.fact = _publish(ROOT, 501, awaited=True)
        self.keys = [self.fact["key"]]
        patch.setattr(agent.llm, "chat", self.model)

    def card(self):
        return work.read(agent.BASE, ROOT)

    def model(self, *a, **kw):
        self.rid = run_context.current_run(required=True).run_id
        self.calls.append(copy.deepcopy(kw["messages"]))
        self.assertLessEqual(len(self.calls), len(self.steps))
        return self.steps[len(self.calls) - 1]()

    def decision(self, action="block", text=BODY):
        row = self.card()
        rev = row["revision"] + int(not row["results"][self.keys[-1]]["shown"])
        choice = dict(action=action, revision=rev, reason="checked", next_move="reassess", results=self.keys)
        if action == "finish":
            choice["checks"] = [dict(key=self.keys[0], detail="tests passed")]
        if text is not None:
            choice["report_text"] = text
        return _tool("coding_session", "decide", action="work", task_id=ROOT, work=choice)

    def report(self, **fields):
        rev = work.last_decision(self.card())["revision"]
        return _tool("coding_session", "report-" + str(len(self.calls)), action="work", task_id=ROOT,
                     work=dict(action="report", revision=rev, **fields))

    def end(self):
        return _tool("end_turn", "end", outcome="done", note="checked") if self.hand else _say("checked")

    def run_steps(self, *steps):
        self.steps = steps or (self.decision, self.report, self.end)
        _tick()

    def delivered(self):
        row = self.card()
        result = row["report"]
        self.assertEqual(result["delivery"]["state"], "accepted")
        decision = work.last_decision(row)
        wanted = f"linked-report:{ROOT}:{decision['revision']}:{hashlib.sha256(BODY.encode()).hexdigest()}"
        self.assertEqual(self.wire, [(42, 14026, BODY, wanted)])
        self.assertEqual(result["delivery"]["receipt"], self.box.get(wanted)["receipt"])
        self.assertEqual(result["draft"]["decision_revision"], decision["revision"])
        self.assertEqual(agent._runs().manifest(self.rid)["status"], "done")
        self.assertFalse(agent._runs().outstanding_tools(self.rid))
        self.assertFalse(row["claim"])

    def held(self):
        self.assertFalse(self.wire)
        self.assertNotEqual(agent._runs().manifest(self.rid)["status"], "done")
        self.assertNotEqual(self.card()["report"]["delivery"]["state"], "accepted")

    def crash(self, boundary):
        self.setup_case()
        saved = agent._runs().store_result
        preparing = self.box.prepare_text
        store = work._save

        def save(rid, value, **kw):
            if boundary == "decision_committed" and kw.get("call_id") == "decide":
                raise Crash
            ref = saved(rid, value, **kw)
            if kw.get("event_kind", "tool_result") == "tool_result" and kw.get("call_id") == boundary:
                raise Crash
            return ref

        def prepare(*a, **kw):
            if boundary == "intent":
                raise Crash
            return preparing(*a, **kw)

        def write(base, row, action, **fields):
            if (row.get("report") or {}).get("delivery", {}).get("state") == "accepted" and boundary == "card":
                raise Crash
            return store(base, row, action, **fields)

        with pytest.MonkeyPatch.context() as m:
            m.setattr(agent._runs(), "store_result", save)
            m.setattr(self.box, "prepare_text", prepare)
            m.setattr(work, "_save", write)
            with self.assertRaises(Crash):
                self.run_steps(lambda: self.decision(text=None), lambda: self.report(report_text=BODY), self.end)
        work_loop.release(self.rid)
        manager = run_manager.RunManager(agent.BASE)
        self.patch.setattr(agent, "_RUN_MANAGER", manager)
        self.box = telegram_outbox.TelegramOutbox()
        self.patch.setattr(runner, "_DIRECT_OUTBOX", self.box)
        self.assertTrue(any(e["to"] == "paused" for e in manager.recover(run_ids=[self.rid])))
        self.assertTrue(self.card()["report"]["promise"]["required"])
        plan = run_resume.plan_resume(manager, self.rid)
        self.assertTrue(plan.auto_resume, plan.reason)
        recovery = agent.resume_durable_run(self.rid)
        self.assertEqual(manager.manifest(self.rid)["status"], "done", recovery)
        _tick()
        self.delivered()

    def test_20d_freeze_before_wire(self):
        import rooms
        for mode in ("late", "invalid", "early"):
            with self.subTest(mode=mode):
                self.setup_case()
                self.patch.setattr(rooms, "FROZEN", agent.BASE / "memory/frozen_chats.json")
                journal = runner._journal_row
                reads = []

                async def read(key):
                    entry = await journal(key)
                    if entry["state"] == "in_flight":
                        reads.append(entry["attempt_event_id"])
                        if len(reads) == 2:
                            if mode == "late":
                                rooms.freeze("42")
                            else:
                                rooms.FROZEN.write_bytes(b"{")
                    return entry

                if mode == "early":
                    rooms.FROZEN.write_bytes(b"{")
                self.patch.setattr(runner, "_journal_row", read)
                self.run_steps()
                self.held()
                if mode == "early":
                    self.assertFalse(self.box.get(self.card()["report"]["delivery"]["idempotency_key"]))
                else:
                    self.assertGreaterEqual(len(reads), 2)
                self.doCleanups()

    def test_24b_strict_telegram_wire(self):
        self.setup_case(profile=True)
        schema = next(t["input_schema"] for t in agent.FORGE_TOOLS if t["name"] == "coding_session")
        strict = agent.llm._openai_strict_schema(schema)
        legacy, reporting, empty = strict["properties"]["work"]["anyOf"]
        self.assertEqual(len(legacy["required"]), 10)
        self.assertEqual(empty, {"type": "null"})
        self.assertIn("report_required", reporting["required"])

        def wire(response):
            block, = response.blocks
            raw = dict.fromkeys(strict["required"]) | block["input"]
            raw["work"] = dict.fromkeys(reporting["required"]) | raw["work"]
            block["input"] = raw
            return response

        self.run_steps(lambda: wire(self.decision()), lambda: wire(self.report()), self.end)
        self.delivered()

    def test_13c_correct_after_restart(self):
        for mode in ("text", "hand", "cancel"):
            with self.subTest(mode=mode):
                self.setup_case(hand=mode != "text")
                save = agent._runs().store_result

                def store(*args, **kw):
                    if mode == "cancel" and kw.get("call_id") == "report-2":
                        raise Crash
                    result = save(*args, **kw)
                    if mode != "cancel" and kw.get("event_kind") == "model_output" and len(self.calls) == 2:
                        raise Crash
                    return result

                with pytest.MonkeyPatch.context() as m:
                    m.setattr(agent._runs(), "store_result", store)
                    correction = (() if mode == "cancel" else
                                  ((lambda: _tool("end_turn", "early", outcome="done", note="early"))
                                   if self.hand else self.end,))
                    fields = dict(cancel_reason="stop") if mode == "cancel" else dict(report_text=BODY)
                    with self.assertRaises(Crash):
                        self.run_steps(lambda: self.decision(text=None), *correction,
                                       lambda: self.report(**fields), self.end)
                work_loop.release(self.rid)
                manager = run_manager.RunManager(agent.BASE)
                self.patch.setattr(agent, "_RUN_MANAGER", manager)
                self.box = telegram_outbox.TelegramOutbox()
                self.patch.setattr(runner, "_DIRECT_OUTBOX", self.box)
                self.box.recover()
                manager.recover(run_ids=[self.rid])
                plan = run_resume.plan_resume(manager, self.rid)
                self.assertTrue(plan.auto_resume, plan.reason)
                recovered = agent.resume_durable_run(self.rid)
                self.assertEqual(manager.manifest(self.rid)["status"], "done", recovered)
                _tick()
                journal = list(manager.iter_events(self.rid, strict=True))
                if mode == "cancel":
                    self.assertFalse(self.wire)
                    result, = [e for e in journal if e["kind"] == "tool_result" and e["call_id"] == "report-2"]
                    payload = run_resume.read_full_result_bytes(manager, self.rid, result["result"])
                    self.assertEqual(json.loads(payload)["state"], "refused")
                else:
                    self.delivered()
                    self.assertEqual(1, sum(e["kind"] == "linked_report_refusal" for e in journal))
                    self.assertEqual(self.calls[1], self.calls[2][:len(self.calls[1])])
                self.doCleanups()

    def test_08b_republish_during_reporting(self):
        self.setup_case()

        def repeat():
            work.observe(agent.BASE, self.fact, publication="copy", wake="same")
            return self.report()
        self.run_steps(self.decision, repeat, self.end)
        self.delivered()

    def test_15c_visible_until_confirmed(self):
        import work_overview
        from datetime import datetime, timezone
        for action in ("finish", "drop", "block"):
            with self.subTest(action=action):
                self.setup_case()
                self.stage = "timeout"
                self.run_steps(lambda: self.decision(action), self.report, self.end)
                row = self.card()
                self.assertEqual(row["phase"], "reporting")
                self.assertEqual(row["author_phase"], work.CHOICES[action])
                self.assertEqual(row["report"]["delivery"]["state"], "unknown")
                overview = work_overview.collect(agent.BASE, now=datetime.now(timezone.utc),
                                                 limit=100, lifecycle=[work.view(row)])
                self.assertIn("reporting", [item["state"] for item in overview["items"] if item["id"] == ROOT])
                self.assertEqual(len(self.wire), 1)
                self.doCleanups()

    def test_17b_repeated_projection_error(self):
        self.setup_case()
        save = work._save
        faults = []

        def fail(base, row, event, **kw):
            if event == "report" and row["report"]["delivery"]["state"] == "accepted" and len(faults) < 2:
                faults.append(row["revision"])
                raise OSError("fixture")
            return save(base, row, event, **kw)
        self.patch.setattr(work, "_save", fail)
        self.run_steps()
        self.assertEqual(len(faults), 2)
        self.delivered()
        manager = agent._runs()
        result, = [e for e in manager.iter_events(self.rid, strict=True)
                   if e["kind"] == "tool_result" and e["call_id"] == "report-2"]
        payload = json.loads(run_resume.read_full_result_bytes(manager, self.rid, result["result"]))
        self.assertEqual(payload["state"], "accepted")
        self.assertEqual(payload["receipt"]["message_id"], 700)

    def private_report(self, **fields):
        channel = agent.ChannelContext(chat_id=None, principal_id="praxis:self", is_dm=True,
                                       owner=False, known=True, _scope_override="owner")
        ctx = agent._create_durable_run(ctx=channel, kind="task_window", goal="review", conversation="settle")
        token = agent._TURN_CHANNEL.set(channel)
        try:
            self.steps = (lambda: self.report(**fields), lambda: _say("checked"))
            self.calls = []
            with run_context.bind_run(ctx):
                agent._terminal_tool_loop(system="test", tools=agent.FORGE_TOOLS, max_iters=3,
                                          messages=[dict(role="user", content="review")])
            manager = agent._runs()
            result, = [e for e in manager.iter_events(ctx.run_id, strict=True)
                       if e["kind"] == "tool_result" and e["call_id"] == "report-1"]
            manager.transition(ctx.run_id, "done", expected="running")
            return run_resume.read_full_result_bytes(manager, ctx.run_id, result["result"]).decode()
        finally:
            agent._TURN_CHANNEL.reset(token)

    def test_05c_later_explicit_report(self):
        self.setup_case()
        self.run_steps(lambda: self.decision("finish", None),
                       lambda: _tool("end_turn", "early", outcome="done"),
                       lambda: _tool("end_turn", "twice", outcome="done"))
        self.assertEqual(self.card()["phase"], "reporting")
        self.assertFalse(self.card()["claim"])
        self.assertFalse(self.wire)
        receipt = self.private_report(report_text=BODY)
        self.assertIn('"accepted"', receipt)
        self.assertEqual(self.card()["phase"], "done")
        self.assertEqual(json.loads(receipt), json.loads(self.private_report()))
        self.assertEqual(len(self.wire), 1)

    def test_05d_stale_private_report(self):
        self.setup_case()
        self.run_steps(self.decision, _status)
        self.assertEqual(self.card()["phase"], "reporting")
        self.assertFalse(self.card()["claim"])
        _write(forge.TASKS_DIR / ROOT / "control.json", {"action": "stop"})
        self.assertNotIn('"accepted"', self.private_report())
        self.assertFalse(self.wire)

    def test_16c_both_private_windows_checked_at_send(self):
        for mode in ("start", "old_context", "active_context", "old_uncertain"):
            with self.subTest(mode=mode):
                self.setup_case()
                self.run_steps(self.decision, _status)
                first = self.rid
                changed = []

                async def entity(peer):
                    manager = agent._runs()
                    target = first if mode.startswith("old") else self.rid
                    if mode == "old_uncertain":
                        manager.append_event(target, "tool_uncertain_error", call_id="decide")
                    elif mode == "start":
                        rows = list(manager.iter_events(target, strict=True))
                        next(e for e in rows if e["kind"] == "model_started")["kind"] = "removed"
                        path = manager.path(target) / "events.jsonl"
                        path.write_bytes(b"".join((json.dumps(e) + "\n").encode() for e in rows))
                    else:
                        path = manager.path(target) / "context.md"
                        path.write_bytes(path.read_bytes() + b"\n")
                    changed.append(mode)
                    return peer

                self.patch.setattr(runner, "_resolve_entity", entity)
                self.assertNotIn('"accepted"', self.private_report())
                self.assertEqual(changed, [mode])
                self.assertFalse(self.wire)
                self.doCleanups()

    def test_16d_held_author_proof_at_send(self):
        import rooms
        for separate in (False, True):
            for kind in ("clean", "model_started", "model_input", "model_output",
                         "tool_result", "context", "tool_uncertain_error"):
                with self.subTest(separate=separate, kind=kind):
                    self.setup_case()
                    self.patch.setattr(rooms, "FROZEN", agent.BASE / "memory/frozen_chats.json")

                    def frozen():
                        rooms.freeze("42")
                        return self.report(report_text=BODY)

                    self.run_steps(lambda: self.decision(text=None), *(() if separate else (frozen,)),
                                   self.end, self.end)
                    if separate:
                        rooms.freeze("42")
                        self.assertIn("held_before_intent", self.private_report(report_text=BODY))
                    self.assertEqual(self.card()["report"]["delivery"]["state"], "ready")
                    rooms.unfreeze("42")
                    manager, rid = agent._runs(), self.rid
                    changed = []

                    async def resolve(peer):
                        events = list(manager.iter_events(rid, strict=True))
                        cid = "report-1" if separate else "report-2"
                        start = next(e for e in events if e["kind"] == "tool_started" and e["call_id"] == cid)
                        previous = next(e for e in reversed(events) if e["kind"] == "model_output"
                                        and e["seq"] < start["seq"])
                        if kind == "tool_uncertain_error":
                            manager.append_event(rid, kind, call_id=cid)
                        elif kind == "context":
                            path = manager.path(rid) / "context.md"
                            path.write_bytes(path.read_bytes() + b"x")
                        elif kind != "clean":
                            target = cid if kind == "tool_result" else previous["call_id"]
                            event = next(e for e in events if e["kind"] == kind and e["call_id"] == target)
                            if kind == "model_started":
                                event["kind"] = "removed"
                                path = manager.path(rid) / "events.jsonl"
                                path.write_bytes(b"".join((json.dumps(e) + "\n").encode() for e in events))
                            else:
                                path = manager.path(rid) / event["result"]["path"]
                                path.write_bytes(path.read_bytes() + b"x")
                        changed.append(kind)
                        return peer

                    self.patch.setattr(runner, "_resolve_entity", resolve)
                    receipt = self.private_report()
                    self.assertEqual(changed, [kind])
                    self.assertEqual(len(self.wire), int(kind == "clean"))
                    self.assertEqual('"accepted"' in receipt, kind == "clean")
                    self.doCleanups()

    def test_16e_held_result_must_match(self):
        import rooms
        for mode in ("unknown", "accepted", "refused", "revision", "clean"):
            with self.subTest(mode=mode):
                self.setup_case()
                self.patch.setattr(rooms, "FROZEN", agent.BASE / "memory/frozen_chats.json")
                manager = agent._runs()
                save = manager.store_result
                captured = []

                def store(rid, value, **kw):
                    if kw.get("call_id", "").startswith("report-") and not captured:
                        record = json.loads(value)
                        self.assertEqual(record["error"], "held_before_intent")
                        if mode == "revision":
                            record["revision"] += 1
                        elif mode != "clean":
                            record = dict(state=mode, revision=record["revision"])
                            if mode == "unknown":
                                record["receipt"] = None
                            if mode == "accepted":
                                record["receipt"] = dict(message_id=705, random_id=116)
                        value = json.dumps(record)
                        captured.append((rid, record))
                    return save(rid, value, **kw)

                # Hold a report with the decision text or with a separately written draft.
                self.run_steps(lambda: self.decision(text=BODY if mode in ("unknown", "revision") else None),
                               self.end, self.end)
                rooms.freeze("42")
                if mode in ("revision", "clean"):
                    self.assertIn("held_before_intent", self.private_report(report_text=BODY))
                self.patch.setattr(manager, "store_result", store)
                self.private_report(**(dict(report_text=BODY) if mode in ("accepted", "refused") else {}))
                (author, recorded), = captured
                result, = [e for e in manager.iter_events(author, strict=True)
                           if e["kind"] == "tool_result" and e["call_id"] == "report-1"]
                self.assertEqual(json.loads(run_resume.read_full_result_bytes(
                    manager, author, result["result"])), recorded)
                key = self.card()["report"]["delivery"]["idempotency_key"]
                self.assertIsNone(self.box.get(key))
                rooms.unfreeze("42")
                receipt = self.private_report()
                self.assertEqual(len(self.wire), int(mode == "clean"))
                self.assertEqual('"accepted"' in receipt, mode == "clean")
                if mode != "clean":
                    self.assertIsNone(self.box.get(key))
                self.doCleanups()

    def test_16b_unanswered_at_send(self):
        self.setup_case()
        changed = []

        async def resolve(peer):
            manager = agent._runs()
            journal = list(manager.iter_events(self.rid, strict=True))
            last = next(e for e in reversed(journal) if e["kind"] == "model_input")
            data = run_resume.read_full_result_bytes(manager, self.rid, last["result"]).decode()
            manager.store_result(self.rid, data, call_id="unexpected", name="model-input",
                                 event_kind="model_input", metadata=last.get("metadata"))
            manager.append_event(self.rid, "model_started", call_id="unexpected", role="voice")
            changed.append(True)
            return peer

        self.patch.setattr(runner, "_resolve_entity", resolve)
        self.run_steps()
        self.assertTrue(changed)
        self.held()

    def test_01_finish(self):
        self.setup_case()
        self.run_steps(lambda: self.decision("finish"), self.report, self.end)
        self.delivered()
        self.assertEqual(self.card()["phase"], "done")

    def test_02_block(self):
        self.setup_case()
        self.run_steps()
        self.delivered()
        self.assertEqual(self.card()["phase"], "blocked")
        self.assertEqual(self.card()["reason"], "checked")

    def test_03_unpromised(self):
        self.setup_case(promise=False)
        self.run_steps(lambda: self.decision(text=None), self.end)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.wire)
        self.assertIsNone(self.card().get("report"))
        self.assertEqual(agent._runs().manifest(self.rid)["status"], "done")

    def test_04_defer(self):
        self.setup_case()
        self.run_steps(lambda: self.decision("defer", None), self.end)
        self.assertEqual(self.card()["phase"], "deferred")
        self.assertEqual(agent._runs().manifest(self.rid)["status"], "done")
        self.assertFalse(self.wire)

    def test_05_owed(self):
        self.setup_case()

        def later():
            self.assertEqual(self.card()["report"]["delivery"]["state"], "owed")
            return self.report(report_text=BODY)
        self.run_steps(lambda: self.decision(text=None), later, self.end)
        self.delivered()

    def test_06_repeat(self):
        self.setup_case()
        self.run_steps(self.decision, self.report, lambda: self.report(report_text=BODY), self.end)
        self.delivered()
        refs = [e["result"] for e in agent._runs().iter_events(self.rid)
                if e["kind"] == "tool_result" and e["call_id"].startswith("report")]
        self.assertEqual(len(refs), 2)
        receipts = [json.loads(run_resume.read_full_result_bytes(agent._runs(), self.rid, ref))["receipt"]
                    for ref in refs]
        self.assertEqual(receipts[0], receipts[1])

    def test_07_conflict(self):
        self.setup_case()
        self.run_steps(self.decision, lambda: self.report(report_text="different"), self.end)
        self.held()
        self.assertEqual(self.card()["report"]["draft"]["text"], BODY)

    def test_08_republish(self):
        self.setup_case()
        self.run_steps()
        _publish(ROOT, 501)
        _tick()
        self.delivered()
        self.assertEqual(len(self.calls), 3)

    def test_09_duplicate_event(self):
        self.setup_case()
        _publish(ROOT, 501)
        self.run_steps()
        _tick()
        self.delivered()
        self.assertEqual(len(self.calls), 3)

    def test_10_after_end(self):
        self.setup_case()
        self.run_steps()
        self.delivered()
        for _ in range(2):
            _tick()
            asyncio.run(runner._direct_outbox_once())
        self.delivered()
        self.assertFalse(run_resume.plan_resume(agent._runs(), self.rid).auto_resume)

    def test_11_crash_before_intent(self):
        self.crash("intent")

    def test_12_crash_post_wire(self):
        self.crash("card")

    def test_13_crash_before_draft(self):
        self.crash("decide")

    def test_13b_missing_decision_receipt(self):
        self.crash("decision_committed")

    def test_14_crash_before_end(self):
        self.crash("report-2")

    def test_15_unknown(self):
        self.setup_case()
        self.stage = "timeout"
        self.run_steps(self.decision, self.report, self.report, self.end)
        self.assertEqual(len(self.wire), 1)
        self.assertEqual(self.card()["report"]["delivery"]["state"], "unknown")
        self.assertNotIn("private detail", str(self.card()))
        self.assertNotEqual(agent._runs().manifest(self.rid)["status"], "done")
        self.box.recover()
        asyncio.run(runner._direct_outbox_once())
        self.assertEqual(len(self.wire), 1)

    def test_16_torn_journal(self):
        self.setup_case()

        def tear():
            original = agent._runs().iter_events
            self.patch.setattr(agent._runs(), "iter_events", lambda *a, **kw:
                               (e for e in original(*a, **kw) if e["kind"] != "model_started"))
            return self.report()
        self.run_steps(self.decision, tear)
        self.held()

    def test_17_late_local_error(self):
        self.setup_case()
        original = work._save
        faults = []

        def write(base, row, action, **kw):
            if not faults and row["report"]["delivery"]["state"] == "accepted":
                faults.append(True)
                raise OSError("private detail")
            return original(base, row, action, **kw)
        self.patch.setattr(work, "_save", write)
        self.run_steps()
        self.assertEqual(faults, [True])
        self.delivered()

    def test_18_no_new_address(self):
        self.setup_case()
        self.run_steps(self.decision, lambda: self.report(address="43"), self.end)
        self.held()

    def test_19_authority_at_wire(self):
        self.setup_case()
        self.stage = "authority"
        self.run_steps()
        self.held()

    def test_20_stop_at_wire(self):
        self.setup_case()
        self.stage = "stop"
        self.run_steps()
        self.held()

    def test_21_quiet(self):
        self.setup_case()

        def quiet():
            row = self.card()
            row["results"][self.keys[0]]["quiet"] = True
            work._save(agent.BASE, row, "quiet")
            return self.report()
        self.run_steps(self.decision, quiet)
        self.held()

    def test_22_new_revision(self):
        self.setup_case()

        def replace_decision():
            row = self.card()
            work._save(agent.BASE, row, "resume")
            return _tool("coding_session", "stale", action="work", task_id=ROOT,
                         work=dict(action="report", revision=row["revision"] - 1))
        self.run_steps(self.decision, replace_decision)
        self.assertFalse(self.wire)

    def test_20e_pre_intent_refusal_needs_new_request(self):
        import rooms
        for mode in ("owner", "freeze", "withdraw", "draft"):
            with self.subTest(mode=mode):
                self.setup_case()
                self.patch.setattr(rooms, "FROZEN", agent.BASE / "memory/frozen_chats.json")

                def hold():
                    if mode == "owner":
                        self.patch.setattr(runner, "OWNER_ID", 73)
                    else:
                        rooms.freeze("42")
                    return self.report(**(dict(report_text=BODY) if mode == "draft" else {}))

                self.run_steps(lambda: self.decision(text=None if mode == "draft" else BODY),
                               hold, self.end, self.end)
                delivery = self.card()["report"]["delivery"]
                self.assertEqual(delivery["state"], "ready")
                self.assertEqual(delivery["error"], "held_before_intent")
                self.assertIsNone(self.box.get(delivery["idempotency_key"]))
                rooms.unfreeze("42")
                self.patch.setattr(runner, "OWNER_ID", 42)
                self.box.recover()
                asyncio.run(runner._direct_outbox_once())
                self.assertFalse(self.wire)
                if mode == "withdraw":
                    self.assertIn('"refused"', self.private_report(cancel_reason="withdraw"))
                    self.assertFalse(self.wire)
                else:
                    self.assertIn('"accepted"', self.private_report())
                    self.assertEqual(len(self.wire), 1)
                self.doCleanups()

    def test_23_refuse(self):
        self.setup_case()
        self.run_steps(self.decision, lambda: self.report(cancel_reason="Withdrawn explicitly"), self.end)
        rep = self.card()["report"]
        self.assertEqual(rep["delivery"]["state"], "refused")
        self.assertIn("Withdrawn explicitly", str(rep))
        self.assertFalse(self.wire)
        self.assertEqual(agent._runs().manifest(self.rid)["status"], "done")

    def test_23b_refusal_is_final(self):
        for later in (False, True):
            for body in (None, BODY):
                with self.subTest(later=later, drafted=bool(body)):
                    self.setup_case()
                    tail = [] if later else [lambda: self.report(report_text=BODY)]
                    self.run_steps(lambda: self.decision(text=body),
                                   lambda: self.report(cancel_reason="withdrawn"), *tail, self.end)
                    if later:
                        self.assertNotIn('"accepted"', self.private_report(report_text=BODY))
                    self.assertFalse(self.wire)
                    report = self.card()["report"]
                    self.assertEqual(report["delivery"]["state"], "refused")
                    self.assertEqual(report["cancel_reason"], "withdrawn")
                    self.assertEqual(bool(report["draft"]), bool(body))
                    self.doCleanups()

    def test_24_profiles(self):
        for profile in (False, True):
            for hand in (False, True):
                with self.subTest(profile=profile, hand=hand):
                    self.setup_case(profile=profile, hand=hand)
                    self.run_steps()
                    self.delivered()
                    self.doCleanups()

    def test_24c_pointers_native(self):
        import tool_offerings
        import tool_profile
        for hand in (False, True):
            with self.subTest(hand=hand):
                self.setup_case(profile=True, hand=hand)
                self.patch.setenv("PRAXIS_TOOLS_POINTERS", "on")
                self.patch.setenv("PRAXIS_WORK_LOOP", "on")
                known = tool_offerings.local_function_names(agent.catalog_tools_for(self.source, include_profile=True))
                pinned = (tool_offerings.PROFILE_CORE | agent.owner_telegram_tools.NAMES) & known
                tool_profile.change(agent.BASE, action="set", scope="global", room_id="", expected_revision=1,
                                    known=known, pinned=pinned, reason="native work in pointers",
                                    run_id="run-profile-fixture", mode="pointers", native=["coding_session"])

                def confirm(*a, **kw):
                    self.assertTrue({"coding_session", "call"} <= tool_offerings.local_function_names(kw["tools"]))
                    return self.model(*a, **kw)
                self.patch.setattr(agent.llm, "chat", confirm)
                self.run_steps()
                self.delivered()
                self.doCleanups()

    def test_24d_hidden_session_holds_until_explicit_restore(self):
        import tool_offerings
        import tool_profile
        self.setup_case(profile=True)
        self.patch.setenv("PRAXIS_TOOLS_POINTERS", "on")
        known = tool_offerings.local_function_names(agent.catalog_tools_for(self.source, include_profile=True))
        pinned = (tool_offerings.PROFILE_CORE | agent.owner_telegram_tools.NAMES) & known

        def choose(rev, name):
            tool_profile.change(agent.BASE, action="set", scope="global", room_id="", expected_revision=rev,
                                known=known, pinned=pinned, reason="fixture", run_id="run-profile-fixture",
                                mode="pointers", native=[name])

        choose(1, "fs_read")
        self.run_steps()
        _tick()
        self.assertFalse(self.wire or self.calls or self.card()["claim"])
        self.assertFalse(self.card()["results"][self.keys[0]]["shown"])
        choose(2, "coding_session")
        _tick()
        self.delivered()

    def test_25_supplement(self):
        self.setup_case()

        def arrive():
            self.keys.append(_arrives(self, 502)["key"])
            return _status()
        self.run_steps(arrive, self.decision, self.report, self.end)
        self.delivered()
        self.assertEqual(self.calls[0], self.calls[1][:len(self.calls[0])])
        row = self.card()
        self.assertNotEqual(*(row["results"][k]["shown"] for k in self.keys))
        self.assertEqual({row["results"][k]["decision"] for k in self.keys},
                         {row["report"]["draft"]["decision_call_key"]})

    def test_26_legacy_bytes(self):
        self.setup_case(promise=False)
        path = work._location(agent.BASE, ROOT) / "TASK.md"
        before = path.read_bytes()
        self.assertIsNone(self.card()["report"])
        self.assertEqual(before, path.read_bytes())

    def test_27_floor(self):
        self.setup_case()
        fake = "sk-" + "Z" * 30
        self.run_steps(lambda: self.decision(text=None), lambda: self.report(report_text=fake), self.end)
        self.held()
        self.assertNotIn(fake, str(self.card()))
        self.assertFalse(self.box.pending())

    def test_27b_invalid_draft_never_enters_outbox(self):
        for mode in ("decision", "report", "length", "id", "control", "valid"):
            with self.subTest(mode=mode):
                self.setup_case()
                value = "Report 1\x00unit"
                if mode in ("length", "valid"):
                    value = "💡" * 1898 + ("A" if mode == "length" else "") + " \n\tZ"
                if mode in ("id", "control"):
                    value = BODY

                def issue():
                    if mode in ("id", "control"):
                        cid = "x" * 257 if mode == "id" else "line\nbreak"
                        return _tool("coding_session", cid, action="work", task_id=ROOT,
                                     work=dict(action="report", revision=work.last_decision(
                                         self.card())["revision"], report_text=BODY))
                    return self.report(report_text=value)

                calls = []
                prepare = self.box.prepare_text

                def track(*args, **kw):
                    calls.append(kw["text"])
                    return prepare(*args, **kw)
                self.patch.setattr(self.box, "prepare_text", track)
                if mode == "decision":
                    self.run_steps(lambda: self.decision(text=value), self.end, self.end)
                else:
                    self.run_steps(lambda: self.decision(text=None), issue, self.end, self.end)
                rep = self.card()["report"]
                if mode == "valid":
                    self.assertEqual(calls, [value])
                    self.assertEqual([w[2] for w in self.wire], [value])
                else:
                    self.assertFalse(calls)
                    self.assertFalse(self.wire)
                    self.assertEqual(rep["delivery"]["state"], "owed")
                    self.assertIsNone(rep["draft"])
                    if mode == "report":
                        self.assertIn('"accepted"', self.private_report(report_text=BODY))
                        self.assertEqual(len(self.wire), 1)
                self.doCleanups()

    def test_27c_invalid_decision_allows_correction(self):
        self.setup_case()

        def corrected():
            report = self.card()["report"]
            self.assertIsNone(report["decision_revision"])
            self.assertIsNone(report["draft"])
            response = self.decision("finish", BODY)
            response.blocks[0]["id"] = "corrected"
            return response

        self.run_steps(lambda: self.decision("finish", "bad\x00draft"), corrected, self.report, self.end)
        self.delivered()

    def test_27d_preexisting_invalid_held_draft(self):
        import rooms
        import work_reporting
        self.setup_case()
        self.patch.setattr(rooms, "FROZEN", agent.BASE / "memory/frozen_chats.json")
        rooms.freeze("42")
        # Simulate an older experimental writer that allowed NUL in the draft.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(work_reporting, "text", lambda value, **kw: value)
            self.run_steps(lambda: self.decision("finish", "bad\x00draft"), self.report, self.end, self.end)
        rooms.unfreeze("42")
        self.assertEqual(self.card()["report"]["delivery"]["state"], "ready")
        self.assertNotIn('"accepted"', self.private_report())
        self.assertEqual(self.card()["report"]["delivery"]["state"], "ready")
        self.assertIn('"refused"', self.private_report(cancel_reason="not deliverable"))
        self.assertFalse(self.wire)

    def test_28_control(self):
        self.setup_case()
        self.patch.setenv("PRAXIS_WORK_LOOP", "on")
        self.run_steps(lambda: _tool("task_control", "control", action="done", evidence="checked"))
        self.held()
        self.assertFalse(work_loop.taken(self.rid))


    def test_05b_early_close_then_report(self):
        for hand in (False, True):
            with self.subTest(hand=hand):
                self.setup_case(hand=hand)
                self.run_steps(lambda: self.decision(text=None),
                               lambda: _tool("end_turn", "early", outcome="done", note="early") if hand else _say("early"),
                               lambda: self.report(report_text=BODY), self.end)
                self.delivered()
                self.assertNotIn("early", [e.get("call_id") for e in agent._runs().iter_events(self.rid)
                                            if e["kind"] == "tool_started"])
                self.doCleanups()

    def test_07b_conflicting_outbox(self):
        self.setup_case()

        def collide():
            key = self.card()["report"]["delivery"]["idempotency_key"]
            self.box.prepare_text(key, peer_id=43, reply_to=3, text="different", call_id="report-2",
                                  purpose="tool:linked_report", run_id=self.rid)
            return self.report()
        self.run_steps(self.decision, collide, self.end)
        asyncio.run(runner._direct_outbox_once())
        self.held()
        self.assertEqual(self.card()["report"]["delivery"]["error"], "outbox_conflict")
        manager = agent._runs()
        result, = [e for e in manager.iter_events(self.rid, strict=True)
                   if e["kind"] == "tool_result" and e["call_id"] == "report-2"]
        self.assertIn(b"outbox_conflict", run_resume.read_full_result_bytes(manager, self.rid, result["result"]))

    def test_07c_conflict_at_prepare(self):
        for mode in ("text", "call_id", "io", "later"):
            with self.subTest(mode=mode):
                self.setup_case()
                prepare = self.box.prepare_text
                attempts = []

                def place(key, **fields):
                    attempts.append((key, fields))
                    if mode in ("io", "later"):
                        raise OSError("no durable result")
                    prepare(key, **(fields | {mode: "different"}))
                    return prepare(key, **fields)

                self.patch.setattr(self.box, "prepare_text", place)
                self.run_steps(self.decision, self.report, self.end, self.end)
                (key, fields), = attempts
                expected = "receipt_unconfirmed" if mode in ("io", "later") else "outbox_conflict"
                self.assertEqual(self.card()["report"]["delivery"]["error"], expected)
                if mode == "later":
                    prepare(key, **(fields | {"call_id": "different"}))
                reply = self.private_report()
                self.assertEqual("outbox_conflict" in reply, mode != "io")
                self.assertEqual(self.card()["report"]["delivery"]["state"], "unknown")
                self.assertEqual(len(attempts), 1)
                self.assertFalse(self.wire)
                self.doCleanups()

    def test_10b_duplicate_end(self):
        self.setup_case()
        self.run_steps()
        self.delivered()
        import work_return
        with self.assertRaises(work.Conflict):
            work_return.before_tool(agent.BASE, agent._runs().context(self.rid), agent._runs(),
                                    closing=dict(id="end", args=dict(outcome="done", note="checked")))
        self.delivered()

    def test_15b_receipt_after_timeout(self):
        self.setup_case()
        self.stage = "timeout"

        def late():
            d = self.card()["report"]["delivery"]
            self.assertEqual(d["state"], "unknown")
            key = d["idempotency_key"]
            self.box.mark_accepted(key, message_id=700, random_id=telegram_outbox.stable_random_id(key))
            return self.report()
        self.run_steps(self.decision, self.report, late, self.end)
        self.delivered()

    def test_18b_different_chat(self):
        self.setup_case()
        denied = []

        def foreign():
            ctx = replace(run_context.current_run(), origin_chat_id="43", delivery_chat_id="43")
            choice = dict(action="report", revision=self.card()["revision"])
            args = dict(action="work", task_id=ROOT, work=choice)
            with self.assertRaises(work.Conflict):
                work_bridge.decide(agent.BASE, ROOT, execution(ctx, "coding_session", args, "other-chat"),
                                   ctx, choice, agent._runs())
            denied.append(True)
            return self.report()
        self.run_steps(self.decision, foreign, self.end)
        self.assertEqual(denied, [True])
        self.delivered()

    def test_19b_changed_seal(self):
        self.setup_case()

        def alter():
            task = work.task(agent.BASE, ROOT)
            task["linked_work"]["address"]["reply_to"] = 14027
            _write(forge.TASKS_DIR / ROOT / "task.json", task)
            return self.report()
        self.run_steps(self.decision, alter)
        self.held()

    def test_20b_owner_pause(self):
        self.setup_case()

        def pause():
            agent._runs().request_pause(self.rid, actor="owner", reason="stop")
            return self.report()
        self.run_steps(self.decision, pause)
        self.held()

    def test_20c_autonomy_pause(self):
        self.setup_case()

        def pause():
            _write(agent.BASE / "memory/.control/autonomy-paused.json", {})
            return self.report()
        self.run_steps(self.decision, pause)
        self.held()

    def test_21b_superseded(self):
        self.setup_case()

        def supersede():
            row = self.card()
            row["results"][self.keys[0]]["superseded"] = "new"
            work._save(agent.BASE, row, "report")
            return self.report()
        self.run_steps(self.decision, supersede)
        self.held()

    def test_24b_loop_legacy(self):
        self.setup_case(hand=False)
        self.patch.setenv("PRAXIS_WORK_LOOP", "on")
        self.run_steps()
        self.delivered()

    def test_28b_control_after_decision(self):
        self.setup_case()
        self.patch.setenv("PRAXIS_WORK_LOOP", "on")
        self.run_steps(self.decision, lambda: _tool("task_control", "early", action="done", evidence="checked"))
        self.held()
        self.assertFalse(work_loop.taken(self.rid))

    def test_28c_arbitrary_tool_after_decision(self):
        self.setup_case()
        called = []
        self.patch.setitem(agent.TOOL_IMPL, "send_message", lambda **kw: called.append(kw))
        self.run_steps(self.decision, lambda: _tool("send_message", "send", to="42", text=BODY))
        self.held()
        self.assertFalse(called)

    def test_28d_sibling(self):
        self.setup_case()

        def mixed():
            report = self.report()
            report.blocks.extend(_tool("coding_session", "other", action="status", task_id=ROOT).blocks)
            return report
        self.run_steps(self.decision, mixed)
        self.held()

    def window_steps(self, *steps, channel=None, full=False, kind="task_window"):
        channel = channel or agent.ChannelContext(chat_id=None, principal_id="praxis:self", is_dm=True,
                                                  owner=False, known=True, _scope_override="owner")
        ctx = agent._create_durable_run(ctx=channel, kind=kind, goal="own review", conversation="verify")
        token = agent._TURN_CHANNEL.set(channel)
        self.steps = steps + (lambda: _say("checked"),)
        self.calls = []
        try:
            with run_context.bind_run(ctx):
                tools = (agent.offered_tools_for(channel, agent._tool_offering_plan(channel)) if full
                         else agent.FORGE_TOOLS + [agent.REMIND_SELF_TOOL, agent.TASK_CONTROL_TOOL,
                                                   agent.SEND_MESSAGE_TOOL])
                agent._terminal_tool_loop(system="test", tools=tools, max_iters=len(self.steps)+1,
                                          messages=[dict(role="user", content="verify")])
            manager = agent._runs()
            receipts = {e["call_id"]: run_resume.read_full_result_bytes(manager, ctx.run_id, e["result"]).decode()
                        for e in manager.iter_events(ctx.run_id, strict=True) if e["kind"] == "tool_result"}
            manager.transition(ctx.run_id, "done", expected="running")
            return receipts
        finally:
            agent._TURN_CHANNEL.reset(token)

    def old_result(self, consumed):
        self.setup_case(hand=False)

        def pause():
            response = self.decision("defer", None)
            if not consumed:
                response.blocks[0]["input"]["work"]["results"] = []
            return response
        self.run_steps(pause, self.end)
        self.assertEqual(self.card()["phase"], "deferred")
        self.assertFalse(self.card()["claim"])
        self.shown_run = self.rid
        self.patch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
        self.assertFalse(self.wire)

    def choose(self, action, *, body=None):
        row = self.card()
        unresolved = [k for k, v in row["results"].items() if v["shown"] and not v.get("decision")]
        choice = dict(action=action, revision=row["revision"], reason="fresh choice", next_move="record",
                      results=[] if action == "resume" else unresolved)
        if body is not None:
            choice["report_text"] = body
        if action == "finish":
            choice["checks"] = [dict(key=self.keys[0], detail="verified")]
        return _tool("coding_session", "later-" + action, action="work", task_id=ROOT, work=choice)

    def test_05e_repeated_wait_must_not_strand_pending_report(self):
        for ready, cancel in ((True, False), (False, False), (True, True), (False, True)):
            with self.subTest(ready=ready, cancel=cancel):
                self.setup_case()
                self.run_steps(lambda: self.decision("block", BODY if ready else None),
                               lambda: _tool("end_turn", "early", outcome="done"),
                               lambda: _tool("end_turn", "twice", outcome="done"))
                before = self.card()
                self.assertEqual(before["phase"], "reporting")
                self.patch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
                wait = self.window_steps(lambda: _tool("remind_self", "wait", kind="wake", goal="same result",
                                             after_forge_task=ROOT, after_forge_agent="agent-000001f5"))
                self.assertIn("[work]", wait["wait"])
                self.assertEqual(self.card(), before)
                fields = {"cancel_reason": "withdrawn"} if cancel else {"report_text": BODY}
                response = json.loads(self.private_report(**fields))
                self.assertEqual(response["state"], "refused" if cancel else "accepted")
                self.assertEqual(len(self.wire), int(not cancel))
            self.doCleanups()

    def test_04b_resume_explicit_decision_from_saved_result(self):
        for consumed, action in ((False, "block"), (True, "block"), (True, "drop"), (False, "finish")):
            with self.subTest(consumed=consumed, action=action):
                self.old_result(consumed)
                original = self.card()["results"][self.keys[0]]["shown"]
                self.window_steps(lambda: self.choose("resume"))
                self.assertEqual(self.card()["author_phase"], "active")
                self.assertIsNone(self.card()["report"]["decision_revision"])
                rc = self.window_steps(lambda: self.choose(action, body=BODY), self.report)
                self.assertTrue(rc["later-" + action].startswith("{"), rc)
                self.assertEqual(json.loads(rc["later-" + action])["action"], action)
                self.assertEqual(json.loads(rc["report-2"])["state"], "accepted")
                self.assertEqual(self.card()["results"][self.keys[0]]["shown"], original)
                self.assertFalse(self.card()["claim"])
                self.assertEqual(json.loads(self.private_report())["state"], "accepted")
                _tick()
                self.assertEqual([w[:3] for w in self.wire], [(42, 14026, BODY)])
            self.doCleanups()

    def test_04c_resume_in_same_window(self):
        self.old_result(True)
        rc = self.window_steps(lambda: self.choose("resume"), lambda: self.choose("drop"),
                               lambda: self.report(cancel_reason="explicit withdrawal"))
        self.assertTrue(rc["later-drop"].startswith("{"), rc)
        self.assertEqual(json.loads(rc["report-3"])["state"], "refused")
        self.assertEqual(self.card()["author_phase"], "dropped")
        self.assertFalse(self.wire)

    def test_05f_decide_after_undecided_presentation(self):
        self.setup_case(hand=False)
        self.run_steps(lambda: _say("I read the result"))
        self.assertFalse(self.card()["claim"])
        self.assertIsNone(work.last_decision(self.card()))
        rc = self.window_steps(lambda: self.choose("block"), lambda: self.report(report_text=BODY))
        self.assertTrue(rc["later-block"].startswith("{"), rc)
        self.assertEqual(json.loads(rc["report-2"])["state"], "accepted")
        self.assertEqual(len(self.wire), 1)

    def test_23c_withdraw_after_new_fact_without_sending_stale_draft(self):
        self.setup_case()
        self.run_steps(self.decision, lambda: _tool("end_turn", "early", outcome="done"),
                       lambda: _tool("end_turn", "twice", outcome="done"))
        _publish(ROOT, 690)
        _tick()
        self.assertEqual(len(self.card()["results"]), 2)
        self.assertNotIn('"accepted"', self.private_report())
        withdrawn = self.private_report(cancel_reason="evidence changed")
        self.assertTrue(withdrawn.startswith("{"), withdrawn)
        self.assertEqual(json.loads(withdrawn)["state"], "refused")
        self.assertFalse(self.wire)

    def test_05g_preexisting_repeat_wait_uses_only_identical_receipt(self):
        self.setup_case()
        self.run_steps(self.decision, lambda: _tool("end_turn", "early", outcome="done"),
                       lambda: _tool("end_turn", "again", outcome="done"))
        # Replay the exact pre-fix registration for a previously decided fact.
        args = dict(kind="wake", goal="same", after_forge_task=ROOT, after_forge_agent="agent-000001f5")
        ctx = agent._runs().context(self.rid)
        origin = work._identity(execution(ctx, "remind_self", args, "legacy"), ctx, "remind_self", args)
        with work.work_store._Lock(work._location(agent.BASE, ROOT)):
            row = self.card()
            work.register(agent.BASE, row, origin, action="wait", reason=row["reason"],
                          next_move=row["next_move"], wait_goal="same", target=self.fact["target"],
                          route="forge_event", already_received=self.keys, timer_created=False)
        self.assertEqual(json.loads(self.private_report())["state"], "accepted")
        self.assertEqual(len(self.wire), 1)

    def test_28e_only_report_after_private_choice(self):
        for name in ("task_control", "send_message"):
            with self.subTest(name=name):
                self.old_result(True)
                called = []
                self.patch.setitem(agent.TOOL_IMPL, name, lambda **kw: called.append(kw))
                op = (dict(action="done", evidence="checked") if name == "task_control"
                      else dict(to="42", text=BODY))
                with self.assertRaisesRegex(work.Conflict, "only the direct report"):
                    self.window_steps(lambda: self.choose("resume"), lambda: self.choose("block", body=BODY),
                                      lambda: _tool(name, "denied", **op))
                self.assertFalse(called)
                self.assertFalse(self.wire)
                self.assertEqual(self.card()["phase"], "reporting")
                agent._runs().transition(self.rid, "failed", expected="running")
                self.assertEqual(json.loads(self.private_report())["state"], "accepted")
                self.assertEqual(len(self.wire), 1)
            self.doCleanups()

    def test_05h_private_correction_once(self):
        self.old_result(False)
        rc = self.window_steps(lambda: self.choose("resume"), lambda: self.choose("block"),
                               lambda: _say("early close"), lambda: self.report(report_text=BODY))
        self.assertEqual(json.loads(rc["report-4"])["state"], "accepted")
        self.assertEqual(len(self.wire), 1)
        self.assertIn("report", str(self.calls[3][-1]))

    def test_16f_missing_model_start_in_original_or_lift(self):
        self.old_result(True)
        self.window_steps(lambda: self.choose("resume"))
        manager = agent._runs()
        before = self.card()
        original = manager.iter_events
        for target in (self.shown_run, self.rid):
            with self.subTest(target=target), pytest.MonkeyPatch.context() as patch:
                def damaged(rid, *args, **kw):
                    return (e for e in original(rid, *args, **kw)
                            if rid != target or e["kind"] != "model_started")
                patch.setattr(manager, "iter_events", damaged)
                rc = self.window_steps(lambda: self.choose("block", body=BODY))
                self.assertIn("[work]", rc["later-block"])
                self.assertEqual(self.card(), before)
                self.assertFalse(self.wire)

    def test_21c_quiet_after_private_decision_and_before_report(self):
        self.old_result(False)

        def quiet():
            row = self.card()
            row["results"][self.keys[0]]["quiet"] = True
            work._save(agent.BASE, row, "quiet", result=self.keys[0])
            return self.report()
        with self.assertRaises(work.Conflict):
            self.window_steps(lambda: self.choose("resume"), lambda: self.choose("block", body=BODY),
                              quiet, lambda: _say("first"))
        self.assertEqual(self.card()["phase"], "reporting")
        self.assertFalse(self.wire)

    def test_04d_no_final_without_resume_or_with_sibling(self):
        self.old_result(False)
        before = self.card()
        self.assertIn("[work]", self.window_steps(lambda: self.choose("drop"))["later-drop"])
        self.assertEqual(before, self.card())
        self.window_steps(lambda: self.choose("resume"))
        before = self.card()

        def mixed():
            choice = self.choose("block", body=BODY)
            choice.blocks.extend(_tool("coding_session", "other", action="status", task_id=ROOT).blocks)
            return choice
        self.assertIn("[work]", self.window_steps(mixed)["later-block"])
        self.assertEqual(before, self.card())
        self.assertFalse(self.wire)

    def test_13d_recover_private_choice_after_card_before_result(self):
        self.old_result(True)
        self.window_steps(lambda: self.choose("resume"))
        original = agent._runs().store_result

        def save(rid, value, **kw):
            if kw.get("call_id") == "later-block":
                raise Crash
            return original(rid, value, **kw)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(agent._runs(), "store_result", save)
            with self.assertRaises(Crash):
                self.window_steps(lambda: self.choose("block"), lambda: self.report(report_text=BODY))
        self.assertEqual(self.card()["phase"], "reporting")
        work_loop.release(self.rid)
        manager = run_manager.RunManager(agent.BASE)
        self.patch.setattr(agent, "_RUN_MANAGER", manager)
        self.assertTrue(any(e["to"] == "paused" for e in manager.recover(run_ids=[self.rid])))
        plan = run_resume.plan_resume(manager, self.rid)
        self.assertTrue(plan.auto_resume, plan.reason)
        recovery = agent.resume_durable_run(self.rid)
        self.assertEqual(manager.manifest(self.rid)["status"], "done", recovery)
        self.assertEqual([e["action"] for e in self.card()["history"]].count("block"), 1)
        self.assertEqual(len(self.wire), 1)

    def renewed(self, name, **fields):
        answer = self.choose(name)
        answer.blocks[0]["input"]["work"].update(fields)
        return answer

    def test_22b_explicit_renewal_on_the_same_presentation(self):
        for earlier, at_resume in (("accepted", True), ("refused", True), ("accepted", False)):
            with self.subTest(earlier=earlier, at_resume=at_resume):
                self.setup_case(hand=False)
                if earlier == "accepted":
                    self.run_steps()
                else:
                    self.run_steps(self.decision, lambda: self.report(cancel_reason="withdraw"), self.end)
                initial = self.card()
                self.assertEqual(initial["report"]["delivery"]["state"], earlier)
                first = initial["report"]["delivery"]["idempotency_key"]
                self.patch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
                confirm = {"report_required": True}
                self.window_steps(lambda: self.renewed("resume", **(confirm if at_resume else {})))
                self.assertEqual(self.card()["author_phase"], "active")
                self.assertEqual(len(self.wire), int(earlier == "accepted"))
                message = "Clarification after a separate explicit choice."
                rc = self.window_steps(lambda: self.renewed("drop", report_text=message,
                                                            **({} if at_resume else confirm)), self.report)
                self.assertTrue(rc["later-drop"].startswith("{"), rc)
                self.assertEqual(json.loads(rc["report-2"])["state"], "accepted")
                self.assertEqual(self.wire[-1][:3], (42, 14026, message))
                self.assertNotEqual(first, self.wire[-1][3])
                self.assertEqual(json.loads(self.private_report())["state"], "accepted")
                self.assertEqual(len(self.wire), 1 + int(earlier == "accepted"))
                self.assertIn(initial["report"], [e.get("report_snapshot") for e in self.card()["history"]])
                self.assertEqual(initial["results"], self.card()["results"])
            self.doCleanups()

    def test_22c_explicit_private_block_twice(self):
        self.old_result(True)
        self.window_steps(lambda: self.choose("resume"), lambda: self.choose("block", body=BODY), self.report)
        first = self.card()["report"]
        self.window_steps(lambda: self.renewed("resume", report_required=True))
        self.assertEqual(len(self.wire), 1)
        self.assertIsNone(self.card()["report"]["draft"])
        answer = self.window_steps(lambda: self.choose("drop", body="New status."), self.report)
        self.assertEqual(json.loads(answer["report-2"])["state"], "accepted")
        self.assertNotEqual(first["delivery"]["idempotency_key"], self.wire[-1][3])
        self.assertEqual(len(self.wire), 2)

    def test_22d_renewal_keeps_the_previous_receipt_in_scope(self):
        self.setup_case(hand=False)
        self.run_steps()
        self.delivered()
        prior = self.rid
        self.window_steps(lambda: self.renewed("resume", report_required=True))
        self.assertIsNone(self.card()["report"]["draft"])
        from work_reporting import replay_key
        log = agent._runs().path(prior) / "events.jsonl"
        key = replay_key(prior, "report-2").encode()
        data = log.read_bytes()
        self.assertEqual(data.count(key), 1)
        log.write_bytes(data.replace(key, key[:-1] + b"x"))
        before = self.card()
        receipts = self.window_steps(lambda: self.choose("drop", body="No evidence."))
        self.assertTrue(receipts["later-drop"].startswith("[work]"), receipts)
        self.assertEqual(self.card(), before)
        self.assertEqual(len(self.wire), 1)

    def test_22e_plain_resume_produces_no_second_promise(self):
        self.setup_case(hand=False)
        self.run_steps()
        self.delivered()
        previous = self.card()["report"]
        receipts = self.window_steps(lambda: self.choose("resume"), lambda: self.choose("drop"))
        self.assertTrue(receipts["later-drop"].startswith("{"), receipts)
        self.assertEqual(self.card()["report"], previous)
        self.assertEqual(len(self.wire), 1)

    def corrupt_choice_key(self, rid):
        import work_reporting
        ledger = agent._runs().path(rid) / "events.jsonl"
        old = ledger.read_bytes()
        key = work_reporting.decision_key(rid, "later-block").encode()
        self.assertEqual(old.count(key), 1)
        changed = key[:-1] + (b"1" if key[-1:] == b"0" else b"0")
        ledger.write_bytes(old.replace(key, changed))

    def recover_personal(self, mode, *, corrupt=False, switch=False):
        self.old_result(True)
        self.window_steps(lambda: self.choose("resume"))
        self.hand = mode != "legacy"
        self.patch.setenv("PRAXIS_CHAT_REPLY_HAND", "on" if self.hand else "off")
        if mode == "control":
            self.patch.setenv("PRAXIS_WORK_LOOP", "on")
        called = []
        self.patch.setitem(agent.TOOL_IMPL, "send_message", lambda **kw: called.append(kw) or "not allowed")
        m = agent._runs()
        save, append = m.store_result, m.append_event

        def second():
            if mode in ("native", "recorded_native"):
                return _tool("end_turn", "early", outcome="done")
            if mode == "outside":
                return _tool("send_message", "outside", to="42", text="not allowed")
            if mode == "control":
                return _tool("task_control", "other", action="done", evidence="no")
            if mode == "report":
                return self.report()
            return _say("premature")

        def store(rid, value, **kw):
            result = save(rid, value, **kw)
            if not mode.startswith("recorded") and kw.get("event_kind") == "model_output" and len(self.calls) == 2:
                raise Crash
            return result

        def event(*a, **kw):
            result = append(*a, **kw)
            if mode.startswith("recorded") and "linked_report_refusal" in a:
                raise Crash
            return result
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(m, "store_result", store)
            patch.setattr(m, "append_event", event)
            with self.assertRaises(Crash):
                self.window_steps(lambda: self.choose("block", body=BODY), second, self.report, self.end, full=True)
        rid = self.rid
        self.assertEqual(self.card()["phase"], "reporting")
        work_loop.release(rid)
        backend = run_manager.RunManager(agent.BASE)
        self.patch.setattr(agent, "_RUN_MANAGER", backend)
        self.assertTrue(any(e["to"] == "paused" for e in backend.recover(run_ids=[rid])))
        if corrupt:
            self.corrupt_choice_key(rid)
        if switch:
            self.patch.setenv("PRAXIS_LINKED_WORK", "off")
        plan = run_resume.plan_resume(backend, rid)
        if switch or corrupt:
            if plan.auto_resume:
                try:
                    agent.resume_durable_run(rid)
                except (work.Conflict, agent.DurableExecutionError, agent.RunStopped):
                    pass
            self.assertFalse(called)
            self.assertFalse(self.wire)
            self.assertEqual(backend.manifest(rid)["status"], "paused")
            self.assertEqual(self.card()["phase"], "reporting")
            self.assertFalse(any(e["kind"] == "tool_started" and e["call_id"] != "later-block"
                                 for e in backend.iter_events(rid, strict=True)))
            return
        self.assertTrue(plan.auto_resume, plan.reason)
        self.assertEqual(plan.kind, "continue_checkpoint")
        recovery = agent.resume_durable_run(rid)
        self.assertEqual(backend.manifest(rid)["status"], "done", recovery)
        self.assertEqual(len(self.wire), 1)
        self.assertEqual(self.calls[1], self.calls[2][:len(self.calls[1])])
        self.assertEqual(self.card()["report"]["delivery"]["state"], "accepted")
        journal = list(backend.iter_events(rid, strict=True))
        self.assertEqual(1, sum(e["kind"] == "linked_report_refusal" for e in journal))
        self.assertFalse(any(e["kind"] == "tool_started" and e["call_id"] == "early" for e in journal))

    def test_13e_private_premature_close_restart(self):
        for mode in ("legacy", "text", "recorded", "native", "recorded_native"):
            with self.subTest(mode=mode):
                self.recover_personal(mode)
            self.doCleanups()

    def test_16g_completed_choice_key_still_matters_on_resume(self):
        for mode in ("outside", "control", "native", "report"):
            with self.subTest(mode=mode):
                self.recover_personal(mode, corrupt=True)
            self.doCleanups()

    def test_20f_disabling_pilot_does_not_release_a_private_decision(self):
        self.recover_personal("outside", switch=True)

    def test_16h_completed_choice_key_still_matters_at_wire(self):
        self.old_result(True)
        self.window_steps(lambda: self.choose("resume"))
        send = runner._send_message_idempotent
        reached = []

        async def final_check(peer, text, **kw):
            reached.append(True)
            self.corrupt_choice_key(self.rid)
            return await send(peer, text, **kw)
        self.patch.setattr(runner, "_send_message_idempotent", final_check)
        try:
            self.window_steps(lambda: self.choose("block", body=BODY), self.report)
        except (work.Conflict, agent.DurableExecutionError, agent.RunStopped):
            pass
        self.assertEqual(reached, [True])
        self.assertFalse(self.wire)
        self.assertIn(self.card()["report"]["delivery"]["state"], ("queued", "unknown"))

    def test_23b_private_wake_can_lift_but_cannot_deliver(self):
        for prior in ("defer", "accepted", "plain"):
            with self.subTest(prior=prior):
                if prior == "defer":
                    self.old_result(True)
                else:
                    self.setup_case(hand=False)
                    self.run_steps()
                    self.delivered()
                count = len(self.wire)
                item = self.card()["results"][self.keys[0]]["shown"]
                new = {"report_required": True}
                lift = lambda: self.renewed("resume", **({} if prior == "plain" else new))
                attempt = lambda: self.renewed("drop", report_text="Fresh reply.",
                                               **(new if prior == "plain" else {}))
                rc = self.window_steps(lift, attempt, full=True, kind="wake")
                self.assertEqual(json.loads(rc["later-resume"])["action"], "resume")
                self.assertTrue(rc["later-drop"].startswith("[work]"), rc)
                self.assertEqual(self.card()["author_phase"], "active")
                self.assertEqual(len(self.wire), count)
                self.patch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
                rc = self.window_steps(attempt, self.report)
                self.assertTrue(rc["later-drop"].startswith("{"), rc)
                self.assertEqual(json.loads(rc["report-2"])["state"], "accepted")
                self.assertEqual(self.wire[-1][:3], (42, 14026, "Fresh reply."))
                self.assertEqual(len(self.wire), count + 1)
                self.assertEqual(item, self.card()["results"][self.keys[0]]["shown"])
            self.doCleanups()

    def lost_private_receipt(self, mode, *, damaged=False, repeat=False, recorded=False, race=None):
        import work_reporting
        self.old_result(True)
        self.window_steps(lambda: self.choose("resume"))
        self.patch.setenv("PRAXIS_CHAT_REPLY_HAND", "on")
        self.hand = True
        if mode == "late":
            self.stage = "timeout"
        m = agent._runs()
        original = m.store_result

        target = "report-3" if repeat else "report-2"

        def interrupt(rid, value, **kw):
            if kw.get("call_id") == target:
                if recorded:
                    original(rid, value, **kw)
                raise Crash
            return original(rid, value, **kw)
        body = None if mode in ("new_text", "cancel") else BODY

        def report():
            if mode == "cancel":
                return self.report(cancel_reason="withdrawn")
            if mode == "new_text":
                return self.report(report_text=BODY)
            return self.report()
        with pytest.MonkeyPatch.context() as p:
            p.setattr(m, "store_result", interrupt)
            with self.assertRaises(Crash):
                self.window_steps(lambda: self.choose("block", body=body), report,
                                  *([report] if repeat else []), self.end, full=True)
        rid = self.rid
        work_loop.release(rid)
        backend = run_manager.RunManager(agent.BASE)
        self.patch.setattr(agent, "_RUN_MANAGER", backend)
        self.box = telegram_outbox.TelegramOutbox()
        self.patch.setattr(runner, "_DIRECT_OUTBOX", self.box)
        self.box.recover()
        backend.recover(run_ids=[rid])
        if mode == "late":
            key = self.card()["report"]["delivery"]["idempotency_key"]
            self.box.mark_accepted(key, message_id=700, random_id=telegram_outbox.stable_random_id(key))
            asyncio.run(runner._direct_outbox_once())
            self.stage = ""
        expected = "refused" if mode == "cancel" else "accepted"
        self.assertEqual(self.card()["report"]["delivery"]["state"], expected)
        before = self.card()
        self.assertEqual(len(self.wire), int(mode != "cancel"))
        self.assertEqual(list(backend.outstanding_tools(rid)), [] if recorded else [target])
        if race:
            steps, calls = self.steps, self.calls
            fields = {"report_required": True} if race == "renew" else {}
            action = "resume" if race == "renew" else race
            result = self.window_steps(lambda: self.renewed(action, **fields), self.end, full=True)
            self.assertEqual(before, self.card(), result)
            self.assertIn("recover the previous report receipt", result["later-" + action])
            self.steps, self.calls, self.rid = steps, calls, rid
        if mode == "new_text":
            # A competing renewal cannot erase the evidence needed by recovery.
            steps, calls = self.steps, self.calls
            result = self.window_steps(lambda: self.renewed("resume", report_required=True), self.end, full=True)
            self.assertIn("recover the previous report receipt", result["later-resume"])
            self.assertEqual(before, self.card())
            self.steps, self.calls, self.rid = steps, calls, rid
        if damaged:
            path = backend.path(rid) / "events.jsonl"
            key = work_reporting.replay_key(rid, target).encode()
            data = path.read_bytes()
            self.assertEqual(data.count(key), 1)
            path.write_bytes(data.replace(key, key[:-1] + b"x"))
        # Recovery can only complete the local receipt. Do not re-enter the report executor.
        invoked = []
        with pytest.MonkeyPatch.context() as p:
            p.setattr(work_reporting, "execute", lambda *a, **kw: invoked.append(True))
            recovery = agent.resume_durable_run(rid)
        self.assertFalse(invoked)
        self.assertEqual(len(self.wire), int(mode != "cancel"))
        self.assertEqual(before, self.card())
        if damaged:
            self.assertEqual(backend.manifest(rid)["status"], "paused", recovery)
            self.assertEqual(list(backend.outstanding_tools(rid)), [target])
            return
        self.assertEqual(backend.manifest(rid)["status"], "done", recovery)
        self.assertFalse(backend.outstanding_tools(rid))
        result, = [e for e in backend.iter_events(rid, strict=True)
                   if e["kind"] == "tool_result" and e["call_id"] == target]
        outcome = json.loads(run_resume.read_full_result_bytes(backend, rid, result["result"]))
        self.assertEqual(outcome["state"], "unknown" if recorded and mode == "late" else expected)
        self.assertEqual(outcome["revision"], before["report"]["decision_revision"])
        if outcome["state"] == "accepted":
            self.assertEqual(outcome["receipt"], before["report"]["delivery"]["receipt"])
        self.window_steps(lambda: self.renewed("resume", report_required=True))
        self.window_steps(lambda: self.choose("drop", body="Second report."), self.report)
        self.assertEqual(len(self.wire), 1 + int(mode != "cancel"))
        self.assertEqual(len({w[3] for w in self.wire}), len(self.wire))

    def test_12b_private_result_missing_after_commit(self):
        for mode in ("sent", "cancel", "late"):
            with self.subTest(mode=mode):
                self.lost_private_receipt(mode)
            self.doCleanups()

    def test_14b_recovery_owns_only_its_original_report_text_and_revision(self):
        self.lost_private_receipt("new_text")

    def test_16i_private_receipt_cannot_be_recreated_from_a_different_call(self):
        for mode in ("sent", "cancel"):
            with self.subTest(mode=mode):
                self.lost_private_receipt(mode, damaged=True)
            self.doCleanups()

    def test_14c_drop_cannot_replace_unrecorded_outcome(self):
        for mode in ("sent", "cancel", "late"):
            with self.subTest(mode=mode):
                self.lost_private_receipt(mode, race="drop")
            self.doCleanups()

    def test_06c_repeated_receipt_recovery_is_read_only(self):
        for mode, race, damaged in (("sent", None, False), ("sent", "renew", False),
                                    ("new_text", "drop", False), ("sent", None, True)):
            with self.subTest(mode=mode, race=race, damaged=damaged):
                self.lost_private_receipt(mode, repeat=True, race=race, damaged=damaged)
            self.doCleanups()

    def test_14d_wait_for_terminal_release_even_with_a_result(self):
        for mode, race in (("sent", "renew"), ("sent", "drop"), ("sent", "resume"),
                           ("cancel", "renew"), ("late", "renew")):
            with self.subTest(mode=mode, race=race):
                self.lost_private_receipt(mode, recorded=True, race=race)
            self.doCleanups()

    def test_28b_private_result_without_a_start_never_releases_tools(self):
        self.damaged_start(False)

    def test_16j_neighboring_card_cannot_release_the_window(self):
        self.damaged_start(True)

    def damaged_start(self, neighbor):
        for op in ("control", "other", "end", "text", "report"):
            with self.subTest(op=op):
                self.old_result(True)
                self.window_steps(lambda: self.choose("resume"))
                self.patch.setenv("PRAXIS_CHAT_REPLY_HAND", "on")
                self.patch.setenv("PRAXIS_WORK_LOOP", "on")
                self.hand = True
                called = []
                self.patch.setitem(agent.TOOL_IMPL, "send_message", lambda **kw: called.append(kw) or "outside")

                if neighbor:
                    other = ROOT[:-1] + ("f" if ROOT[-1] != "f" else "e")
                    ctx = agent._create_durable_run(ctx=self.source, kind="chat", goal="neighbor", conversation="new")
                    ctx = replace(ctx, forge_task_id=other)
                    accept = dict(action="accept", bounds="offline", next_move="check", report_required=True)
                    args = dict(action="start", goal=ctx.goal, success_criteria=["tests"], work=accept)
                    row = dict(id=other, root="/offline", run_context=ctx.to_dict(), goal=ctx.goal,
                               success_criteria=["tests"])
                    work.stamp(row, work.accept(execution(ctx, "coding_session", args, "second"), ctx,
                                                self.source, goal=ctx.goal, criteria=["tests"], choice=accept))
                    _write(forge.TASKS_DIR / other / "task.json", row)
                    work.materialize(agent.BASE, other)
                    agent._runs().transition(ctx.run_id, "done", expected="running")
                    previous = work.read(agent.BASE, other)
                    self.assertEqual(previous["report"]["delivery"]["state"], "owed")

                def lost_start():
                    m = agent._runs()
                    ledger = m.path(self.rid) / "events.jsonl"
                    rows = ledger.read_bytes().splitlines(True)
                    index, = [i for i, line in enumerate(rows) if json.loads(line)["kind"] == "tool_started"
                              and json.loads(line)["call_id"] == "later-block"]
                    if neighbor:
                        self.assertEqual(rows[index].count(ROOT.encode()), 1)
                        rows[index] = rows[index].replace(ROOT.encode(), other.encode(), 1)
                    else:
                        rows[index] = rows[index].replace(b"tool_started", b"tool_starteX", 1)
                    ledger.write_bytes(b"".join(rows))
                    self.assertEqual(m.status(self.rid)["unknown_result_call_ids"], [] if neighbor else ["later-block"])
                    if op == "control":
                        return _tool("task_control", "ctl", action="done", evidence="read")
                    if op == "other":
                        return _tool("send_message", "other", to="42", text="not allowed")
                    if op == "report":
                        return self.report()
                    if op == "text":
                        return _say("early")
                    return self.end()
                try:
                    self.window_steps(lambda: self.choose("block", body=BODY), lost_start,
                                      self.end, self.end, full=True)
                except (work.Conflict, agent.DurableExecutionError, agent.RunStopped):
                    pass
                self.assertFalse(called)
                self.assertFalse(self.wire)
                self.assertEqual(self.card()["phase"], "reporting")
                if neighbor:
                    self.assertEqual(work.read(agent.BASE, other), previous)
                else:
                    self.assertTrue(agent._runs().status(self.rid)["unknown_result_call_ids"])
                starts = [e["call_id"] for e in agent._runs().iter_events(self.rid, strict=True)
                          if e["kind"] == "tool_started"]
                self.assertEqual(starts, ["later-block"] if neighbor else [])
            self.doCleanups()

    def test_14e_reader_keeps_its_result_when_another_window_moves_on(self):
        import work_reporting
        for race, damage in (("renew", False), ("resume", False), ("drop", False), ("renew", True)):
            with self.subTest(race=race, damage=damage):
                self.setup_case()
                self.run_steps()
                self.delivered()
                before = self.card()
                m = agent._runs()
                store = m.store_result
                observed = []

                def cut(rid, value, **kw):
                    if kw.get("call_id") == "report-1":
                        observed.append(json.loads(value))
                        raise Crash
                    return store(rid, value, **kw)
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(m, "store_result", cut)
                    with self.assertRaises(Crash):
                        self.window_steps(lambda: self.report(report_text=BODY), self.end, full=True)
                self.assertEqual(self.card(), before)
                expected = dict(state="accepted", receipt=before["report"]["delivery"]["receipt"],
                                revision=before["report"]["decision_revision"])
                self.assertEqual(observed, [expected])
                rid, calls, steps = self.rid, self.calls, self.steps
                work_loop.release(rid)
                backend = run_manager.RunManager(agent.BASE)
                self.patch.setattr(agent, "_RUN_MANAGER", backend)
                self.box = telegram_outbox.TelegramOutbox()
                self.patch.setattr(runner, "_DIRECT_OUTBOX", self.box)
                self.box.recover()
                backend.recover(run_ids=[rid])
                fields = {"report_required": True} if race == "renew" else {}
                action = "resume" if fields else race
                receipts = self.window_steps(lambda: self.renewed(action, **fields), self.end, full=True)
                self.assertEqual(json.loads(receipts["later-" + action])["action"], action)
                if fields:
                    self.window_steps(lambda: self.choose("drop", body="A different decision."),
                                      self.report, self.end, full=True)
                saved, wire = self.card(), list(self.wire)
                self.assertEqual(len(wire), 1 + int(bool(fields)))
                self.steps, self.calls, self.rid = steps, calls, rid
                if damage:
                    ledger = backend.path(rid) / "events.jsonl"
                    data = ledger.read_bytes()
                    raw = work_reporting.replay_key(rid, "report-1").encode()
                    self.assertIn(raw, data)
                    ledger.write_bytes(data.replace(raw, raw[:-1] + b"x", 1))
                recovery = agent.resume_durable_run(rid)
                self.assertEqual(saved, self.card())
                self.assertEqual(wire, self.wire)
                if damage:
                    self.assertEqual(backend.manifest(rid)["status"], "paused", recovery)
                    self.assertEqual(list(backend.outstanding_tools(rid)), ["report-1"])
                else:
                    self.assertEqual(backend.manifest(rid)["status"], "done", recovery)
                    result, = [e for e in backend.iter_events(rid, strict=True)
                               if e["kind"] == "tool_result" and e["call_id"] == "report-1"]
                    raw = run_resume.read_full_result_bytes(backend, rid, result["result"])
                    self.assertEqual(json.loads(raw), expected)
            self.doCleanups()

    def test_14f_reader_keeps_late_receipt_before_card_catches_up(self):
        import work_reporting as reports
        for mode in ("renew", "failed_projection", "still_behind", "concurrent", "changed_ack", "changed_mark"):
            with self.subTest(mode=mode):
                self.setup_case()
                self.stage = "timeout"
                self.run_steps(self.decision, self.report, self.end)
                self.stage = ""
                row = self.card()
                self.assertEqual(reports.state(row), "unknown")
                key = row["report"]["delivery"]["idempotency_key"]
                old = self.box.get(key)
                self.box.mark_accepted(key, message_id=802, random_id=telegram_outbox.stable_random_id(key))
                ack = self.box.get(key)
                observed, raced = [], []
                m = agent._runs()
                store, lookup = m.store_result, agent._TELETHON["linked_report"]

                def cut(rid, value, **kw):
                    if kw.get("call_id") == "report-1":
                        observed.append(json.loads(value))
                        raise Crash
                    return store(rid, value, **kw)

                def project_elsewhere(card, req, dispatch):
                    if req and not dispatch and not raced:
                        raced.append(reports.reconcile(agent.BASE, ack))
                        return old
                    return lookup(card, req, dispatch)

                def fail(*a, **kw):
                    raise OSError("projection unavailable")

                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(m, "store_result", cut)
                    if mode in ("failed_projection", "still_behind"):
                        patch.setattr(reports, "reconcile", fail)
                    if mode == "concurrent":
                        patch.setitem(agent._TELETHON, "linked_report", project_elsewhere)
                    with self.assertRaises(Crash):
                        self.window_steps(self.report, self.end, full=True)
                self.assertEqual(raced, [True] if mode == "concurrent" else [])
                expected = dict(state="accepted", receipt=ack["receipt"], revision=row["report"]["decision_revision"])
                self.assertEqual(observed, [expected])
                rid, calls, steps = self.rid, self.calls, self.steps
                work_loop.release(rid)
                backend = run_manager.RunManager(agent.BASE)
                self.patch.setattr(agent, "_RUN_MANAGER", backend)
                self.box = telegram_outbox.TelegramOutbox()
                self.patch.setattr(runner, "_DIRECT_OUTBOX", self.box)
                self.box.recover()
                backend.recover(run_ids=[rid])
                if mode in ("failed_projection", "still_behind"):
                    self.assertEqual(self.card(), row)
                if mode == "failed_projection":
                    asyncio.run(runner._direct_outbox_once())
                if mode != "still_behind":
                    self.assertEqual(reports.state(self.card()), "accepted")
                    got = self.window_steps(lambda: self.renewed("resume", report_required=True), self.end, full=True)
                    self.assertEqual(json.loads(got["later-resume"])["action"], "resume")
                    self.assertEqual(reports.state(self.card()), "owed")
                saved = self.card()
                self.steps, self.calls, self.rid = steps, calls, rid
                if mode == "changed_mark":
                    event, = [e for e in backend.iter_events(rid, strict=True) if e["kind"] == "linked_report_read"]
                    ledger = backend.path(rid) / "events.jsonl"
                    old_binding = event["binding"].encode()
                    ledger.write_bytes(ledger.read_bytes().replace(old_binding, b"0" * len(old_binding), 1))
                executed, attempts = [], []
                original = reports.execute

                def execute(*a, **kw):
                    executed.append(True)
                    return original(*a, **kw)

                def read(card, req, dispatch):
                    attempts.append(dispatch)
                    entry = lookup(card, req, dispatch)
                    if mode == "changed_ack":
                        return dict(entry, receipt=dict(entry["receipt"], message_id=803))
                    return entry

                self.patch.setattr(reports, "execute", execute)
                self.patch.setitem(agent._TELETHON, "linked_report", read)
                recovery = agent.resume_durable_run(rid)
                self.assertEqual(len(self.wire), 1)
                self.assertFalse(any(attempts))
                if mode.startswith("changed"):
                    self.assertEqual(backend.manifest(rid)["status"], "paused", recovery)
                    self.assertEqual(list(backend.outstanding_tools(rid)), ["report-1"])
                else:
                    self.assertEqual(backend.manifest(rid)["status"], "done", recovery)
                    result, = [e for e in backend.iter_events(rid, strict=True)
                               if e["kind"] == "tool_result" and e["call_id"] == "report-1"]
                    raw = run_resume.read_full_result_bytes(backend, rid, result["result"])
                    self.assertEqual(json.loads(raw), expected, raw)
                self.assertFalse(executed)
                self.assertEqual(saved, self.card())
            self.doCleanups()
