"""Offline review exercise; no provider, supervisor, live installation or network."""
from __future__ import annotations

import contextlib
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import forge_runtime as runtime
import forge_wire
import forge_review_windows as w
import forge_review_chain as chain
import forge_outcome as outcome


def _policy(limit=1_000_000, reserve=2048):
    return dict(method="openai-utf8-upper-v1", model="fixture", certificate="synthetic-byte-tokenizer-v1",
                endpoint_sha256=w.sha(b"fixture"), route_limit=limit, limit=min(limit, 872_000),
                reserve=reserve, fixed=32, per_message=8, per_tool=12, extra_bytes=256)


def _llm():
    # The transport conversion is deliberately a double in this standalone exercise.
    return SimpleNamespace(messages_to_openai=lambda messages: json.loads(json.dumps(messages)),
                           tools_to_openai=lambda tools: tools, system_text=lambda text: text)


def _tools(*items):
    blocks = [dict(type="tool_use", id=f"c-{i}", name=name, input=args)
              for i, (name, args) in enumerate(items)]
    return dict(text="", stop_reason="tool_use", blocks=blocks,
                assistant=dict(role="assistant", content=blocks))


def read(path, offset=0, limit=1_000_000, side="candidate"):
    return "review_source", dict(action="read", side=side, path=path, offset=offset, limit=limit)


def note(memo="Cross-check complete", findings=None, questions=None, answers=None):
    return "review_note", dict(memo=memo, findings=findings or [],
                               questions=questions or [], answers=answers or [])


def index(offset=0, limit=32):
    return "review_source", dict(action="index", offset=offset, limit=limit)


def question(name, *paths):
    return dict(question=name, paths=list(paths))


def answer(name, *quotes):
    return dict(question=name, reason="Checked the cited text." if quotes else "",
                citations=[dict(path=k, quote=text) for k, text in quotes])


def _final(report):
    text = json.dumps(report, ensure_ascii=False)
    blocks = [dict(type="text", text=text)]
    return dict(text=text, stop_reason="end_turn", blocks=blocks,
                assistant=dict(role="assistant", content=blocks))


class _Usage:
    @staticmethod
    def _lock(directory):
        return contextlib.nullcontext()

    @staticmethod
    def rows(directory):
        return [json.loads(row) for row in (directory / "usage-ledger.jsonl").read_bytes().splitlines()]

    @staticmethod
    def record(directory, **fields):
        row = dict(schema=1, task_id=directory.name, **fields)
        row["event_id"] = w.sha(w.dump(row).encode())
        with (directory / "usage-ledger.jsonl").open("ab") as file:
            file.write(w.dump(row).encode() + b"\n")
        return row


class _Worker:
    WorkerRouteChanged = ValueError

    def __init__(self, llm, answers):
        self.llm = llm
        self.answers = iter(answers)
        self.calls = []
        self.allowed = True
        self.route = "a" * 64

    def _control(self, path):
        if not self.allowed:
            raise InterruptedError("pause or cancellation")

    def _route_identity(self, request):
        return self.route

    def _model_response(self, answer):
        return answer

    def _chat_with_transport_retry(self, request, *, request_path, system, messages, tools,
                                   logical_iteration, call_options, journal):
        state = journal.state
        p = state["review_policy"]
        original = dict(system=system, messages=messages, tools=tools, policy=p, task=request["task_id"],
                        unit=request["id"], generation=state["generation"], iteration=logical_iteration,
                        attempt=0, route=state["route_identity"])
        ref = journal.payload(json.dumps(original, ensure_ascii=False))
        journal.save("model_in_flight", "model", model_attempt=0, review_input_ref=ref,
                     provider_binding=dict(framework="openai", model=p["model"]))
        journal.event("model_start", summary=False, attempt=0, review_input_ref=ref)
        _Usage.record(request_path.parents[2], unit_id=request["id"], generation=state["generation"],
                      call_id=f"{logical_iteration}:model", kind="model_start", attempt=0)
        kw = forge_wire._body(self.llm, p, system, messages, tools)
        kw["max_tokens"] = call_options["max_tokens"]
        facts = forge_wire._verify(self.llm, p, kw, original)
        wire = dict(facts, request_ref=journal.payload(forge_wire._json(kw)))
        journal.save("model_in_flight", "model", review_wire=wire)
        self.calls.append((logical_iteration, facts["input_bound"]))
        answer = next(self.answers)
        if isinstance(answer, BaseException):
            raise answer
        return dict(answer, model=p["model"], framework="openai", usage={"in": 30, "cache_read": 20, "out": 10},
                    provider_observation=dict(served_model=p["model"], review_wire=wire))


def _start(journal, request, subject, p):
    initial = dict(next_boundary="model_ready", iteration=0, max_iters=1000, tools=w.TOOLS,
                   adapter_id="forge_review_worker.ReviewAdapter", route_identity="a" * 64,
                   call_options={"max_tokens": p["reserve"]}, trace=[], pending={}, reply="", model="",
                   stopped_himself=False, **w.initial(request, subject, p))
    return journal.start(request, initial)


def _publish(journal, request):
    s = journal.state
    result = dict(task_id=request["task_id"], agent_id=request["id"], role="reviewer", finished="T1",
                  status="done", self_review=True, subject_sha256=request["self_review"]["subject_sha256"],
                  generation=s["generation"], complete=True, stop_reason="end_turn", model=s["model"],
                  result=s["reply"], **w.stamp(s))
    digest = w.sha(runtime._json_bytes(result))
    journal.save("finalize", "publishing", prepared_result_sha256=digest)
    runtime.atomic_json(journal.directory / "result.json", result)
    journal.event("result_published", status="done")
    journal.save("settled", "finished", result_sha256=digest)
    return result, digest


def clear_fixture(where, report):
    """Create test-only positive input, including a real lowering when run on the full R16 stand."""
    import llm
    request = json.loads((where / "request.json").read_bytes())
    subject = json.loads((Path(request["root"]) / "subject.json").read_bytes())
    report = dict(report, findings=[])
    reads = [read(path, side=side) for side, path, row in w.entries(subject) if row["exists"]]
    worker = _Worker(llm, [_tools(*reads), _tools(note()), _final(report)])
    p = _policy()
    with tempfile.TemporaryDirectory() as tmp:
        unit = Path(tmp) / request["task_id"] / "agents" / request["id"]
        journal = runtime.Journal(unit)
        try:
            _start(journal, request, subject, p)
            with patch.dict(sys.modules, {"forge_usage": _Usage}), patch.object(forge_wire, "policy", return_value=p):
                w.run(journal, unit / "request.json", request, worker, subject)
            result, digest = _publish(journal, request)
        finally:
            journal.close()
        for name in ("checkpoint.json", "events.jsonl", "result.json"):
            shutil.copyfile(unit / name, where / name)
        shutil.copytree(unit / "payloads", where / "payloads", dirs_exist_ok=True)
        ledger = where.parents[1] / "usage-ledger.jsonl"
        prior = ledger.read_bytes().splitlines() if ledger.exists() else []
        other = [r for r in prior if json.loads(r)["unit_id"] != request["id"]]
        ledger.write_bytes(b"".join(row + b"\n" for row in other)
                           + (unit.parents[1] / "usage-ledger.jsonl").read_bytes())
    return report, digest


class Crash(BaseException):
    pass


class Windows(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / "code-11111111" / "reviews" / "review-1111111111111111"
        self.unit = base / "code-22222222" / "agents" / "agent-11111111"
        self.unit.mkdir(parents=True)
        (self.root / "candidate").mkdir(parents=True)
        self.llm = _llm()
        self.enterContext(patch.dict(sys.modules, {"llm": self.llm, "forge_usage": _Usage}))
        self.p = _policy()
        self.enterContext(patch.object(forge_wire, "policy", side_effect=lambda *a: self.p))
        self.freeze({"a": "x", "b": "λ😀\n"})
        self.enterContext(patch.dict(sys.modules, {"forge_review": SimpleNamespace(
            validate_snapshot=lambda path, sha: self.subject)}))

    def freeze(self, files):
        manifest = {}
        for name, text in files.items():
            path = self.root / "candidate" / name
            data = text.encode() if isinstance(text, str) else text
            path.write_bytes(data)
            manifest[name] = dict(sha256=w.sha(data), size=len(data),
                                  mode=path.stat().st_mode & 0o777, exists=True)
        self.subject = dict(task_id=self.root.parents[1].name, id=self.root.name, schema=1,
                            scope="selected paths", manifests={"candidate": manifest}, criteria="Review all")
        runtime.atomic_json(self.root / "subject.json", self.subject)
        self.expected = w.sha((self.root / "subject.json").read_bytes())
        self.request = dict(role="reviewer", id=self.unit.name, task_id=self.unit.parents[1].name,
                            root=str(self.root), self_review=dict(schema=1, root=str(self.root),
                                                                 subject_sha256=self.expected))
        self.report = dict(subject_sha256=self.expected, verdict="clear", findings=[],
                           summary="Reviewed the entire frozen source and all links.",
                           coverage=sorted("candidate/" + name for name in files))
        runtime.atomic_json(self.unit / "request.json", self.request)

    def drive(self, worker, *, before=None, publish=True):
        journal = runtime.Journal(self.unit)
        try:
            _start(journal, self.request, self.subject, self.p)
            if before:
                before(journal)
            w.run(journal, self.unit / "request.json", self.request, worker, self.subject)
            if publish:
                return _publish(journal, self.request)
            return journal.state
        finally:
            journal.close()

    def authorize(self):
        info = runtime.continuation_info(self.unit)
        self.assertTrue(info["safe"], info)
        runtime.atomic_json(self.unit / "resume.json", dict(authorized=True, old_writer_ended=True,
                            task_control_permits=True, generation=info["generation"],
                            checkpoint_sha256=info["checkpoint_sha256"]))

    def judge(self, result, digest):
        return outcome.critic_report(self.unit.name, "done", digest, result, self.expected,
            set(self.report["coverage"]),
            lambda: chain.proof(self.unit, self.subject, self.request, result, digest, raw=Path.read_bytes))

    def worker(self, *answers):
        return _Worker(self.llm, answers or (
            _tools(read("a"), read("b")), _tools(note()), _final(self.report)))

    def test_complete_replay_and_mutations(self):
        result, digest = self.drive(self.worker())
        self.assertEqual(self.judge(result, digest)["verdict"], "clear")
        cp = self.unit / "checkpoint.json"
        state = json.loads(cp.read_bytes())
        for field, value in (("generation", "f" * 32), ("route_identity", "b" * 64),
                             ("review_policy", dict(self.p, certificate="other")),
                             ("review_steps", state["review_steps"][1:]),
                             ("review_steps", [*state["review_steps"], state["review_steps"][0]])):
            runtime.atomic_json(cp, dict(state, **{field: value}))
            self.assertNotEqual(self.judge(result, digest)["verdict"], "clear", field)
        runtime.atomic_json(cp, state)
        for ref in (state["review_steps"][1]["input"], state["review_steps"][1]["output"],
                    state["trace"][0]["output_ref"], state["review_wire"]["request_ref"]):
            path = runtime._payload_path(self.unit, ref["sha256"])
            data = path.read_bytes()
            path.write_bytes(data + b"!")
            self.assertNotEqual(self.judge(result, digest)["verdict"], "clear")
            path.write_bytes(data)
        (self.root / "candidate/a").write_bytes(b"y")
        self.assertNotEqual(self.judge(result, digest)["verdict"], "clear")

    def test_large_escaped_unicode_across_windows_and_early_finding(self):
        # Synthetic tokens: one token per UTF-8 byte; the source alone exceeds one million.
        text = ('\x01"λ😀\\\n' * 110_000) + "END"
        self.assertGreater(len(text.encode()), 1_000_000)
        self.freeze({"a": text, "z": "def far(): pass"})
        self.p = _policy(36_000, 4096)
        finding = {"path": "candidate/a", "reason": "first-window issue must survive"}
        q = "Does z call the earlier function?"
        seen = []

        def answers():
            yield _tools(read("a"), read("z"))
            while True:
                cp = json.loads((self.unit / "checkpoint.json").read_bytes())
                batch = [json.loads(b["content"]) for b in cp["messages"][-1]["content"]]
                pages = [p for p in batch if p.get("path") == "a"]
                if not pages:
                    break
                page = pages[0]
                seen.append(page["text"])
                self.assertLessEqual(len(cp["messages"]), 3)
                args = note(memo=f"cursor {page['next_offset']}",
                            findings=[finding] if len(seen) == 1 else [],
                            questions=[question(q, "candidate/z")] if len(seen) == 1 else [],
                            answers=[answer(q, ("candidate/z", "def far(): pass"))] if len(seen) == 2 else [])
                if page["next_offset"] is None:
                    yield _tools(args)
                elif len(seen) == 1:
                    yield _tools(args, read("a", page["next_offset"]), read("z"))
                else:
                    yield _tools(args, read("a", page["next_offset"]))
            yield _final(self.report)

        worker = _Worker(self.llm, answers())
        result, digest = self.drive(worker)
        self.assertEqual("".join(seen), text)
        self.assertLess(len(seen[0]), 8000)
        self.assertGreater(sum(bound for _, bound in worker.calls), 1_000_000)
        self.assertTrue(all(bound + self.p["reserve"] <= self.p["limit"] for _, bound in worker.calls))
        self.assertEqual(result["review_findings"], [finding])
        self.assertFalse(result["review_questions"])
        self.assertEqual(self.judge(result, digest)["verdict"], "findings")

    def test_gap_and_unread_file(self):
        result, digest = self.drive(self.worker(_tools(read("b", 1)), _tools(note()), _final(self.report)))
        self.assertEqual(self.judge(result, digest)["verdict"], "insufficient")

    def test_open_question_blocks_clear(self):
        result, digest = self.drive(self.worker(_tools(read("a"), read("b")),
                                                _tools(note(questions=[question("unresolved", "candidate/a")])),
                                                _final(self.report)))
        self.assertEqual(self.judge(result, digest)["verdict"], "insufficient")

    def test_unassessed_batch(self):
        result, digest = self.drive(self.worker(_tools(read("a"), read("b")), _final(self.report)))
        self.assertEqual(self.judge(result, digest)["verdict"], "insufficient")

    def test_contradictory_final_report(self):
        bad = dict(self.report, findings=[dict(path="candidate/a", reason="still open")])
        result, digest = self.drive(self.worker(_tools(read("a"), read("b")), _tools(note()), _final(bad)))
        self.assertEqual(self.judge(result, digest)["verdict"], "findings")

    def test_before_and_after_atomic_boundary(self):
        worker = self.worker()
        def intercept(journal):
            save = journal.save
            def crash(boundary, phase, **fields):
                if boundary == "model_ready" and len(fields.get("review_steps", [])) == 1:
                    raise Crash()
                return save(boundary, phase, **fields)
            journal.save = crash
        with self.assertRaises(Crash):
            self.drive(worker, before=intercept)
        cp = json.loads((self.unit / "checkpoint.json").read_bytes())
        self.assertEqual(cp["next_boundary"], "model_received")
        self.assertFalse(cp["review_book"]["reads"])
        self.authorize()
        def intercept_after(journal):
            save = journal.save
            def crash(boundary, phase, **fields):
                save(boundary, phase, **fields)
                if boundary == "model_ready" and len(fields.get("review_steps", [])) == 2:
                    raise Crash()
            journal.save = crash
        with self.assertRaises(Crash):
            self.drive(worker, before=intercept_after)
        cp = json.loads((self.unit / "checkpoint.json").read_bytes())
        self.assertEqual(cp["next_boundary"], "model_ready")
        self.assertTrue(cp["review_book"]["reads"]["candidate/a"]["complete"])
        self.authorize()
        result, digest = self.drive(worker)
        self.assertEqual([n for n, _ in worker.calls], [1, 2, 3])
        self.assertEqual(self.judge(result, digest)["verdict"], "clear")

    def test_dispatch_then_lost_response_is_not_credit(self):
        worker = self.worker(_tools(read("a"), read("b")), Crash())
        with self.assertRaises(Crash):
            self.drive(worker)
        cp = json.loads((self.unit / "checkpoint.json").read_bytes())
        self.assertFalse(cp["review_book"]["reads"])
        self.assertFalse(runtime.continuation_info(self.unit)["safe"])
        self.assertFalse((self.unit / "review-reads.json").exists())

    def test_pause_then_changed_policy_is_not_resumed(self):
        worker = self.worker()
        worker.allowed = False
        with self.assertRaises(InterruptedError):
            self.drive(worker)
        self.assertFalse(worker.calls)
        self.authorize()
        worker.allowed = True
        self.p = dict(self.p, certificate="another")
        with self.assertRaises(runtime.ContinuationRefused):
            self.drive(worker)
        self.assertTrue((self.unit / "resume.json").exists())

    def test_cancel_after_answer_before_dispatch(self):
        worker = self.worker()
        def cancel(journal):
            save = journal.save
            def stop(boundary, phase, **fields):
                save(boundary, phase, **fields)
                if boundary == "model_received":
                    worker.allowed = False
            journal.save = stop
        with self.assertRaises(InterruptedError):
            self.drive(worker, before=cancel)
        self.assertEqual(len(worker.calls), 1)
        self.assertFalse(json.loads((self.unit / "checkpoint.json").read_bytes())["trace"])
        self.authorize()
        (self.unit / "stop-request.json").touch()
        with self.assertRaises(runtime.ContinuationRefused):
            self.drive(worker)

    def test_route_changed(self):
        worker = self.worker()
        worker.route = "b" * 64
        with self.assertRaises(ValueError):
            self.drive(worker)
        self.assertFalse(worker.calls)

    def start_batch(self, *calls):
        view = w.initial(self.request, self.subject, self.p)
        self.source = w.Source(self.root, self.subject, self.expected)
        self.book, self.messages = view["review_book"], view["messages"]
        self.send(*calls)

    def send(self, *calls):
        self.book, self.messages, _ = w.transition(
            self.subject, self.book, self.messages, _tools(*calls), self.source, cap=8000)
        return self.book

    def reject(self, *calls):
        prior = deepcopy(self.book)
        original = deepcopy(self.messages[1:3])
        self.send(*calls)
        self.assertIn("protocol_error", self.book)
        self.assertEqual(self.book["no_progress"], prior["no_progress"] + 1)
        for key in ("reads", "index_ranges", "answers", "questions", "findings", "memo", "awaiting_note"):
            self.assertEqual(self.book[key], prior[key], key)
        if prior["awaiting_note"]:
            self.assertEqual(self.messages[1:3], original)
            self.assertEqual(len(self.messages), 5)
        self.assertEqual(len(list(w.trace_pairs(self.messages))), len(calls))
        for block in self.messages[-1]["content"]:
            self.assertTrue(json.loads(block["content"])["not_executed"])

    def test_complete_inventory_has_fixed_answer_and_no_file_credit(self):
        self.start_batch(read("a"))
        self.send(note(questions=[question(w.INDEX)]), index())
        self.reject(note(answers=[dict(answer(w.INDEX), reason="the code is correct")]))
        self.reject(note(answers=[dict(question=w.INDEX, reason="only candidate/a")]))
        book = self.send(note(answers=[answer(w.INDEX)]))
        entry, = book["answers"]
        self.assertEqual(entry["evidence_kind"], "snapshot_index")
        self.assertEqual(entry["evidence"]["present_by_side"], {"candidate": 2})
        self.assertEqual(entry["evidence"]["subject_sha256"], self.expected)
        self.assertEqual(book["first_gap"]["path"], "b")
        self.assertEqual(set(book["reads"]), {"candidate/a"})
        self.assertFalse(book.get("verdict_due"))
        self.assertNotIn("protocol_error", book)

    def test_index_pages_need_full_union_and_current_page(self):
        self.freeze({f"f{i:02}": "abc" for i in range(35)})
        self.start_batch(index(0, 15))
        self.send(note(questions=[question(w.INDEX)]), index(16))
        reply = note(answers=[answer(w.INDEX)])
        self.reject(reply)  # one unseen entry
        self.send(note(), index(0, 15))
        self.reject(reply)  # repeats never fill holes
        self.send(note(), index(15, 1))
        self.send(note(), read("f00"))
        self.reject(reply)  # stale complete index, current text only
        self.send(note(), index(35))
        self.reject(reply)  # empty trailing page
        self.send(note(), index(1, 1))
        self.send(reply)
        self.assertEqual(self.book["answers"][0]["evidence"]["ranges"], [[0, 35]])
        self.assertEqual(self.book["questions"], [])
        self.assertFalse(self.book.get("verdict_due"))

    def test_tampered_index_is_not_a_note_error(self):
        self.start_batch(read("a"))
        self.send(note(questions=[question(w.INDEX)]), index())
        block = self.messages[2]["content"][-1]
        page = json.loads(block["content"])
        for change in (dict(subject_sha256="other"), dict(offset=False), dict(total=1),
                       dict(next_offset=1), dict(rows=page["rows"][:1]),
                       dict(rows=list(reversed(page["rows"])))):
            block["content"] = w.dump(dict(page, **change))
            with self.assertRaisesRegex(ValueError, "frozen manifest"):
                self.send(note(answers=[answer(w.INDEX)]))

    def test_no_untyped_or_relabelled_claim_and_no_index_only_finding(self):
        self.start_batch(index())
        q = "Does a call b?"
        self.reject(note(questions=[q]))
        self.reject(note(questions=[question(q)]))
        self.reject(note(questions=[question(w.INDEX, "candidate/a")]))
        self.reject(note(findings=[dict(path="candidate/a", reason="not read")]))
        self.send(note(questions=[question(q, "candidate/a")]), index())
        self.reject(note(answers=[answer(w.INDEX)]))
        self.reject(note(answers=[answer(q, ("candidate/a", "x"))]))
        self.reject(note(questions=[question(q, "candidate/b")]))
        self.assertEqual(self.book["reads"], {})

    def test_quotes_need_all_bound_paths_in_current_batch(self):
        a, b, q = "candidate/a", "candidate/b", "Does a agree with b?"
        self.start_batch(read("a"), read("b"))
        self.send(note(questions=[question(q, a, b)]), read("b"), index())
        good = answer(q, (a, "x"), (b, "😀"))
        self.reject(note(answers=[good]))  # no borrowing from the old book
        self.send(note(), read("a"), read("b", 1, 1))
        self.reject(note(answers=[answer(q, (b, "😀"))]))
        self.reject(note(answers=[answer(q, (a, "x"), (b, "λ"))]))  # outside current slice
        self.reject(note(answers=[answer(q, (a, "x"), ("A/b", "😀"))]))
        self.reject(note(answers=[answer(q, (a, ""), (b, "😀"))]))
        self.reject(note(answers=[good, good]))  # no partial answer credit
        self.send(note(answers=[good]), read("a"))
        self.reject(note(answers=[good]))  # already closed
        self.reject(note(questions=[question(q, a)]))
        self.send(note())
        record, = self.book["answers"]
        self.assertTrue(self.book["verdict_due"])
        self.assertEqual(record["evidence_kind"], "source")
        self.assertEqual(record["evidence"][1], dict(path=b, sha256=w.sha("λ😀\n".encode()), start=1, end=2))

    def test_empty_file_and_empty_tail_are_different(self):
        self.freeze({"empty": "", "full": "x"})
        self.start_batch(read("full", 1))
        self.send(note(questions=[question("empty?", "candidate/empty"),
                                 question("full?", "candidate/full")]), read("empty"), read("full", 1))
        self.reject(note(answers=[answer("full?", ("candidate/full", ""))]))
        self.send(note(answers=[answer("empty?", ("candidate/empty", ""))]))
        self.assertTrue(self.book["reads"]["candidate/empty"]["complete"])
        self.assertFalse(self.book["reads"]["candidate/full"]["complete"])
        self.assertFalse(self.book.get("verdict_due"))

    def test_note_error_preserves_original_batch_and_skips_later_reads(self):
        self.start_batch(read("a"))
        original = deepcopy(self.messages)
        with patch.object(self.source, "page", side_effect=AssertionError("unexpected read")):
            self.reject(read("b"))
            self.reject(note(memo=""), read("b"))
            self.reject(note(), note(), read("b"))
            self.reject(note(answers=[answer("unrelated")]), read("b"))
        self.assertIn("prior open question", self.book["protocol_error"])
        self.assertEqual(original[1:], self.messages[1:3])
        self.send(note(), read("b"))
        self.assertEqual(len(self.messages), 3)
        self.assertEqual(set(self.book["reads"]), {"candidate/a"})
        self.send(note())
        self.assertTrue(self.book["verdict_due"])
        self.assertEqual(w.offered(self.messages), [])

    def test_corrected_note_cannot_erase_grounded_finding(self):
        finding = dict(path="candidate/b", reason="bug")
        self.start_batch(read("a"), read("b"))
        self.reject(note(memo="", findings=[{}, finding]))
        self.reject(note(findings=[finding], answers=[answer("not open")]))
        self.reject(note())
        self.assertEqual(self.book["retry_findings"], [finding])
        self.send(note(findings=[finding]))
        self.assertEqual(self.book["findings"], [finding])
        self.assertNotIn("retry_findings", self.book)
        self.assertEqual(self.book["finding_evidence"][0][0]["path"], "candidate/b")

    def test_invalid_read_can_be_corrected_but_changed_bytes_cannot(self):
        self.start_batch(read("a"))
        self.reject(note(), read("other"))
        self.reject(note(), read("b", -1))
        (self.root / "candidate/b").write_text("altered")
        with self.assertRaisesRegex(ValueError, "frozen source changed"):
            self.send(note(), read("b"))

    def test_full_proof_after_index_correction_and_mutation(self):
        worker = self.worker(_tools(read("a"), read("b")),
                             _tools(note(questions=[question(w.INDEX)]), index()),
                             _tools(note(answers=[answer("unknown")]), read("b")),
                             _tools(note(answers=[answer(w.INDEX)])), _final(self.report))
        result, digest = self.drive(worker)
        self.assertEqual(self.judge(result, digest)["verdict"], "clear")
        state = json.loads((self.unit / "checkpoint.json").read_bytes())
        self.assertEqual(len(state["trace"]), 7)
        for i in (3, 4, 5):
            ref = state["trace"][i]["output_ref"]
            path = runtime._payload_path(self.unit, ref["sha256"])
            data = path.read_bytes()
            path.write_bytes(data + b"!")
            self.assertEqual(self.judge(result, digest)["verdict"], "insufficient")
            path.write_bytes(data)

    def test_source_reply_correction_and_exact_replay(self):
        name = "Which character is in b?"
        worker = self.worker(_tools(read("a")),
                             _tools(note(questions=[question(name, "candidate/b")]), read("b")),
                             _tools(note(answers=[answer(name, ("candidate/b", "x"))])),
                             _tools(note(answers=[answer(name, ("candidate/b", "λ"))])), _final(self.report))
        result, digest = self.drive(worker)
        self.assertEqual(self.judge(result, digest)["verdict"], "clear")
        checkpoint = self.unit / "checkpoint.json"
        state = json.loads(checkpoint.read_bytes())
        state["review_book"]["answers"][0]["evidence"][0]["path"] = "candidate/a"
        with self.assertRaisesRegex(ValueError, "checkpoint differs"):
            chain.replay(self.unit, self.subject, self.request, state)

    def test_incomplete_assistant_or_duplicate_ids_do_not_become_note_retries(self):
        self.start_batch(read("a"))
        for mode in ("assistant", "id"):
            packet = _tools(note(), read("b"))
            if mode == "assistant":
                packet["assistant"]["content"] = []
            else:
                packet["blocks"][1]["id"] = packet["blocks"][0]["id"]
            with self.assertRaises(ValueError):
                w.transition(self.subject, self.book, self.messages, packet, self.source, cap=8000)
        self.assertFalse(self.book["reads"])

    def test_false_final_during_correction_never_clears(self):
        result, digest = self.drive(self.worker(_tools(read("a"), read("b")), _tools(note(), index()),
                                                _tools(note(memo="")), _final(self.report)))
        self.assertEqual(self.judge(result, digest)["verdict"], "insufficient")

    def test_repeated_errors_stop_without_credit(self):
        bad = _tools(note(memo=""), read("b"))
        worker = self.worker(_tools(read("a")), *[bad] * w.NO_PROGRESS)
        state = self.drive(worker, publish=False)
        self.assertEqual(state["model_stop_reason"], "review_no_progress")
        self.assertEqual(len(worker.calls), 1 + w.NO_PROGRESS)
        self.assertFalse(state["review_book"]["reads"])
        self.assertEqual(len(state["messages"]), 5)
        chain.replay(self.unit, self.subject, self.request, state)

    def test_tight_retry_keeps_source_and_trace_without_echoing_the_bad_note(self):
        self.p = _policy(16000, 2048)
        self.freeze({"a": "x" * 7200})
        bad = _tools(note(memo="y" * 8000, answers=[answer("typo")]))
        result, digest = self.drive(self.worker(_tools(read("a")), bad, _tools(note()), _final(self.report)))
        state = json.loads((self.unit / "checkpoint.json").read_bytes())
        self.assertTrue(state["review_steps"][1]["compact_retry"])
        self.assertEqual([r["tool"] for r in state["trace"]], ["review_source", "review_note", "review_note"])
        ref = state["trace"][1]["output_ref"]
        self.assertTrue(json.loads(runtime.read_payload_full(self.unit, ref))["not_executed"])
        self.assertEqual(self.judge(result, digest)["verdict"], "clear")
        state["review_steps"][1].pop("compact_retry")
        with self.assertRaises(ValueError):
            chain.replay(self.unit, self.subject, self.request, state)

    def test_irreducible_retry_does_not_commit_any_credit(self):
        self.start_batch(read("a"))
        old = deepcopy(self.book)
        with self.assertRaises(forge_wire.BudgetError):
            w.transition(self.subject, self.book, self.messages, _tools(note(memo="")),
                         self.source, fit=lambda _: False)
        self.assertEqual(old, self.book)

    def test_missing_side_and_multiple_present_sides_in_inventory(self):
        absent = dict(exists=False, sha256=None, mode=None, size=0)
        extra = self.subject["manifests"]["candidate"]["a"]
        self.subject["manifests"].update(A={"deleted": absent}, evidence={"log": extra})
        runtime.atomic_json(self.root / "subject.json", self.subject)
        self.expected = w.sha((self.root / "subject.json").read_bytes())
        self.request["self_review"]["subject_sha256"] = self.expected
        self.start_batch(read("a"), read("b"))
        self.send(note(questions=[question(w.INDEX)]), index())
        self.send(note(answers=[answer(w.INDEX)]))
        inventory = self.book["answers"][0]["evidence"]
        self.assertEqual(inventory["present_by_side"], {"candidate": 2, "evidence": 1})
        self.assertEqual(inventory["total"], 4)
        self.assertEqual(self.book["absent"], ["A/deleted"])
        self.assertEqual(self.book["first_gap"]["side"], "evidence")

    def test_retry_before_and_after_checkpoint_does_not_redispatch(self):
        worker = self.worker(_tools(read("a"), read("b")), _tools(note(memo=""), read("a")),
                             _tools(note()), _final(self.report))
        for after in (False, True):
            def intercept(journal):
                save = journal.save
                def crash(boundary, phase, **fields):
                    if boundary == "model_ready" and len(fields.get("review_steps", [])) == 2:
                        if after:
                            save(boundary, phase, **fields)
                        raise Crash()
                    return save(boundary, phase, **fields)
                journal.save = crash
            with self.assertRaises(Crash):
                self.drive(worker, before=intercept)
            state = json.loads((self.unit / "checkpoint.json").read_bytes())
            self.assertEqual(state["next_boundary"], "model_ready" if after else "model_received")
            self.assertFalse(state["review_book"]["reads"])
            self.authorize()
        result, digest = self.drive(worker)
        self.assertEqual([n for n, _ in worker.calls], [1, 2, 3, 4])
        self.assertEqual(self.judge(result, digest)["verdict"], "clear")

    def test_no_progress(self):
        worker = self.worker(_tools(read("a")), *[_tools(note(), read("a")) for _ in range(10)])
        state = self.drive(worker, publish=False)
        self.assertEqual(state["model_stop_reason"], "review_no_progress")
        self.assertFalse(state["stopped_himself"])

    def test_boundary_and_irreducible_reserve(self):
        view = w.initial(self.request, self.subject, self.p)
        def fits():
            return forge_wire.fits(self.llm, self.p, view["system"], view["messages"], w.TOOLS)
        kw = forge_wire._body(self.llm, self.p, view["system"], view["messages"], w.TOOLS)
        kw["max_completion_tokens"] = self.p["reserve"]
        edge = forge_wire._bound(self.p, kw) + self.p["extra_bytes"] + self.p["reserve"]
        self.p = _policy(edge)
        self.assertTrue(fits())
        self.p = _policy(edge - 1)
        self.assertFalse(fits())
        worker = self.worker()
        with self.assertRaises(forge_wire.BudgetError):
            self.drive(worker)
        self.assertFalse(worker.calls)




class RelayBudgetTests(unittest.TestCase):
    def test_output_reserve_and_route_limit(self):
        raw = _policy(limit=1_000_000, reserve=131072)
        del raw['limit']
        raw['method'] = forge_wire.RELAY_METHOD
        for advertised, expected in [(1_000_000, 872000), (872000, 872000), (500000, 500000)]:
            with patch.dict(os.environ, PRAXIS_REVIEW_BOUND_V1=json.dumps(dict(raw, route_limit=advertised))):
                p = forge_wire.policy(None, {'model': 'fixture'})
                self.assertEqual((p['limit'], p['reserve']), (expected, 131072))
                wire = dict(input_bound=expected - p['reserve'])
                good = {'in': wire['input_bound'] - 1024, 'cache_read': 1024, 'out': 131072}
                forge_wire.check_usage(p, good, wire)
                for invalid in [None, {}, {'out': 8}, {'in': 17}, dict(good, out=0),
                                dict(good, out=131073), dict(good, cache_read=1025),
                                dict(good, out=True), dict(good, cache_read=-1)]:
                    with self.assertRaises(forge_wire.BudgetError):
                        forge_wire.check_usage(p, invalid, wire)

    def test_admission_and_wire_use_combined_ceiling(self):
        p = _policy(limit=872000, reserve=131072)
        p.update(method=forge_wire.RELAY_METHOD, extra_bytes=0)
        llm = _llm()
        def build(n):
            msgs = [{'role': 'user', 'content': '文' + 'x' * n}]
            kw = forge_wire._body(llm, p, 'review', msgs, w.TOOLS)
            kw['max_completion_tokens'] = p['reserve']
            return kw, dict(system='review', tools=w.TOOLS, messages=msgs, policy=p)
        fixed = forge_wire._bound(p, build(0)[0]) + p['reserve']
        for total in (871999, 872000, 872001):
            kw, original = build(total - fixed)
            self.assertEqual(forge_wire.fits(llm, p, 'review', original['messages'], w.TOOLS),
                             total <= 872000)
            if total > 872000:
                with self.assertRaises(forge_wire.BudgetError):
                    forge_wire._verify(llm, p, kw, original)
            else:
                proof = forge_wire._verify(llm, p, kw, original)
                self.assertEqual(proof['input_bound'] + proof['reserve'], total)


if __name__ == "__main__":
    unittest.main()
