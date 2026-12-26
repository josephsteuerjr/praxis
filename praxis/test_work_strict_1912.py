"""Strict provider wire form through direct dispatch, durable resume and the actual Forge pump."""
import copy
import json
import os
import unittest
from unittest.mock import patch

import agent
import llm
import tool_offerings
import work_bridge as bridge
import work_lifecycle as work
import test_work_lifecycle_1612 as fx


class StrictWork(unittest.TestCase):
    def setUp(self):
        self.h = h = fx.Work("test_actual_worker_event_and_repair_return_once")
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.tools, self.reminder, self.agenda = copy.deepcopy(
            (agent.FORGE_TOOLS, agent.REMIND_SELF_TOOL, agent.MY_AGENDA_TOOL))
        session = next(t for t in self.tools if t["name"] == "coding_session")
        if "work" not in session["input_schema"]["properties"]:
            bridge.describe_pilot(self.tools, self.reminder, self.agenda)
        self.tools += [self.reminder, self.agenda]
        self.schema = {t["name"]: llm._openai_strict_schema(t["input_schema"]) for t in self.tools}

    def wire(self, tool, values):
        schema = self.schema[tool]
        raw = dict.fromkeys(schema["required"])
        raw.update(copy.deepcopy(values))
        if isinstance(raw.get("work"), dict):
            options = schema["properties"]["work"]["anyOf"]
            fields = next(opt["required"] for opt in options if opt.get("properties") and
                          raw["work"]["action"] in opt["properties"]["action"]["enum"])
            raw["work"] = dict.fromkeys(fields) | raw["work"]
        return raw

    def invoke(self, ctx, name, raw, call, *, resume=False, wrapper=False):
        original = copy.deepcopy(raw)
        block = dict(type="tool_use", name=name, id=call, input=raw)
        args = tool_offerings.dispatch_input(name, raw)
        if resume:
            block = bridge.direct_block(dict(blocks=[block]), call, name, args)
            self.assertIsNotNone(block)
        if wrapper:
            block = dict(block, name="call", input={"name": name, "args_json": json.dumps(args)})
        with fx.bound(ctx, name, args, call):
            execution = agent.current_tool_execution()
            execution.update(agent._tool_request_projection(block, self.tools, name, args))
            token = agent._TOOL_EXECUTION.set(execution)
            try:
                result = agent.TOOL_IMPL[name](**args)
            finally:
                agent._TOOL_EXECUTION.reset(token)
            self.assertEqual(original, raw)
            self.assertEqual(block["input"], execution["model_request"]["args"])
        return result

    def start_wire(self):
        return self.wire("coding_session", dict(self.h.start_args, priority="normal", scope="self",
                                                 max_active_workers=1))

    def test_strict_starts_preserve_independent_wire_and_replay(self):
        raw = self.start_wire()
        self.assertEqual(18, len(raw))
        self.assertIn("report_required", raw["work"])
        self.assertIsNone(raw["work"]["requirements"])
        self.assertNotIn("observation", raw["work"])
        out = self.invoke(self.h.ctx, "coding_session", raw, "start")
        self.assertIn(fx.ROOT, out)
        proof = work.task(self.h.base, fx.ROOT)["linked_work"]["origin"]
        self.assertEqual(proof["request_sha256"], work.digest({"tool": "coding_session", "args": raw}))
        self.assertIn(fx.ROOT, self.invoke(self.h.ctx, "coding_session", raw, "start", resume=True))
        self.assertEqual(1, self.h.row()["revision"])
        other = "code-33445566"
        second = dict(raw, goal="Ещё одно дело")
        with patch.object(fx.forge, "_id", return_value=other) as allocate:
            self.assertIn(other, self.invoke(self.h.ctx, "coding_session", second, "next"))
            self.assertIn(other, self.invoke(self.h.ctx, "coding_session", second, "next", resume=True))
            self.assertEqual(1, allocate.call_count)
        self.assertEqual(proof, work.task(self.h.base, fx.ROOT)["linked_work"]["origin"])
        self.assertEqual(work.digest({"tool": "coding_session", "args": second}),
                         work.task(self.h.base, other)["linked_work"]["origin"]["request_sha256"])
        self.assertEqual({fx.ROOT, other}, set(work.roots(self.h.base)))

    def test_first_form_with_authored_reason(self):
        raw = self.start_wire()
        raw["work"]["reason"] = "проверить пропуск"
        self.assertIn(fx.ROOT, self.invoke(self.h.ctx, "coding_session", raw, "first"))
        self.assertEqual(raw["work"]["reason"], self.h.row()["reason"])
        work._verified(work.task(self.h.base, fx.ROOT))

    def test_resumed_start_and_decision(self):
        self.assertIn(fx.ROOT, self.invoke(self.h.ctx, "coding_session", self.start_wire(), "a", resume=True))
        for i, action in enumerate(("defer", "resume"), start=1):
            choice = dict(action=action, revision=i, reason="основание", next_move="шаг")
            raw = self.wire("coding_session", dict(action="work", task_id=fx.ROOT, work=choice))
            out = self.invoke(self.h.owner, "coding_session", raw, action, resume=True)
            self.assertEqual(action, json.loads(out)["action"])
            self.assertEqual(action, work.last_decision(self.h.row())["action"])

    def test_wait_one_presentation_and_finish(self):
        self.h.start()
        event = self.h.worker()
        raw = self.wire("remind_self", dict(kind="wake", goal="проверить", after_forge_task=fx.ROOT,
                                            after_forge_agent=fx.WORKER))
        out = self.invoke(self.h.ctx, "remind_self", raw, "w")
        self.assertEqual("forge_event", json.loads(out)["route"])
        self.assertFalse(json.loads(out)["timer_created"])
        self.h.emit(event)
        self.h.pump()
        row = self.h.row()
        key, = row["results"]
        self.assertEqual(self.h.voices, [row["results"][key]["shown"]["run_id"]])
        finish = dict(action="finish", revision=row["revision"], reason="сверено", results=[key],
                      checks=[dict(key=key, detail="готово")])
        raw = self.wire("coding_session", dict(action="work", task_id=fx.ROOT, work=finish))
        done = self.invoke(self.h.owner, "coding_session", raw, "done")
        self.assertEqual("done", json.loads(done)["phase"])
        self.h.pump()
        self.assertEqual(1, len(self.h.voices))

    def test_strict_decision_without_optional_fields(self):
        self.h.start()
        choice = dict(action="block", revision=1, reason="основание", next_move="шаг")
        raw = self.wire("coding_session", dict(action="work", task_id=fx.ROOT, work=choice))
        self.assertEqual("block", json.loads(self.invoke(self.h.owner, "coding_session", raw, "b"))["action"])

    def test_direct_poll_and_resume_bind_exact_payload(self):
        for name, key in (("coding_agent", "agent_id"), ("coding_verify", "verification_id")):
            raw = self.wire(name, dict(action="poll", task_id=fx.ROOT, **{key:fx.WORKER}))
            args = tool_offerings.dispatch_input(name, raw)
            block = dict(type="tool_use", id="p", name=name, input=raw)
            call = fx.execution(self.h.ctx, name, args, "p")
            call.update(agent._tool_request_projection(block, self.tools, name, args))
            self.assertEqual(work.digest(call["model_request"]),
                             work._identity(call, self.h.ctx, name, args)["request_sha256"])
            self.assertIs(block, bridge.direct_block(dict(blocks=[block]), "p", name, args))
            self.assertIsNone(bridge.direct_block(dict(blocks=[block]), "p", name, dict(args, task_id="other")))
        review = dict(type="tool_use", id="r", name="coding_review", input=dict(action="status", note=None))
        self.assertIsNone(bridge.direct_block(dict(blocks=[review]), "r", "coding_review", dict(action="status")))

    def test_no_forged_args_unknown_fields_or_wrapper(self):
        raw = self.start_wire()
        self.assertIn("direct", self.invoke(self.h.ctx, "coding_session", raw, "wrapper", wrapper=True))
        for i, bad in enumerate((dict(action=None), dict(bounds=None), dict(revision=1),
                                 dict(other=None), dict(checks=[]), dict(results=["x"]))):
            changed = dict(raw, work=raw["work"] | bad)
            self.assertIn("[work]", self.invoke(self.h.ctx, "coding_session", changed, "bad"+str(i)))
        self.assertIsNone(self.h.row())
        self.assertFalse(list((self.h.memory / "work/linked/.pilot-start").rglob("intent.json")))
        args = tool_offerings.dispatch_input("coding_session", raw)
        call = fx.execution(self.h.ctx, "coding_session", args, "a")
        for changed in (dict(raw, scope="host"), dict(raw, max_active_workers=True),
                        dict(raw, work=raw["work"] | {"bounds":"other"})):
            call["model_request"] = dict(tool="coding_session", args=changed)
            with self.assertRaises(work.Conflict):
                work._identity(call, self.h.ctx, "coding_session", args)

    def test_context_exposes_direct_path_only_in_pilot(self):
        hint = agent._hands_contract_text()
        for word in ('work.action=accept', 'my_agenda', 'after_forge_agent', 'after_forge_task',
                     'coding_session', 'coding_agent', 'remind_self', 'next_move'):
            self.assertIn(word, hint)
        with patch.dict(os.environ, PRAXIS_LINKED_WORK=""):
            self.assertNotIn("work.action=accept", agent._hands_contract_text())
