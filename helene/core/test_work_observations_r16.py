"""Run inside the complete R16 test environment, without network."""
import copy
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import agent
import llm
import run_resume
import tool_offerings
import work_bridge as bridge
import work_lifecycle as work
import work_observations as obs
import work_receipts
import work_return as ret
import test_work_lifecycle_1612 as fx


class PersonalEvidence(unittest.TestCase):
    def setUp(self):
        self.h = h = fx.Work("test_actual_worker_event_and_repair_return_once")
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.path = h.source / "sample.py"
        self.path.write_bytes("name = 'Привет 🌱'\nvalue = 42\n".encode())
        self.sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.rule = dict(kind="research", sources=[dict(path="sample.py", sha256=self.sha)])
        self.tools = copy.deepcopy(agent.FORGE_TOOLS + [x for x in agent.WORKSHOP_TOOLS if x.get("name") == "fs_read"])
        session = next(x for x in self.tools if x["name"] == "coding_session")
        if "work" not in session["input_schema"]["properties"]:
            bridge.describe_pilot(self.tools, copy.deepcopy(agent.REMIND_SELF_TOOL),
                                  copy.deepcopy(agent.MY_AGENDA_TOOL))
        self.strict = llm._openai_strict_schema(session["input_schema"])
        self.messages = []
        self.n = 0

    def setup_card(self, rules=None, legacy=False, stalled=True):
        h = self.h
        if not legacy:
            h.start_args["work"]["requirements"] = copy.deepcopy(rules or [self.rule])
            h.start_args["success_criteria"] = [f"check {i}" for i in
                                                range(len(h.start_args["work"]["requirements"]))]
        self.assertIn(fx.ROOT, h.start())
        ev = h.worker()
        if stalled:
            directory = h.tasks / fx.ROOT / "agents" / fx.WORKER
            result = json.loads((directory / "result.json").read_bytes())
            sha = fx.save(directory / "result.json", dict(result, status="stalled", complete=False))
            checkpoint = json.loads((directory / "checkpoint.json").read_bytes())
            fx.save(directory / "checkpoint.json", dict(checkpoint, result_sha256=sha))
            ev["payload"].update(status="failed", forge_status="stalled", result_sha256=sha)
        self.assertTrue(work_receipts.resolve(h.base, ev)["verified"])
        h.wait()
        h.emit(ev)
        h.pump()
        self.worker, = h.row()["results"]
        self.assertEqual(len(h.voices), 1)
        self.ctx = h.owner
        h.manager.create(self.ctx, "personal evidence")
        h.manager.transition(self.ctx.run_id, "running")

    def raw(self, choice):
        outer = dict.fromkeys(self.strict["required"])
        fields = self.strict["properties"]["work"]["anyOf"][0]["required"]
        outer.update(action="work", task_id=fx.ROOT, work=dict.fromkeys(fields) | choice)
        return outer

    def start_call(self, choice, cid, wrapper=False, tools=None):
        h = self.h
        self.n += 1
        mid = f"model-{self.n}"
        raw = self.raw(choice)
        args = tool_offerings.dispatch_input("coding_session", raw)
        block = dict(type="tool_use", id=cid, name="coding_session", input=raw)
        if wrapper:
            block.update(name="call", input=dict(name="coding_session", args_json=json.dumps(args)))
        for kind, body in (("model_input", dict(system="test", messages=self.messages, tools=tools or self.tools)),
                           ("model_output", dict(text="", stop_reason="tool_use", blocks=[block]))):
            if kind == "model_output":
                h.manager.append_event(self.ctx.run_id, "model_started", call_id=mid)
            h.manager.store_result(self.ctx.run_id, json.dumps(body, ensure_ascii=False),
                                   event_kind=kind, call_id=mid, name=kind.replace("_", "-"),
                                   media_type="application/json; charset=utf-8")
        h.manager.start_tool(self.ctx.run_id, cid, "coding_session", args, side_effect=True)
        execution = fx.execution(self.ctx, "coding_session", args, cid)
        execution.update(agent._tool_request_projection(block, self.tools, "coding_session", args))
        return execution, args["work"]

    def invoke(self, choice, cid, *, wrapper=False, tools=None, outcome="ok", store=True):
        execution, original = self.start_call(choice, cid, wrapper=wrapper, tools=tools)
        value = bridge.decide(self.h.base, fx.ROOT, execution, self.ctx, original, self.h.manager)
        if store:
            self.ref = self.h.manager.store_result(self.ctx.run_id, value, call_id=cid,
                name="coding_session", idempotent=True,
                metadata=dict(schema=run_resume.TOOL_RESULT_METADATA_SCHEMA, outcome=outcome, outbound=[]))
            self.messages.append(dict(role="user", content=[
                dict(type="tool_result", tool_use_id=cid, content=agent._result_for_model(self.ref))]))
        return json.loads(value)

    def read(self, cid="read", i=1, **change):
        spec = dict(criterion=i, path="sample.py", offset=0, limit=500)
        spec.update(change)
        return self.invoke(dict(action="observe", revision=self.h.row()["revision"],
                                observation=spec), cid)

    def finish(self, keys, *, call="finish", results=None, also=None):
        checks = [dict(key=k, detail="Проверила значение в исходнике", also=also) for k in keys]
        return self.invoke(dict(action="finish", revision=self.h.row()["revision"], reason="сверено",
                                results=[self.worker] if results is None else results, checks=checks), call)

    def test_raw_page_without_result_ref_does_not_prove_delivery(self):
        self.setup_card()
        page = self.read()
        block = self.messages[-1]["content"][0]
        body, marker = block["content"].split("\n", 1)
        self.assertTrue(marker.startswith("[ResultRef run="))
        block["content"] = body
        with self.assertRaisesRegex(work.Conflict, "exact successful reading"):
            self.finish([page["key"]])

    def test_changed_result_ref_fails_closed(self):
        self.setup_card()
        page = self.read()
        block = self.messages[-1]["content"][0]
        block["content"] = block["content"].replace("id=result-", "id=other-")
        with self.assertRaisesRegex(work.Conflict, "exact successful reading"):
            self.finish([page["key"]])

    def test_fs_read_without_task_grant_is_not_sufficient(self):
        self.setup_card()
        next(x for x in self.tools if x["name"] == "fs_read")["input_schema"]["properties"].pop("task_id")
        with self.assertRaisesRegex(work.Conflict, "fs_read"):
            self.read()

    def test_truncated_page_cannot_prove_a_criterion(self):
        self.path.write_bytes(b'"' * 1000)
        self.rule["sources"][0]["sha256"] = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.setup_card()
        page = self.read(limit=1000)
        self.assertTrue(self.ref["inline"]["truncated"])
        with self.assertRaisesRegex(work.Conflict, "preview is incomplete"):
            self.finish([page["key"]])

    def test_strict_read_crash_reopen_and_finish_once(self):
        self.setup_card()
        before = self.h.row()
        page = self.read()
        self.assertEqual(page["text"], self.path.read_text(encoding="utf-8"))
        self.assertEqual(self.h.row(), before)
        self.assertFalse(work_receipts.Outcome.read(before["results"][self.worker]["fact"]).can_prove_criterion)
        self.h.manager = fx.run_manager.RunManager(self.h.base)
        receipt = self.finish([page["key"]])
        self.assertEqual(receipt["phase"], "done")
        row = self.h.row()
        entry = row["history"][-1]
        self.assertEqual(row["results"][self.worker]["fact"]["forge_status"], "stalled")
        self.assertEqual(entry["personal_proofs"][0]["result"]["call_id"], "read")
        self.assertTrue(obs.recheck(self.h.base, row, self.h.manager, entry))
        original = next(e["args"] for e in self.h.manager.iter_events(self.ctx.run_id, strict=True)
                        if e["kind"] == "tool_started" and e["call_id"] == "finish")
        execution = fx.execution(self.ctx, "coding_session", original, "finish")
        execution["model_request"]["args"] = self.raw(original["work"])
        repeated = bridge.decide(self.h.base, fx.ROOT, execution, self.ctx,
                                 original["work"], self.h.manager)
        self.assertEqual(receipt, json.loads(repeated))
        self.assertEqual(row, self.h.row())
        self.h.pump()
        self.assertEqual(1, len(self.h.voices))
        self.path.write_bytes(b"changed")
        with self.assertRaises(work.Conflict):
            obs.recheck(self.h.base, row, self.h.manager, entry)

    def test_block_consumed_result_legacy_requires_binding_and_new_read(self):
        self.setup_card(legacy=True)
        self.h.choice("block", results=[self.worker], call="block")
        with self.assertRaises(work.Conflict):
            self.read()
        row = self.h.row()
        rev = obs.bind_legacy(self.h.base, fx.ROOT, start_seal=row["start_seal"],
                              revision=row["revision"], rules=[self.rule], reason="owner confirmed research")
        self.assertEqual(self.h.row()["author_phase"], "blocked")
        self.h.choice("resume", call="resume", revision=rev)
        with self.assertRaises(work.Conflict):
            self.finish(["personal:" + "a"*64], results=[], call="old")
        page = self.read("new-read")
        self.assertEqual(self.finish([page["key"]], results=[])["phase"], "done")
        self.assertEqual(self.h.row()["results"][self.worker]["decision"],
                         row["results"][self.worker]["decision"])
        self.h.pump()
        self.assertEqual(1, len(self.h.voices))

    def test_file_tamper_after_read(self):
        self.setup_card()
        page = self.read()
        self.path.write_bytes(b"x = 42\n")
        with self.assertRaisesRegex(work.Conflict, "source revision changed"):
            self.finish([page["key"]])
        self.assertEqual(self.h.row()["author_phase"], "active")

    def test_result_body_tamper_after_read(self):
        self.setup_card()
        page = self.read()
        where = ret._dir_state(self.h.manager, self.ctx.run_id)
        (where / self.ref["path"]).write_text("{}", encoding="utf-8")
        with self.assertRaises(work.Conflict):
            self.finish([page["key"]])

    def test_reject_foreign_run_and_text_only(self):
        self.setup_card()
        page = self.read()
        original = copy.deepcopy(self.messages)
        self.messages = [dict(role="assistant", content=json.dumps(page))]
        with self.assertRaisesRegex(work.Conflict, "exact successful reading"):
            self.finish([page["key"]], call="text")
        self.messages = original
        self.ctx = fx.turn(None)
        self.h.manager.create(self.ctx, "different")
        self.h.manager.transition(self.ctx.run_id, "running")
        with self.assertRaisesRegex(work.Conflict, "unknown personal key"):
            self.finish([page["key"]], call="foreign")

    def test_foreign_task_and_stale_card(self):
        self.setup_card()
        page = self.read()
        with self.assertRaises(work.Conflict):
            obs.observe(self.h.base, "code-12345679", {}, self.ctx, {}, self.h.manager)
        self.h.choice("continue", call="change")
        with self.assertRaisesRegex(work.Conflict, "stale observation"):
            self.finish([page["key"]])

    def test_unavailable_page_failed_metadata_and_missing_result(self):
        self.setup_card()
        for n, change in enumerate((dict(path="../x"), dict(offset=99999), dict(criterion=True),
                                    dict(offset=False), dict(limit=0), dict(extra=None))):
            with self.assertRaises(work.Conflict):
                self.read(f"bad-{n}", **change)
        choice = dict(action="observe", revision=self.h.row()["revision"],
                      observation=dict(criterion=1, path="sample.py", offset=0, limit=10))
        bad = self.invoke(choice, "failed-read", outcome="failed")
        with self.assertRaisesRegex(work.Conflict, "reading failed"):
            self.finish([bad["key"]], call="fail")
        uncommitted = self.invoke(choice, "no-result", store=False)
        with self.assertRaisesRegex(work.Conflict, "no completed"):
            self.finish([uncommitted["key"]], call="uncommitted")

    def test_mixed_criteria_and_duplicates(self):
        self.setup_card([self.rule, self.rule])
        a = self.read("read1", 1)
        b = self.read("read2", 2)
        with self.assertRaisesRegex(work.Conflict, "one evidence"):
            self.finish([a["key"]], call="missing")
        with self.assertRaisesRegex(work.Conflict, "duplicate"):
            self.finish([a["key"], a["key"]], call="duplicate")
        with self.assertRaisesRegex(work.Conflict, "another criterion"):
            self.finish([b["key"], a["key"]], call="swap")
        with self.assertRaisesRegex(work.Conflict, "duplicate"):
            self.finish([a["key"], b["key"]], call="also", also=[a["key"]])
        self.assertEqual(self.finish([a["key"], b["key"]])["phase"], "done")

    def test_no_forged_proof_for_review_or_verify(self):
        for kind in ("review", "verify"):
            with self.subTest(kind=kind):
                with self.assertRaises(work.Conflict):
                    obs.require_kind(dict(kind=kind), dict(kind="worker"), 1)
        self.setup_card([self.rule, dict(kind="review", sources=None)])
        page = self.read()
        with self.assertRaisesRegex(work.Conflict, "does not authorize"):
            self.finish([page["key"], page["key"]])
        with self.assertRaisesRegex(work.Conflict, "requires review"):
            self.read("as-review", 2)
        with self.assertRaisesRegex(work.Conflict, "failed evidence"):
            self.finish([self.worker, self.worker], call="stalled")

    def test_reject_wrapper_missing_offer_wrong_sources_and_stale_worker(self):
        self.setup_card()
        choice = dict(action="observe", revision=self.h.row()["revision"],
                      observation=dict(criterion=1, path="sample.py", offset=0, limit=8))
        with self.assertRaisesRegex(work.Conflict, "direct"):
            self.invoke(choice, "wrapper", wrapper=True)
        tools = [t for t in self.tools if t.get("name") != "fs_read"]
        with self.assertRaisesRegex(work.Conflict, "fs_read"):
            self.invoke(choice, "not-offered", tools=tools)
        page = self.read("valid")
        self.h.worker(revision="b")
        with self.assertRaisesRegex(work.Conflict, "version changed"):
            self.finish([page["key"]])

    def test_all_approved_sources_needed_and_rollback_on_write_error(self):
        other = self.h.source / "other.py"
        other.write_bytes(b"x = 2\n")
        rule = copy.deepcopy(self.rule)
        rule["sources"].append(dict(path="other.py", sha256=hashlib.sha256(other.read_bytes()).hexdigest()))
        self.setup_card([rule])
        a = self.read()
        with self.assertRaisesRegex(work.Conflict, "missing personal readings"):
            self.finish([a["key"]], call="incomplete")
        b = self.read("read-other", path="other.py")
        before = self.h.row()
        with patch.object(work, "_save", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.finish([a["key"]], call="disk", also=[b["key"]])
        self.assertEqual(before, self.h.row())
        self.assertEqual(self.finish([a["key"]], call="fresh", also=[b["key"]])["phase"], "done")

    def test_disabled_pilot_and_untyped_contract(self):
        self.setup_card(legacy=True, stalled=False)
        with patch.dict(os.environ, PRAXIS_LINKED_WORK=""):
            with self.assertRaisesRegex(work.Conflict, "off"):
                self.read("disabled")
        with self.assertRaisesRegex(work.Conflict, "no research policy"):
            self.read("untyped")
        self.assertEqual(self.finish([self.worker])["phase"], "done")


if __name__ == "__main__":
    unittest.main()
