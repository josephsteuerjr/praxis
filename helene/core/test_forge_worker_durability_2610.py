"""In-process actual worker-loop consumers; no Forge processes or model/network calls.

Run on the parent stand with the existing Forge/self-review suites as well. These
small tests deliberately fake only external Forge/model boundaries, not the loop,
checkpoint reader, journal, immutable payloads or SnapshotReviewer implementation.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock


CORE = Path(__file__).resolve().parent
ROOT = CORE.parent.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Interrupted(BaseException):
    pass


class Adapter:
    tools = [{"name": "inspect", "input_schema": {"type": "object"}}]

    def prepare(self, llm, request):
        return {"framework": "fake", "allow_fallback": False}

    def system(self, request):
        return "exact frozen system"

    def dispatch(self, request, name, args):
        return "Refused" if name != "inspect" else "complete output"

    def diff(self):
        return "complete diff\n" * 1000

    def result_stamp(self):
        return {"adapter_verified": True}


class WorkerDurability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="forge-durable-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.allowed = True
        self.responses = []
        self.calls = []
        fake_forge = types.ModuleType("forge")
        fake_forge._LIVE_UNIT_STATES = {"starting", "running", "finishing"}
        fake_forge._mutation_lock = lambda task: contextlib.nullcontext()
        fake_forge._read_json = lambda p, default=None: json.loads(Path(p).read_text("utf-8")) if Path(p).exists() else default
        fake_forge._bound_child_wait = lambda directory, request: None  # no child handoff in this fixture
        fake_forge.worker_control = lambda path: {"allowed": self.allowed, "reason": "owner Pause"}
        fake_forge._admission_reason = lambda *args: "owner Pause" if not self.allowed else ""
        fake_forge._event = lambda *args, **kw: None
        fake_forge.emit_unit_event = lambda *args, **kw: None
        fake_forge.inspect = lambda *args, **kw: "real diff"
        fake_forge.noted = lambda out, default='': out  # observer records metadata, never rewrites output
        fake_llm = types.ModuleType("llm")
        fake_llm.BrokenChannelError = type("BrokenChannelError", (Exception,), {})
        fake_llm.EmptyResponseError = type("EmptyResponseError", (fake_llm.BrokenChannelError,), {})
        fake_llm.TornStreamError = type("TornStreamError", (fake_llm.BrokenChannelError,), {})
        fake_llm.single_provider_attempt = contextlib.nullcontext
        fake_llm.forge_address = lambda role, scope: contextlib.nullcontext()
        fake_llm.limits = lambda: types.SimpleNamespace(max_tool_iters=20)
        fake_llm.chat = self.chat
        fake_llm.snapshot = lambda: {"voice": {"framework": "fake", "model": "snapshot-model"}}
        fake_llm.assistant_message = lambda response, blocks: {
            "role": "assistant", "content": blocks,
            "provider_continuation": {"scope": "exact-route", "payload": "signed-carry"}}
        fake_context = types.ModuleType("run_context")
        fake_context.bind_run = lambda _: contextlib.nullcontext()
        self.patch = mock.patch.dict(sys.modules, {"forge": fake_forge, "llm": fake_llm,
                                                  "run_context": fake_context})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.runtime = load("forge_runtime", CORE / "forge_runtime.py")
        self.worker = load("_durability_actual_worker", CORE / "forge_worker.py")
        self.request_path, self.request = self.make_request("agent-first")

    def make_request(self, name, **extra):
        path = self.base / "agents" / name / "request.json"
        path.parent.mkdir(parents=True)
        request = {"id": name, "task_id": "code-test", "role": "worker", "root": str(self.base),
                   "brief": "do exact work", "max_iters": 50, **extra}
        self.runtime.atomic_json(path, request)
        return path, request

    def chat(self, *args, **kwargs):
        # Copy the call as the provider saw it; the actual messages object grows.
        self.calls.append(json.loads(json.dumps(kwargs)))
        if not self.responses:
            raise AssertionError("unexpected extra model call")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    @staticmethod
    def response(tool=None, index=0, text="done"):
        blocks = ([{"type": "tool_use", "id": "call-" + str(index), "name": tool, "input": {"value": index}}]
                  if tool else [{"type": "text", "text": text}])
        return types.SimpleNamespace(blocks=blocks, stop_reason="tool_use" if tool else "end_turn",
                                     text="" if tool else text, model="actual-fake-model", usage={})

    def run_worker(self, adapter=None, path=None, request=None, reviewer=None):
        return self.worker._run_request(path or self.request_path, request or self.request,
                                        adapter=adapter, reviewer=reviewer)

    def authorize(self, target=None, source=None):
        target = target or self.request_path.parent
        info = self.runtime.continuation_info(source or target)
        self.runtime.atomic_json(target / "resume.json", {"schema": 1, "authorized": True,
            "old_writer_ended": True, "task_control_permits": True,
            "generation": info["generation"], "checkpoint_sha256": info["checkpoint_sha256"]})
        return info

    def continue_in_new_unit(self, name="agent-recovery"):
        source = self.request_path.parent
        info = self.runtime.continuation_info(source)
        self.assertTrue(info["safe"], info)
        path, request = self.make_request(name, continuation_source={
            "unit_dir": str(source), "generation": info["generation"],
            "checkpoint_sha256": info["checkpoint_sha256"]})
        self.authorize(path.parent, source)
        return path, request

    def test_empty_model_retry_keeps_consumed_tool_result(self):
        adapter = Adapter()
        adapter.dispatch = mock.Mock(return_value="written once")
        empty = self.worker.llm.EmptyResponseError("empty fixture")
        self.responses = [self.response("inspect", 1), empty, self.response(text="continued")]
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}):
            self.assertEqual(self.run_worker(adapter), 0)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[1], self.calls[2])
        adapter.dispatch.assert_called_once()
        result = json.loads((self.request_path.parent / "result.json").read_bytes())
        self.assertEqual((result["status"], result["iters_used"]), ("done", 2))
        self.assertEqual(result["trace"][0]["output"], "written once")

    def test_token_cut_retains_evidence_and_never_dispatches_cut_tool(self):
        adapter = Adapter()
        adapter.dispatch = mock.Mock()
        cut = self.response("inspect", 91)
        cut.stop_reason = "max_tokens"
        cut.text = "partial conclusion to retain"
        cut.usage = {"out": 9}
        final = self.response(text="short finished answer")
        final.usage = {"out": 3}
        self.responses = [cut, final]
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}):
            self.assertEqual(self.run_worker(adapter), 0)
        self.assertEqual(len(self.calls), 2)
        self.assertIn(cut.text, str(self.calls[1]["messages"]))
        self.assertNotIn("call-91", str(self.calls[1]["messages"]))
        adapter.dispatch.assert_not_called()
        result = json.loads((self.request_path.parent / "result.json").read_bytes())
        self.assertEqual((result["result"], result["iters_used"]), (final.text, 1))
        import forge_usage
        usage = forge_usage.summary(self.request_path.parent.parent.parent)
        self.assertEqual((usage["logical_calls"], usage["observed_output_tokens"]), (1, 12))

    def test_hidden_cut_keeps_last_visible_excerpt_across_resume(self):
        adapter = Adapter()
        visible = self.response(text="earlier visible excerpt")
        hidden = self.response(text="")
        visible.stop_reason = hidden.stop_reason = "max_tokens"
        self.responses = [visible, hidden]
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRIES": "1",
                                            "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}):
            self.assertEqual(self.run_worker(adapter), 0)
        path, request = self.continue_in_new_unit()
        self.responses = [self.response(text="completed")]
        self.assertEqual(self.run_worker(adapter, path=path, request=request), 0)
        self.assertIn("earlier visible excerpt", str(self.calls[-1]["messages"]))

    def test_completed_model_response_before_tool_checkpoint_is_applied_once(self):
        import forge_usage

        adapter = Adapter()
        adapter.dispatch = mock.Mock(return_value="executed once")
        self.responses = [self.response("inspect", 19)]
        event = self.runtime.Journal.event

        def crash(journal, kind, **fields):
            result = event(journal, kind, **fields)
            if kind == "model_result":
                raise Interrupted
            return result

        with mock.patch.object(self.runtime.Journal, "event", crash):
            with self.assertRaises(Interrupted):
                self.run_worker(adapter)
        adapter.dispatch.assert_not_called()
        ledger = self.request_path.parent.parent.parent / "usage-ledger.jsonl"
        intact = ledger.read_bytes()
        self.assertTrue(self.runtime.continuation_info(self.request_path.parent)["safe"])
        ledger.write_bytes(intact.splitlines(keepends=True)[0])
        self.assertFalse(self.runtime.continuation_info(self.request_path.parent)["safe"])
        ledger.write_bytes(intact)
        path, request = self.continue_in_new_unit()
        self.responses = [self.response(text="finished after old response")]
        self.assertEqual(self.run_worker(adapter, path=path, request=request), 0)
        adapter.dispatch.assert_called_once()
        self.assertEqual(adapter.dispatch.call_args.args[1:], ("inspect", {"value": 19}))
        self.assertEqual(len(self.calls), 2)
        self.assertIn("executed once", str(self.calls[-1]["messages"]))
        rows = forge_usage.rows(path.parent.parent.parent)
        self.assertEqual(len([row for row in rows if row["kind"] == "model_result"]), 2)

    def test_completed_response_in_usage_ledger_survives_exit_before_journal_append(self):
        adapter = Adapter()
        self.responses = [self.response(text="closed response")]
        event = self.runtime.Journal.event

        def crash(journal, kind, **fields):
            if kind == "model_result":
                raise Interrupted
            return event(journal, kind, **fields)

        with mock.patch.object(self.runtime.Journal, "event", crash):
            with self.assertRaises(Interrupted):
                self.run_worker(adapter)
        path, request = self.continue_in_new_unit()
        self.assertEqual(self.run_worker(adapter, path=path, request=request), 0)
        self.assertEqual(len(self.calls), 1)
        result = json.loads((path.parent / "result.json").read_bytes())
        self.assertEqual((result["status"], result["result"]), ("done", "closed response"))

    def test_completed_model_row_losing_only_newline_is_recoverable(self):
        self.responses = [self.response(text="closed response")]
        publish = self.runtime.Journal.event

        def crash(journal, kind, **fields):
            fact = publish(journal, kind, **fields)
            if kind == "model_result":
                raise Interrupted
            return fact

        with mock.patch.object(self.runtime.Journal, "event", crash):
            with self.assertRaises(Interrupted):
                self.run_worker(Adapter())
        directory = self.request_path.parent
        path = directory / "events.jsonl"
        raw = path.read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        path.write_bytes(raw[:-1])
        info = self.runtime.continuation_info(directory, allow_torn_tail=True)
        self.assertTrue(info["safe"], info)
        self.assertEqual(info["next_boundary"], "model_received")
        self.assertEqual(len(self.calls), 1)

    def test_closed_attempt_survives_exit_before_retry_checkpoint(self):
        response = self.response(text="closed truncated response")
        response.stop_reason = "max_tokens"
        self.responses = [response]
        save = self.runtime.Journal.save

        def crash(journal, boundary, phase, **fields):
            if boundary == "model_retry_ready":
                raise Interrupted
            return save(journal, boundary, phase, **fields)

        with mock.patch.object(self.runtime.Journal, "save", crash):
            with self.assertRaises(Interrupted):
                self.run_worker(Adapter())
        info = self.runtime.continuation_info(self.request_path.parent)
        self.assertTrue(info["safe"], info)
        self.assertEqual(info["next_boundary"], "model_retry_ready")
        self.assertEqual(info["model_recovery"]["attempts"], 1)

    def test_empty_budget_is_ten_and_manual_resume_has_a_new_generation(self):
        adapter = Adapter()
        empty = self.worker.llm.EmptyResponseError("empty fixture")
        self.responses = [empty] * 11
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0",
                                          "PRAXIS_FORGE_TRANSPORT_RETRIES": ""}):
            self.assertEqual(self.run_worker(adapter), 2)
        self.assertEqual(len(self.calls), 10)
        old_result = (self.request_path.parent / "result.json").read_bytes()
        path, request = self.continue_in_new_unit()
        self.responses = [self.response(text="owner resumed")]
        self.assertEqual(self.run_worker(adapter, path=path, request=request), 0)
        self.assertEqual(len(self.calls), 11)
        self.assertEqual((self.request_path.parent / "result.json").read_bytes(), old_result)
        resumed = json.loads((path.parent / "checkpoint.json").read_bytes())
        self.assertEqual((resumed["iteration"], resumed["continued_from"]["unit_id"]), (1, "agent-first"))

    def test_restart_after_failed_attempt_keeps_retry_budget(self):
        adapter = Adapter()
        empty = self.worker.llm.EmptyResponseError("empty fixture")
        self.responses = [empty]
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRIES": "1",
                                          "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "1"}), \
                mock.patch.object(self.worker.time, "sleep", side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.run_worker(adapter)
        path, request = self.continue_in_new_unit()
        self.responses = [empty, self.response()]
        with mock.patch.object(self.worker.time, "time", return_value=10**11):
            self.assertEqual(self.run_worker(adapter, path=path, request=request), 2)
        self.assertEqual(len(self.calls), 2)

    def test_rate_limit_retries_without_changing_provider_input(self):
        refused = RuntimeError("provider refused temporarily")
        refused.status_code = 429
        self.responses = [refused, self.response()]
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}):
            self.assertEqual(self.run_worker(Adapter()), 0)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0], self.calls[1])

    def test_summary_recovery_remains_tool_free_after_token_cut(self):
        adapter = Adapter()
        adapter.dispatch = mock.Mock(return_value="already executed")
        self.request["max_iters"] = 1
        self.runtime.atomic_json(self.request_path, self.request)
        cut = self.response(text="short half summary")
        cut.stop_reason = "max_tokens"
        self.responses = [self.response("inspect", 10), cut, self.response(text="summary completed")]
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}):
            self.assertEqual(self.run_worker(adapter), 0)
        adapter.dispatch.assert_called_once()
        self.assertIsNone(self.calls[1]["tools"])
        self.assertIsNone(self.calls[2]["tools"])
        self.assertIn(cut.text, str(self.calls[2]["messages"]))

    def test_route_change_during_retry_wait_prevents_next_call(self):
        adapter = Adapter()
        route = ["first"]
        clock = [100.0]
        def wait(seconds):
            clock[0] += seconds
            route[0] = "second"
        self.responses = [self.worker.llm.EmptyResponseError("empty fixture"), self.response()]
        with mock.patch.object(self.worker, "_route_identity", side_effect=lambda _: route[0]), \
                mock.patch.object(self.worker.time, "sleep", side_effect=wait), \
                mock.patch.object(self.worker.time, "time", side_effect=lambda: clock[0]):
            self.assertEqual(self.run_worker(adapter), 2)
        self.assertEqual(len(self.calls), 1)
        result = json.loads((self.request_path.parent / "result.json").read_bytes())
        self.assertEqual(result["stop_reason"], "provider_route_changed")

    def test_route_change_during_discovery_refuses_provider_dispatch(self):
        actual = load("_durability_actual_llm", CORE / "llm.py")
        route = {"roles": {"voice": {"model": "original"}}}
        fake = self.worker.llm

        def config():
            return actual._BOUND_PROVIDER_CONFIG.get() or route

        def discover(*_args, **_kwargs):
            route["roles"]["voice"]["model"] = "replacement"
            self.assertEqual(config()["roles"]["voice"]["model"], "original")
            actual._PROVIDER_ADMISSION.get()("fake", "original")
            self.fail("provider dispatch reached")

        with mock.patch.object(actual, "_config", config):
            fake._config = config
            fake.bind_provider_config = actual.bind_provider_config
            fake.observe_live_provider_config = actual.observe_live_provider_config
            fake.bind_provider_admission = actual.bind_provider_admission
            fake.chat = discover
            self.assertEqual(self.run_worker(Adapter()), 2)
        result = json.loads((self.request_path.parent / "result.json").read_bytes())
        self.assertEqual(result["stop_reason"], "provider_route_changed")

    def test_stop_during_start_record_prevents_first_model_request(self):
        import forge_usage

        publish = forge_usage.record
        def stop_after_start(*args, **kwargs):
            fact = publish(*args, **kwargs)
            if kwargs["kind"] == "model_start":
                self.allowed = False
            return fact
        self.responses = [self.response(text="must not reach provider")]
        with mock.patch.object(forge_usage, "record", stop_after_start):
            self.assertEqual(self.run_worker(Adapter()), 2)
        self.assertEqual(self.calls, [])
        state = json.loads((self.request_path.parent / "checkpoint.json").read_bytes())
        self.assertEqual((state["next_boundary"], state["iteration"]), ("model_ready", 0))
        self.assertTrue(self.runtime.continuation_info(self.request_path.parent)["safe"])

    def test_route_change_during_retry_start_record_prevents_second_model_request(self):
        import forge_usage

        route = ["first"]
        publish = forge_usage.record
        def redirect_after_start(*args, **kwargs):
            fact = publish(*args, **kwargs)
            if kwargs["kind"] == "model_start" and kwargs.get("attempt") == 1:
                route[0] = "second"
            return fact
        self.responses = [self.worker.llm.EmptyResponseError("empty fixture"), self.response()]
        with mock.patch.object(self.worker, "_route_identity", side_effect=lambda _: route[0]), \
                mock.patch.object(forge_usage, "record", redirect_after_start), \
                mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}):
            self.assertEqual(self.run_worker(Adapter()), 2)
        self.assertEqual(len(self.calls), 1)
        directory = self.request_path.parent
        result = json.loads((directory / "result.json").read_bytes())
        self.assertEqual(result["stop_reason"], "provider_route_changed")
        info = self.runtime.continuation_info(directory)
        self.assertTrue(info["safe"])
        self.assertEqual(info["model_recovery"]["attempts"], 1)

    def test_openai_response_with_a_different_served_model_has_no_effect(self):
        response = self.response(text="unexpected model response")
        response.provider_observation = {'served_model': 'fixture-unexpected-route'}
        self.responses = [response]
        self.assertEqual(self.run_worker(Adapter()), 2)
        result = json.loads((self.request_path.parent / "result.json").read_bytes())
        self.assertEqual(result["stop_reason"], "provider_route_changed")
        self.assertNotIn("unexpected model response", result.get("result", ""))

    def test_recovery_checkpoint_rejects_damaged_partial_payload(self):
        cut = self.response(text="known incomplete answer")
        cut.stop_reason = "max_tokens"
        self.responses = [cut]
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRIES": "0"}):
            self.assertEqual(self.run_worker(Adapter()), 0)
        directory = self.request_path.parent
        state = json.loads((directory / "checkpoint.json").read_bytes())
        payload = self.runtime._payload_path(directory, state["model_recovery"]["output_ref"]["sha256"])
        payload.write_text("changed bytes", encoding="utf-8")
        with self.assertRaisesRegex(self.runtime.ContinuationRefused, "payload missing or changed"):
            self.runtime.continuation_info(directory)

    def test_checkpoint_alone_retains_the_closed_attempt_before_its_display_event(self):
        self.responses = [self.worker.llm.EmptyResponseError("empty fixture")]
        publish = self.runtime.Journal.event
        def display(journal, kind, **fields):
            if kind == "model_transport_error":
                raise Interrupted()
            return publish(journal, kind, **fields)
        with mock.patch.object(self.runtime.Journal, "event", display):
            with self.assertRaises(Interrupted):
                self.run_worker(Adapter())
        info = self.runtime.continuation_info(self.request_path.parent)
        self.assertTrue(info["safe"])
        self.assertEqual(info["model_recovery"]["attempts"], 1)

    def test_unknown_http_failure_does_not_create_a_retry_checkpoint(self):
        ambiguous = RuntimeError("undetermined gateway failure")
        ambiguous.status_code = 503
        self.responses = [ambiguous, self.response()]
        self.assertEqual(self.run_worker(Adapter()), 2)
        self.assertEqual(len(self.calls), 1)
        info = self.runtime.continuation_info(self.request_path.parent)
        self.assertFalse(info["safe"])
        self.assertEqual(info["next_boundary"], "model_in_flight")

    def test_stop_after_tool_intent_keeps_the_tool_pending(self):
        self.responses = [self.response("inspect", 19)]
        adapter = Adapter()
        adapter.dispatch = mock.Mock()
        publish = self.runtime.Journal.event

        def stop(journal, kind, **fields):
            fact = publish(journal, kind, **fields)
            if kind == "tool_dispatch":
                self.allowed = False
            return fact

        with mock.patch.object(self.runtime.Journal, "event", stop):
            self.assertEqual(self.run_worker(adapter), 2)
        adapter.dispatch.assert_not_called()
        info = self.runtime.continuation_info(self.request_path.parent)
        self.assertTrue(info["safe"], info)
        self.assertEqual(info["next_boundary"], "tools_ready")

    def test_durable_tool_refusal_recovers_if_saving_the_ready_checkpoint_is_interrupted(self):
        self.responses = [self.response("inspect", 19)]
        adapter = Adapter()
        adapter.dispatch = mock.Mock()
        publish = self.runtime.Journal.event
        save = self.runtime.Journal.save

        def stop(journal, kind, **fields):
            fact = publish(journal, kind, **fields)
            if kind == "tool_dispatch":
                self.allowed = False
            return fact

        def crash(journal, boundary, phase, **fields):
            if not self.allowed and boundary == "tools_ready":
                raise Interrupted
            return save(journal, boundary, phase, **fields)

        with (mock.patch.object(self.runtime.Journal, "event", stop),
              mock.patch.object(self.runtime.Journal, "save", crash)):
            with self.assertRaises(Interrupted):
                self.run_worker(adapter)
        adapter.dispatch.assert_not_called()
        info = self.runtime.continuation_info(self.request_path.parent)
        self.assertTrue(info["safe"], info)
        self.assertEqual(info["next_boundary"], "tools_ready")

    def test_a_tool_batch_with_repeated_identity_has_no_dispatch(self):
        adapter = Adapter()
        adapter.dispatch = mock.Mock()
        response = self.response('inspect', 1)
        response.blocks.append(dict(response.blocks[0]))
        self.responses = [response]
        self.assertNotEqual(self.run_worker(adapter), 0)
        adapter.dispatch.assert_not_called()

    def test_usage_ledger_preserves_torn_bytes_and_accepts_later_observations(self):
        import forge_usage

        directory = self.request_path.parent.parent.parent
        first = forge_usage.record(directory, unit_id='agent-first', generation='g1',
                                  call_id='1:model', kind='model_start')
        ledger = directory / 'usage-ledger.jsonl'
        torn = b'{"schema":1,"event_id":'
        with ledger.open('ab') as stream:
            stream.write(torn)
        self.assertEqual(forge_usage.rows(directory), [first])
        next_event = forge_usage.record(directory, unit_id='agent-next', generation='g2',
                                       call_id='1:model', kind='model_start')
        self.assertEqual(forge_usage.rows(directory), [first, next_event])
        self.assertEqual([path.read_bytes() for path in directory.glob('usage-torn-*.bin')], [torn])

    def test_receipt_remains_pending_if_resume_dies_before_first_checkpoint(self):
        self._crash_adapter_once()
        target, request = self.continue_in_new_unit()
        with mock.patch.object(self.runtime.Journal, "save", side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.run_worker(Adapter(), target, request)
        self.assertTrue((target.parent / "resume.json").is_file())
        self.assertFalse((target.parent / "checkpoint.json").exists())
        self.assertEqual(list(target.parent.glob("resume-consumed-*.json")), [])
        self.assertEqual([x["kind"] for x in self.runtime._events(target.parent)], ["generation_started"])

    def test_running_worker_records_route_change_after_completed_tool(self):
        adapter = Adapter()
        route = {"roles": {"voice": {"model": "original"}}}
        self.worker.llm._config = lambda: route
        self.responses = [self.response("inspect", 1)]

        def finish_tool(_request, _name, _args):
            route["roles"]["voice"]["model"] = "replacement"
            return "original tool result"

        adapter.dispatch = mock.Mock(side_effect=finish_tool)
        self.worker.forge.emit_unit_event = mock.Mock()
        self.assertEqual(self.run_worker(adapter), 2)
        directory = self.request_path.parent
        result = self.runtime._read(directory / "result.json")
        self.assertIsInstance(result, dict)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["stop_reason"], "provider_route_changed")
        self.assertFalse(result["complete"])
        self.assertEqual(result["trace"][0]["output"], "original tool result")
        checkpoint = self.runtime._read(directory / "checkpoint.json")
        self.assertEqual(result["generation"], checkpoint["generation"])
        self.assertEqual(checkpoint["next_boundary"], "model_ready")
        self.assertEqual(checkpoint["iteration"], 1)
        self.assertTrue(self.runtime.continuation_info(directory)["safe"])
        self.assertEqual(len(self.calls), 1)
        adapter.dispatch.assert_called_once()
        self.worker.forge.emit_unit_event.assert_called_once()

        old_result = (directory / "result.json").read_bytes()
        info = self.runtime.continuation_info(directory)
        resumed_path, resumed = self.make_request("agent-resume", continuation_source={
            "unit_dir": str(directory), "generation": info["generation"],
            "checkpoint_sha256": info["checkpoint_sha256"],
        })
        self.authorize(resumed_path.parent, source=directory)
        route["roles"]["voice"]["model"] = "original"
        self.responses = [self.response(text="resumed")]
        self.assertEqual(self.run_worker(adapter, path=resumed_path, request=resumed), 0)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1]["messages"][-1]["content"][0]["content"], "original tool result")
        adapter.dispatch.assert_called_once()
        self.assertEqual((directory / "result.json").read_bytes(), old_result)

    def test_route_change_preserves_a_stop_that_won_result_publication(self):
        adapter = Adapter()
        route = {"roles": {"voice": {"model": "original"}}}
        self.worker.llm._config = lambda: route
        self.responses = [self.response("inspect", 1)]
        directory = self.request_path.parent
        settled = {"status": "stopped", "finished": "2026-12-10T00:00:00+00:00"}

        def finish_tool(_request, _name, _args):
            self.runtime.atomic_json(directory / "result.json", settled)
            route["roles"]["voice"]["model"] = "replacement"
            return "original tool result"

        adapter.dispatch = mock.Mock(side_effect=finish_tool)
        self.worker.forge.emit_unit_event = mock.Mock()
        self.assertEqual(self.run_worker(adapter), 2)
        self.assertEqual(self.runtime._read(directory / "result.json"), settled)
        self.worker.forge.emit_unit_event.assert_not_called()
        self.assertEqual(len(self.calls), 1)

    def test_premature_final_continues_same_worker_to_validated_completion(self):
        adapter = Adapter()
        adapter.completion_feedback = mock.Mock(side_effect=['Unresolved: module.py; continue', ''])
        self.responses = [self.response(text='not complete'), self.response('inspect', 1), self.response(text='finished')]
        self.assertEqual(self.run_worker(adapter), 0)
        result = json.loads((self.request_path.parent / 'result.json').read_text())
        self.assertTrue(result['complete'])
        self.assertEqual(result['iters_used'], 3)
        self.assertEqual(len(result['trace']), 1)
        self.assertIn('Unresolved: module.py', json.dumps(self.calls[1]['messages']))

    def test_actual_dispatch_has_its_own_receipt_before_handler_execution(self):
        test=self
        class ObservedAdapter(Adapter):
            def dispatch(self,request,name,args):
                latest=list(test.runtime._events(test.request_path.parent))[-1]
                test.assertEqual(latest['kind'],'tool_dispatch')
                test.assertEqual(latest['receipt']['status'],'entered')
                test.assertTrue(latest['receipt']['handler'].endswith('ObservedAdapter.dispatch'))
                return super().dispatch(request,name,args)
        self.responses=[self.response('inspect',1),self.response()]
        self.assertEqual(self.run_worker(ObservedAdapter()),0)
        events=[row['kind'] for row in self.runtime._events(self.request_path.parent) if row.get('call_id')=='call-1']
        self.assertEqual(events,['tool_start','tool_dispatch','tool_result'])

    def test_progress_sharing_refusal_does_not_abort_or_repeat_worker_tool(self):
        replace = self.runtime.os.replace
        refused = []
        def transient(source, target):
            if Path(target).name == 'progress.json' and not refused:
                refused.append(str(source))
                error = PermissionError('fixture: Windows reader')
                error.winerror = 32
                raise error
            return replace(source, target)
        adapter = Adapter()
        adapter.dispatch = mock.Mock(wraps=adapter.dispatch)
        self.responses = [self.response('inspect', 1), self.response()]
        with mock.patch.object(self.runtime.os, 'replace', side_effect=transient):
            self.assertEqual(self.run_worker(adapter), 0)
        result = json.loads((self.request_path.parent / 'result.json').read_text())
        self.assertTrue(result['complete'])
        self.assertEqual(result['status'], 'done')
        self.assertEqual(len(refused), 1)
        adapter.dispatch.assert_called_once()
        self.assertEqual(len(result['trace']), 1)

    def test_atomic_json_persistent_sharing_denial_preserves_old_record(self):
        target = self.base / 'durable.json'
        self.runtime.atomic_json(target, {'before': True})
        error = PermissionError('fixture: permanent Windows denial')
        error.winerror = 5
        with mock.patch.object(self.runtime.os, 'replace', side_effect=error), \
                mock.patch.object(self.runtime.time, 'monotonic', side_effect=[10, 13]), \
                mock.patch.object(self.runtime.time, 'sleep') as wait:
            with self.assertRaises(PermissionError):
                self.runtime.atomic_json(target, {'after': True})
        wait.assert_not_called()
        self.assertEqual(json.loads(target.read_text()), {'before': True})
        self.assertEqual(list(self.base.glob('durable.json.*.tmp')), [])

    def test_atomic_json_unrelated_permission_error_is_not_retried(self):
        target = self.base / 'denied.json'
        error = PermissionError('fixture: unrelated permission error')
        with mock.patch.object(self.runtime.os, 'replace', side_effect=error) as replace, \
                mock.patch.object(self.runtime.time, 'sleep') as wait:
            with self.assertRaises(PermissionError):
                self.runtime.atomic_json(target, {'after': True})
        replace.assert_called_once()
        wait.assert_not_called()
        self.assertFalse(target.exists())
        self.assertEqual(list(self.base.glob('denied.json.*.tmp')), [])

    @unittest.skipUnless(os.name == 'nt', 'native Windows FILE_SHARE_DELETE semantics')
    def test_real_reader_release_does_not_abort_worker_progress(self):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                      ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        target = self.request_path.parent / 'progress.json'
        self.runtime.atomic_json(target, {'before': True})
        handle = kernel.CreateFileW(str(target), 0x80000000, 3, None, 3, 0x80, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        refused = threading.Event()
        closed = []
        def release():
            refused.wait(5)
            closed.append(bool(kernel.CloseHandle(handle)))
        closer = threading.Thread(target=release)
        closer.start()
        replace = self.runtime.os.replace
        observed = []
        def tracked(source, destination):
            try:
                return replace(source, destination)
            except PermissionError as error:
                if Path(destination) == target:
                    observed.append(error.winerror)
                    refused.set()
                raise
        adapter = Adapter()
        adapter.dispatch = mock.Mock(wraps=adapter.dispatch)
        self.responses = [self.response('inspect', 1), self.response()]
        try:
            with mock.patch.object(self.runtime.os, 'replace', side_effect=tracked):
                self.assertEqual(self.run_worker(adapter), 0)
        finally:
            refused.set()
            closer.join(timeout=5)
        self.assertEqual(closed, [True])
        self.assertTrue(observed)
        self.assertTrue(all(code in (5, 32, 33) for code in observed))
        result = json.loads((self.request_path.parent / 'result.json').read_text())
        self.assertEqual(result['status'], 'done')
        self.assertTrue(result['complete'])
        adapter.dispatch.assert_called_once()

    def test_dispatch_journal_failure_cannot_be_relabelled_as_a_completed_tool(self):
        adapter=Adapter();adapter.dispatch=mock.Mock(return_value='effect must not execute')
        original=self.runtime.Journal.event
        def append(journal,kind,**fields):
            if kind=='tool_dispatch':raise OSError('synthetic append failure')
            return original(journal,kind,**fields)
        self.responses=[self.response('inspect',1),self.response()]
        with mock.patch.object(self.runtime.Journal,'event',append):
            self.assertNotEqual(self.run_worker(adapter),0)
        adapter.dispatch.assert_not_called()
        result=json.loads((self.request_path.parent/'result.json').read_text())
        self.assertEqual(result['status'],'error');self.assertFalse(result.get('complete'))
        self.assertEqual(json.loads((self.request_path.parent/'checkpoint.json').read_text())['next_boundary'],'tool_in_flight')

    def test_premature_final_never_resets_turn_budget(self):
        adapter = Adapter()
        adapter.completion_feedback = lambda request: 'Still unresolved'
        self.request['max_iters'] = 2
        self.runtime.atomic_json(self.request_path, self.request)
        self.responses = [self.response(text='incomplete'), self.response(text='incomplete'), self.response(text='budget exhausted')]
        self.assertEqual(self.run_worker(adapter), 0)
        result = json.loads((self.request_path.parent / 'result.json').read_text())
        self.assertFalse(result['complete'])
        self.assertEqual(result['iters_used'], 2)
        self.assertEqual(len(self.calls), 3)

    def test_default_and_zero_run_beyond_legacy_ceiling_with_real_journal(self):
        for name,limit in [('omitted',None),('zero',0)]:
            with self.subTest(limit=limit):
                path,request=self.make_request('unbounded-'+name)
                if limit is None:request.pop('max_iters')
                else:request['max_iters']=limit
                self.runtime.atomic_json(path,request)
                self.responses=[self.response('inspect',i) for i in range(45)]+[self.response()]
                self.assertEqual(self.run_worker(Adapter(),path,request),0)
                result=json.loads((path.parent/'result.json').read_text('utf-8'))
                checkpoint=json.loads((path.parent/'checkpoint.json').read_text('utf-8'))
                self.assertTrue(result['complete']);self.assertEqual(result['iters_used'],46)
                self.assertEqual(checkpoint['max_iters'],0)
                self.assertEqual(len(result['trace']),45)

    def test_unbounded_worker_still_obeys_owner_stop_after_legacy_ceiling(self):
        self.request['max_iters']=0
        self.runtime.atomic_json(self.request_path,self.request)
        adapter=Adapter();count=[0]
        def dispatch(*args):
            count[0]+=1
            if count[0]==41:self.allowed=False
            return 'completed fixture effect'
        adapter.dispatch=dispatch
        self.responses=[self.response('inspect',i) for i in range(45)]+[self.response()]
        self.assertEqual(self.run_worker(adapter),2)
        result=json.loads((self.request_path.parent/'result.json').read_text('utf-8'))
        self.assertEqual(result['status'],'stopped');self.assertEqual(count[0],41)

    def test_older_llm_without_assistant_helper_runs_and_checkpoints(self):
        del self.worker.llm.assistant_message
        self.responses = [self.response('inspect', 0), self.response(text='legacy complete')]
        self.assertEqual(self.run_worker(Adapter()), 0)
        result = json.loads((self.request_path.parent / 'result.json').read_text('utf-8'))
        self.assertEqual(result['status'], 'done')
        checkpoint = json.loads((self.request_path.parent / 'checkpoint.json').read_text('utf-8'))
        self.assertEqual(checkpoint['messages'][1]['role'], 'assistant')
        self.assertEqual(checkpoint['messages'][1]['content'][0]['type'], 'tool_use')

    def test_more_than_thirty_long_outputs_and_route_carry_survive(self):
        output = "кириллица🙂" * 2100
        adapter = Adapter()
        adapter.dispatch = lambda *args: output
        self.responses = [self.response("inspect", i) for i in range(35)] + [self.response()]
        self.assertEqual(self.run_worker(adapter), 0)
        result = json.loads((self.request_path.parent / "result.json").read_text("utf-8"))
        self.assertEqual(len(result["trace"]), 35)
        self.assertTrue(all(row["output"] == output for row in result["trace"]))
        checkpoint = json.loads((self.request_path.parent / "checkpoint.json").read_text("utf-8"))
        self.assertEqual(checkpoint["messages"][2]["content"][0]["content"], output)
        self.assertEqual(checkpoint["messages"][1]["provider_continuation"]["payload"], "signed-carry")
        self.assertEqual(checkpoint["max_iters"], 50)
        self.assertEqual(checkpoint["iteration"], 36)
        ref = result["trace"][0]["output_ref"]
        first = self.runtime.read_payload(self.request_path.parent, ref["sha256"], 0, 8000)
        second = self.runtime.read_payload(self.request_path.parent, ref["sha256"], first["next_offset"], 8000)
        self.assertEqual(first["text"] + second["text"], output[:16000])
        self.assertEqual(first["size_bytes"], len(output.encode("utf-8")))
        self.assertEqual(self.runtime.read_payload_full(self.request_path.parent, result["diff_ref"]), adapter.diff())
        page = self.runtime.read_events(self.request_path.parent, 0, 7)
        next_page = self.runtime.read_events(self.request_path.parent, page["next_after_seq"], 7)
        self.assertEqual(next_page["events"][0]["seq"], 8)
        self.assertTrue(page["has_more"])

    def test_kimi_signed_thinking_survives_worker_tool_roundtrip(self):
        think = {"type": "thinking", "thinking": "private reasoning", "signature": "signed+/="}
        redacted = {"type": "redacted_thinking", "data": "opaque+/="}
        first = self.response("inspect", 0)
        first.blocks = [think, redacted, *first.blocks]
        self.responses = [first, self.response()]
        with mock.patch.object(self.worker.llm, "SIGNED_THINKING_TYPES",
                               frozenset({"thinking", "redacted_thinking"}), create=True):
            self.assertEqual(self.run_worker(Adapter()), 0)
        replay = self.calls[1]["messages"][-2]
        self.assertEqual(replay["role"], "assistant")
        self.assertEqual(replay["content"], [think, redacted,
            {"type": "tool_use", "id": "call-0", "name": "inspect", "input": {"value": 0}}])
        self.assertNotIn("private reasoning", self.calls[1]["messages"][-1]["content"][0]["content"])

    def test_kimi_signed_thinking_survives_crash_and_explicit_resume(self):
        think = {"type": "thinking", "thinking": "private reasoning", "signature": "signed+/="}
        redacted = {"type": "redacted_thinking", "data": "opaque+/="}
        first = self.response("inspect", 0)
        first.blocks = [think, redacted, *first.blocks]
        self.responses = [first]
        adapter = Adapter()
        adapter.dispatch = mock.Mock(return_value="effect done once")
        save = self.runtime.Journal.save

        def crash_after_tools_ready(journal, boundary, phase, **fields):
            save(journal, boundary, phase, **fields)
            if boundary == "tools_ready" and journal.state.get("trace"):
                raise Interrupted()

        with mock.patch.object(self.worker.llm, "SIGNED_THINKING_TYPES",
                               frozenset({"thinking", "redacted_thinking"}), create=True), \
                mock.patch.object(self.runtime.Journal, "save", crash_after_tools_ready), \
                self.assertRaises(Interrupted):
            self.run_worker(adapter)
        checkpoint = json.loads((self.request_path.parent / "checkpoint.json").read_text("utf-8"))
        self.assertEqual(checkpoint["next_boundary"], "tools_ready")
        pending_assistant = checkpoint["pending"]["assistant"]
        self.assertEqual(pending_assistant["content"], [think, redacted, *first.blocks[2:]])
        self.authorize()
        self.responses = [self.response(text="resumed with exact signed history")]
        with mock.patch.object(self.worker.llm, "SIGNED_THINKING_TYPES",
                               frozenset({"thinking", "redacted_thinking"}), create=True):
            self.assertEqual(self.run_worker(adapter), 0)
        self.assertEqual(adapter.dispatch.call_count, 1)
        self.assertEqual(self.calls[-1]["messages"][-2], pending_assistant)
        self.assertEqual(self.calls[-1]["messages"][-1]["content"][0]["content"], "effect done once")

    def test_intent_and_exact_args_are_persisted_before_dispatch(self):
        adapter = Adapter()
        def dispatch(request, name, args):
            cp = json.loads((self.request_path.parent / "checkpoint.json").read_text("utf-8"))
            self.assertEqual(cp["next_boundary"], "tool_in_flight")
            events = list(self.runtime._events(self.request_path.parent))
            self.assertEqual(events[-2]["kind"], "tool_start")
            self.assertEqual(events[-1]["kind"], "tool_dispatch")
            self.assertEqual(json.loads(self.runtime.read_payload_full(
                self.request_path.parent, events[-1]["input_ref"])), args)
            return "effect completed"
        adapter.dispatch = dispatch
        self.responses = [self.response("inspect", 1), self.response()]
        self.assertEqual(self.run_worker(adapter), 0)

    def test_interrupted_unknown_tool_refuses_even_with_resume_receipt(self):
        adapter = Adapter()
        dispatch = mock.Mock(side_effect=Interrupted())
        adapter.dispatch = dispatch
        self.responses = [self.response("inspect", 1)]
        with self.assertRaises(Interrupted):
            self.run_worker(adapter)
        before = (self.request_path.parent / "checkpoint.json").read_bytes()
        info = self.authorize()
        self.assertFalse(info["safe"])
        self.assertEqual(self.run_worker(adapter), 2)
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual((self.request_path.parent / "checkpoint.json").read_bytes(), before)

    def _crash_after_result(self, *, before_checkpoint):
        adapter = Adapter()
        adapter.dispatch = mock.Mock(return_value="effect done once")
        self.responses = [self.response("inspect", 1)]
        save = self.runtime.Journal.save
        def crash(journal, boundary, phase, **fields):
            if boundary == "tools_ready" and journal.state.get("trace"):
                if not before_checkpoint:
                    save(journal, boundary, phase, **fields)
                raise Interrupted()
            return save(journal, boundary, phase, **fields)
        with mock.patch.object(self.runtime.Journal, "save", crash), self.assertRaises(Interrupted):
            self.run_worker(adapter)
        info = self.authorize()
        self.assertTrue(info["safe"])
        self.responses = [self.response(text="resumed from complete result")]
        self.assertEqual(self.run_worker(adapter), 0)
        self.assertEqual(adapter.dispatch.call_count, 1)
        self.assertEqual(self.calls[-1]["messages"][-1]["content"][0]["content"], "effect done once")
        return json.loads((self.request_path.parent / "result.json").read_text("utf-8"))

    def test_safe_checkpoint_continuation_does_not_repeat_tool(self):
        self.assertEqual(self._crash_after_result(before_checkpoint=False)["tool_calls"], 1)

    def test_result_event_before_checkpoint_is_reconciled_without_replay(self):
        self.assertEqual(self._crash_after_result(before_checkpoint=True)["tool_calls"], 1)

    def test_new_unit_continues_stopped_safe_transcript_and_preserves_old_result(self):
        adapter = Adapter()
        def dispatch(*args):
            self.allowed = False
            return "work before Pause"
        adapter.dispatch = dispatch
        self.responses = [self.response("inspect", 1)]
        self.assertEqual(self.run_worker(adapter), 2)
        old_result = (self.request_path.parent / "result.json").read_bytes()
        info = self.runtime.continuation_info(self.request_path.parent)
        self.assertTrue(info["safe"])
        path, request = self.make_request("agent-second", continuation_source={
            "unit_dir": str(self.request_path.parent), "generation": info["generation"],
            "checkpoint_sha256": info["checkpoint_sha256"]})
        self.authorize(path.parent, self.request_path.parent)
        self.allowed = True
        self.responses = [self.response(text="continued after explicit resume")]
        self.assertEqual(self.run_worker(adapter, path=path, request=request), 0)
        result = json.loads((path.parent / "result.json").read_text("utf-8"))
        self.assertEqual(result["trace"][0]["output"], "work before Pause")
        self.assertEqual((self.request_path.parent / "result.json").read_bytes(), old_result)

    def test_changed_checkpoint_or_missing_authority_refuses(self):
        self._crash_adapter_once()
        directory = self.request_path.parent
        self.assertTrue(self.runtime.continuation_info(directory)['safe'])
        original = (directory/'checkpoint.json').read_bytes()
        initial = json.loads(original)
        with contextlib.closing(self.runtime.Journal(directory)) as journal:
            with self.assertRaisesRegex(self.runtime.ContinuationRefused, 'receipt required'):
                journal.start(self.request, initial)
        self.authorize()
        cp = json.loads(original)
        cp["reply"] = "changed after authorization"
        self.runtime.atomic_json(directory / "checkpoint.json", cp)
        with contextlib.closing(self.runtime.Journal(directory)) as journal:
            with self.assertRaisesRegex(self.runtime.ContinuationRefused, 'checkpoint changed'):
                journal.start(self.request, initial)
        (directory/'checkpoint.json').write_bytes(original)
        adapter = Adapter()
        adapter.dispatch = mock.Mock(side_effect=AssertionError('completed tool replayed'))
        self.responses = [self.response(text='valid unchanged authorization')]
        self.assertEqual(self.run_worker(adapter), 0)
        adapter.dispatch.assert_not_called()

    def test_cross_unit_resume_refuses_damaged_settled_source_journal(self):
        self._crash_adapter_once()
        origin = self.request_path.parent
        info = self.runtime.continuation_info(origin)
        self.assertTrue(info['safe'])
        path = origin/'events.jsonl'
        original = path.read_bytes()
        initial = json.loads((origin/'checkpoint.json').read_text())
        prefix = original.splitlines(keepends=True)[0]
        self.assertGreater(initial['event_seq'], 1)
        for index, damaged in enumerate((original+b'{', original+b'{"seq":999999}\n', b'', prefix)):
            with self.subTest(corruption=index):
                path.write_bytes(original)
                target, request = self.make_request('agent-damaged-'+str(index), continuation_source={
                    'unit_dir':str(origin), 'generation':info['generation'],
                    'checkpoint_sha256':info['checkpoint_sha256']})
                self.authorize(target.parent, origin)
                path.write_bytes(damaged)
                with self.assertRaisesRegex(self.runtime.ContinuationRefused, 'journal'):
                    self.runtime.continuation_info(origin)
                with contextlib.closing(self.runtime.Journal(target.parent)) as journal:
                    with self.assertRaisesRegex(self.runtime.ContinuationRefused, 'journal'):
                        journal.start(request, initial)
                self.assertFalse((target.parent/'checkpoint.json').exists())
        path.write_bytes(original)

    def test_same_unit_resume_refuses_valid_journal_prefix_below_checkpoint(self):
        self._crash_adapter_once()
        directory = self.request_path.parent
        self.authorize()
        checkpoint = (directory/'checkpoint.json').read_bytes()
        initial = json.loads(checkpoint)
        path = directory/'events.jsonl'
        prefix = path.read_bytes().splitlines(keepends=True)[0]
        self.assertGreater(initial['event_seq'], 1)
        path.write_bytes(prefix)
        with contextlib.closing(self.runtime.Journal(directory)) as journal:
            with self.assertRaisesRegex(self.runtime.ContinuationRefused, 'journal'):
                journal.start(self.request, initial)
        self.assertEqual(path.read_bytes(), prefix)
        self.assertEqual((directory/'checkpoint.json').read_bytes(), checkpoint)
        self.assertTrue((directory/'resume.json').is_file())

    def test_pause_during_final_diff_cannot_publish_success(self):
        adapter = Adapter()
        def diff():
            self.allowed = False
            return "diff observed before final publication"
        adapter.diff = diff
        self.responses = [self.response()]
        self.assertEqual(self.run_worker(adapter), 2)
        result = json.loads((self.request_path.parent / "result.json").read_text("utf-8"))
        self.assertEqual(result["status"], "stopped")
        self.assertNotIn("complete", result)

    def test_partial_transport_response_retained_without_retry(self):
        partial = self.response("run", 99)
        error = self.worker.llm.BrokenChannelError("partial channel result")
        error.partial = partial
        adapter = Adapter()
        adapter.dispatch = mock.Mock(return_value="never dispatch partial")
        self.responses = [error, self.response()]
        with mock.patch.dict("os.environ", {"PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}):
            self.assertEqual(self.run_worker(adapter), 2)
        adapter.dispatch.assert_not_called()
        events = list(self.runtime._events(self.request_path.parent))
        receipt = next(row for row in events if row["kind"] == "model_transport_error")
        self.assertFalse(receipt["retry"])
        self.assertEqual(len(self.calls),1)
        self.assertTrue(receipt["partial_not_dispatched"])
        retained = json.loads(self.runtime.read_payload_full(self.request_path.parent, receipt["output_ref"]))
        self.assertEqual(retained["blocks"], partial.blocks)
        self.assertEqual(retained["assistant"]["provider_continuation"]["payload"], "signed-carry")

    def test_pause_during_transport_retry_delay_prevents_another_provider_call(self):
        error=self.worker.llm.BrokenChannelError("request explicitly refused before admission")
        error.request_not_admitted=True
        self.responses = [error, self.response()]
        adapter = Adapter()
        adapter.dispatch = mock.Mock()
        def pause_owner(_delay):
            self.allowed = False
        with mock.patch.object(self.worker.time, "sleep", side_effect=pause_owner):
            self.assertEqual(self.run_worker(adapter), 2)
        self.assertEqual(len(self.calls), 1)
        adapter.dispatch.assert_not_called()
        result = json.loads((self.request_path.parent / "result.json").read_text("utf-8"))
        self.assertEqual(result["status"], "stopped")

    def test_received_provider_output_is_retained_without_worker_retry(self):
        partial = self.response("run", 99)
        error = self.worker.llm.TornStreamError("opaque output without visible answer")
        error.partial = partial
        adapter = Adapter()
        adapter.dispatch = mock.Mock()
        self.responses = [error, self.response()]
        self.assertEqual(self.run_worker(adapter), 2)
        self.assertEqual(len(self.calls), 1)
        adapter.dispatch.assert_not_called()
        receipt = next(row for row in self.runtime._events(self.request_path.parent)
                       if row["kind"] == "model_transport_error")
        self.assertFalse(receipt["retry"])
        retained = json.loads(self.runtime.read_payload_full(self.request_path.parent, receipt["output_ref"]))
        self.assertEqual(retained["assistant"]["provider_continuation"]["payload"], "signed-carry")

    def test_unknown_model_boundary_never_replays_provider_call(self):
        self.responses = [Interrupted()]
        with self.assertRaises(Interrupted):
            self.run_worker(Adapter())
        info = self.authorize()
        self.assertFalse(info["safe"])
        self.assertEqual(info["next_boundary"], "model_in_flight")
        self.assertEqual(self.run_worker(Adapter()), 2)
        self.assertEqual(len(self.calls), 1)

    def test_changed_adapter_refuses_without_rewriting_checkpoint(self):
        self._crash_adapter_once()
        before = (self.request_path.parent / "checkpoint.json").read_bytes()
        self.authorize()
        changed = Adapter()
        changed.tools = [{"name": "extra-tool"}]
        self.assertEqual(self.run_worker(changed), 2)
        self.assertEqual((self.request_path.parent / "checkpoint.json").read_bytes(), before)
        self.assertTrue((self.request_path.parent / "resume.json").exists())

    def _crash_adapter_once(self):
        adapter = Adapter()
        self.responses = [self.response("inspect", 1)]
        save = self.runtime.Journal.save
        def crash(journal, boundary, phase, **fields):
            save(journal, boundary, phase, **fields)
            if boundary == "tools_ready" and journal.state.get("trace"):
                raise Interrupted()
        with mock.patch.object(self.runtime.Journal, "save", crash), self.assertRaises(Interrupted):
            self.run_worker(adapter)

    def test_terminal_redelivery_never_restarts_model(self):
        self.responses = [self.response()]
        self.assertEqual(self.run_worker(Adapter()), 0)
        old = (self.request_path.parent / "result.json").read_bytes()
        self.assertEqual(self.run_worker(Adapter()), 0)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual((self.request_path.parent / "result.json").read_bytes(), old)

    def test_exclusive_adapter_tools_even_for_worker_role(self):
        self.responses = [self.response("run", 1)]
        adapter = Adapter()
        adapter.dispatch = mock.Mock()
        self.assertEqual(self.run_worker(adapter), 2)
        self.assertEqual([row["name"] for row in self.calls[0]["tools"]], ["inspect"])
        self.assertEqual(len(adapter.tools), 1)
        adapter.dispatch.assert_not_called()
        with self.assertRaises(ValueError):
            self.run_worker(adapter, reviewer=adapter)

    def test_payload_corruption_and_torn_events_are_explicit_errors(self):
        self.responses = [self.response()]
        self.assertEqual(self.run_worker(Adapter()), 0)
        directory = self.request_path.parent
        result = json.loads((directory / "result.json").read_text("utf-8"))
        sha = result["diff_ref"]["sha256"]
        (directory / "payloads" / (sha + ".txt")).write_text("altered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.runtime.read_payload(directory, sha)
        with (directory / "events.jsonl").open("ab") as stream:
            stream.write(b'{"seq":')
        with self.assertRaisesRegex(ValueError, "incomplete"):
            list(self.runtime._events(directory))
        with self.assertRaises(ValueError):
            self.runtime.read_payload(directory, "../not-a-sha")

    def test_writer_lock_refuses_simultaneous_writer(self):
        first = self.runtime.Journal(self.request_path.parent)
        try:
            with self.assertRaises(self.runtime.ContinuationRefused):
                self.runtime.Journal(self.request_path.parent)
        finally:
            first.close()
        second = self.runtime.Journal(self.request_path.parent)
        second.close()

    def test_actual_snapshot_reviewer_keyword_is_compatible(self):
        source_root = os.environ.get('HELENE_TEST_SOURCE_ROOT')
        app = (Path(source_root) if source_root else ROOT) / "desk" / "localharness"
        if not (app / "self_review.py").is_file():
            app = CORE.parent / "app" / "localharness"
        if not (app / "self_review.py").is_file():
            self.skipTest("App-owned reviewer is absent from this candidate-only source layout")
        # Exercise the actual package import, including its sibling modules.
        # Loading only two files as unrelated top-level modules concealed the
        # package's dependency contract once the merge inspector was extracted.
        import importlib
        with mock.patch.object(sys, 'path', [str(app.parent), *sys.path]):
            review_module = importlib.import_module('localharness.self_review')
            adapter_module = importlib.import_module('localharness.self_review_worker')
        frozen = self.base / "frozen"
        frozen.mkdir()
        content = b"- old\n+ new\n"
        (frozen / "changes.diff").write_bytes(content)
        subject = {"manifest": [{"path": "changes.diff", "sha256": hashlib.sha256(content).hexdigest(),
                                  "size": len(content)}], "gaps": []}
        raw = json.dumps(subject).encode("utf-8")
        (frozen / "subject.json").write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        review_module.validate_snapshot(frozen, sha)
        reviewer = adapter_module.SnapshotReviewer({"root": str(frozen), "subject_sha256": sha})
        self.request["role"] = "reviewer"
        self.runtime.atomic_json(self.request_path, self.request)
        self.responses = [self.response("inspect", 1), self.response(text='{"verdict":"clear"}')]
        self.assertEqual(self.run_worker(reviewer=reviewer), 0)
        result = json.loads((self.request_path.parent / "result.json").read_text("utf-8"))
        self.assertEqual(result["subject_sha256"], sha)
        self.assertTrue(result["snapshot_verified"])
        self.assertEqual(self.calls[0]["framework"], "fake")
        self.assertEqual([row["name"] for row in self.calls[0]["tools"]], ["inspect"])


if __name__ == "__main__":
    unittest.main()
