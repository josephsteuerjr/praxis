"""One accepted task. No live tools, models, memory, or network."""
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import agent
import forge
import work_bridge
import work_return as ret
from core import events
import test_linked_pilot_1612 as pilot
import test_work_lifecycle_1612 as turns
from test_work_receipts_1612 import ROOT, WORKER, save


class Focus(unittest.TestCase):
    def setUp(self):
        h = self.h = turns.Work("test_actual_worker_event_and_repair_return_once")
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.start_args["work"]["next_move"] = "Сверить ошибки и выбрать первый тест"
        self.assertIn("linked-", h.start())
        h.root = h.tasks / ROOT

    def test_authored_step_and_reminder_both_survive(self):
        h = self.h
        accepted = h.row()["next_move"]
        event = h.worker()
        target = json.loads(h.wait())["target"]
        self.assertEqual(h.row()["next_move"], accepted)
        self.assertEqual(h.row()["waits"][target]["wait_goal"], "разобрать")
        h.emit(event)
        h.pump()
        h.pump()
        rid, = h.voices
        first = next(e for e in h.manager.iter_events(rid, strict=True) if e["kind"] == "model_input")
        ref = first["result"]
        raw = (ret._dir_state(h.manager, rid) / ref["path"]).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), ref["sha256"])
        text = ret._text(json.loads(raw)["messages"])
        bundle, _ = json.JSONDecoder().raw_decode(text.split(ret.MARK)[1])
        self.assertIn(accepted, text)
        self.assertEqual(bundle["author"]["next_move"], accepted)
        self.assertEqual(bundle["outcomes"][0]["wait_goal"], "разобрать")

    def test_pause_until_child_exit_is_proven(self):
        h = self.h
        _, target, event = pilot.Pilot._missing(self)
        h.choice("defer", resume_on=target)
        folder = h.root / "processes" / "proc-c0000000"
        save(folder/"request.json", dict(task_id=ROOT, id=folder.name, parent_unit_id=WORKER,
             command_custody="group-v1", status="running", created="T0"))
        save(folder/"result.json", dict(status="error", failure_phase="command-construction-or-later"))
        h.emit(event)
        h.pump()
        self.assertEqual([], h.voices)
        self.assertEqual(h.row()["phase"], "deferred")
        self.assertIn(target, h.row()["waits"])
        save(folder/"result.json", dict(status="done", finished="T1", code=0))
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        self.assertNotIn(target, h.row()["waits"])

    def test_child_writer_or_resume_blocks_loss(self):
        h = self.h
        _, _, event = pilot.Pilot._missing(self)
        folder = h.root / "agents" / "agent-11112222"
        save(folder/"request.json", dict(task_id=ROOT, id=folder.name, role="worker",
             parent_unit_id=WORKER, supervisor_pid=99999998, supervisor_started_at="T0"))
        save(folder/"result.json", dict(status="done", finished="T1"))
        save(folder/"resume.json", dict(status="pending"))
        self.assertIsNone(ret.confirmed_loss(h.base, event))
        (folder/"resume.json").unlink()
        with patch.object(ret, "_writer_free", side_effect=lambda path: path != folder):
            self.assertIsNone(ret.confirmed_loss(h.base, event))
        self.assertIsNotNone(ret.confirmed_loss(h.base, event))

    def test_missing_ancestor_does_not_hide_verdict_or_invent_ordinal(self):
        h = self.h
        pilot.Pilot._third_review(self)
        # Keep the new disposition and its verification intact.
        first = h.root / "reviews" / "review-0000000000000001" / "subject.json"
        first.unlink(missing_ok=True)
        text = pilot.Pilot._overview(self)
        line = next(s for s in text.splitlines() if "forge/"+ROOT in s)
        self.assertNotIn("третьей", line)
        self.assertNotIn("Версия отклонена", line)
        self.assertIn("Порядок", line)
        self.assertIn("review-0000000000000003 — отклонено", text)
        self.assertIn("verify-12345678 у review-0000000000000003 — завершена с пропусками", text)

    def _shown_poll(self):
        h = self.h
        event = h.worker()
        h.wait()
        h.emit(event)
        ctx = h.owner
        h.manager.create(ctx, "caller")
        h.manager.transition(ctx.run_id, "running")
        args = dict(action="poll", task_id=ROOT, agent_id=WORKER)
        with turns.bound(ctx, "coding_agent", args, "poll"):
            text = agent.tool_coding_agent(**args)
        self.assertIn("linked-result:", text)
        messages = [dict(role="tool", tool_call_id="poll", content=text)]

        def record(call):
            for kind, body in (("model_input", dict(messages=messages)), ("model_output", dict(text=call))):
                if kind == "model_output":
                    h.manager.append_event(ctx.run_id, "model_started", call_id=call)
                ref = h.manager.store_result(ctx.run_id, json.dumps(body), name=kind, event_kind=kind, call_id=call)
            return ref
        a = record("A")
        target = h.root/"agents"/WORKER/"result.json"
        original = Path.open
        def unavailable(p, *args, **kwargs):
            if p == target:
                raise PermissionError("offline")
            return original(p, *args, **kwargs)
        with patch.object(Path, "open", unavailable):
            work_bridge.status(h.base, ROOT, ctx, h.manager)
        key, = h.row()["results"]
        item = h.row()["results"][key]
        self.assertEqual(item["shown"]["call_id"], "A")
        self.assertFalse(item.get("settled"))
        return ctx, key, a, record

    def poll(self, *, decide=False, tamper=False):
        h = self.h
        ctx, key, a, record = self._shown_poll()
        if decide:
            h.choice("continue", results=[key])
            self.assertTrue(h.row()["results"][key]["decision"])
        record("B")
        if tamper:
            (ret._dir_state(h.manager, ctx.run_id)/a["path"]).write_text("{}")
        h.manager.transition(ctx.run_id, "done")
        h.pump()
        h.pump()
        item = h.row()["results"][key]
        self.assertEqual(item["shown"]["call_id"], "A")
        self.assertEqual(bool(item.get("settled")), not tamper)
        self.assertEqual(bool(events.undelivered(ret.KINDS)), tamper)
        self.assertEqual([], h.voices)

    def test_old_call_rechecked_after_new_response(self):
        self.poll()

    def test_already_decided_poll_still_settles(self):
        self.poll(decide=True)

    def test_later_response_does_not_replace_changed_original(self):
        self.poll(tamper=True)

    def _require_original(self, *, remove_input):
        h = self.h
        ctx, key, _, record = self._shown_poll()
        record("B")  # Repeats the marker, but may not replace the first presentation.
        _, request, output = ret._calls(h.manager, ctx.run_id)["A"]
        ref = (request if remove_input else output)["result"]
        path = ret._dir_state(h.manager, ctx.run_id) / ref["path"]
        original = path.read_bytes()
        if remove_input:
            path.unlink()
        else:
            path.write_bytes(b"{}")
        before = h.row()
        answer = h.choice("continue", results=[key])
        self.assertEqual(before, h.row(), "invalid presentation changed the card")
        self.assertIn("presentation", answer)
        self.assertTrue(events.undelivered(ret.KINDS))
        path.write_bytes(original)
        self.assertEqual(json.loads(h.choice("continue", results=[key]))["phase"], "active")
        h.manager.transition(ctx.run_id, "done")
        h.pump()
        h.pump()
        item = h.row()["results"][key]
        self.assertEqual("A", item["shown"]["call_id"])
        self.assertTrue(item["decision"])
        self.assertEqual(ctx.run_id, item["settled"])
        self.assertFalse(events.undelivered(ret.KINDS))
        self.assertEqual([], h.voices)

    def test_j02_changed_output_before_decision(self):
        self._require_original(remove_input=False)

    def test_j02_missing_input_before_decision(self):
        self._require_original(remove_input=True)

    def test_j02_finish_rechecks_even_a_settled_return(self):
        h = self.h
        event = h.worker()
        h.wait()
        h.emit(event)
        h.pump()
        key, = h.row()["results"]
        before = h.row()
        shown = before["results"][key]["shown"]
        rid = shown["run_id"]
        self.assertEqual(rid, before["results"][key]["settled"])
        _, _, output = ret._calls(h.manager, rid)[shown["call_id"]]
        path = ret._dir_state(h.manager, rid) / output["result"]["path"]
        original = path.read_bytes()
        path.write_bytes(b"{}")
        args = dict(results=[key], checks=[dict(key=key, detail="checked")])
        self.assertIn("presentation", h.choice("finish", **args))
        self.assertEqual(before, h.row())
        path.write_bytes(original)
        self.assertEqual("done", json.loads(h.choice("finish", **args))["phase"])
        self.assertEqual([rid], h.voices)

    def test_j09_stalled_worker_is_terminal_only_after_exit(self):
        h = self.h
        _, target, event = pilot.Pilot._missing(self)
        h.choice("defer", resume_on=target)
        child = h.root / "agents" / "agent-11112222"
        save(child/"request.json", dict(task_id=ROOT, id=child.name, role="worker",
             parent_unit_id=WORKER, supervisor_pid=99999998, supervisor_started_at="T0"))
        save(child/"result.json", dict(status="stalled", finished="T1"))
        h.emit(event)
        with patch.object(forge, "_writer_ended", side_effect=lambda path: path != child):
            h.pump()
        self.assertEqual("deferred", h.row()["phase"])
        with patch.object(ret, "_writer_free", side_effect=lambda path: path != child):
            h.pump()
        self.assertEqual("deferred", h.row()["phase"])
        save(child/"resume.json", dict(status="pending"))
        h.pump()
        self.assertIn(target, h.row()["waits"])
        self.assertEqual([], h.voices)
        (child/"resume.json").unlink()
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        self.assertNotIn(target, h.row()["waits"])
        item, = h.row()["results"].values()
        self.assertEqual(("loss", "failed"), (item["fact"]["kind"], item["fact"]["status"]))
        self.assertEqual("stalled", forge._unit_state(child)["status"])

    def test_j09_stalled_is_not_a_command_exit_receipt(self):
        h = self.h
        _, _, event = pilot.Pilot._missing(self)
        folder = h.root / "processes" / "proc-c0000000"
        save(folder/"request.json", dict(task_id=ROOT, id=folder.name, parent_unit_id=WORKER))
        save(folder/"result.json", dict(status="stalled", finished="T1"))
        self.assertIsNone(ret.confirmed_loss(h.base, event))
