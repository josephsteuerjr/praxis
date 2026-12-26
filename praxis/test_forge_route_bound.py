"""Frozen critic route at actual SDK admission; no network or child process."""
import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import forge_usage
import forge_wire
import forge_worker
import llm
import run_context


MODEL = "shared-critic-fixture"
ENDPOINT = "https://certified.invalid/v1/"
BOUND = dict(model=MODEL, endpoint_sha256=hashlib.sha256(ENDPOINT.encode()).hexdigest(),
             certificate="test only", method="openai-utf8-upper-v1", route_limit=32000,
             reserve=1024, fixed=48, per_message=4, per_tool=12, extra_bytes=512)


class BoundRoute(unittest.TestCase):
    def setUp(self):
        self.cfg = {"roles": {"voice": {"framework": "anthropic", "model": MODEL,
                                        "reasoning_effort": "low"}}, "frameworks": {}}
        self.catalogs = {"anthropic": [MODEL], "openai": [MODEL]}
        self.sdk = Mock()
        self.sdk.base_url = ENDPOINT
        self.sdk.with_options.return_value = self.sdk
        self.create = self.sdk.chat.completions.create
        self.create.return_value = SimpleNamespace(model=MODEL, choices=[SimpleNamespace(
            message=SimpleNamespace(content="fixture answer", tool_calls=[]), finish_reason="stop")])
        self.request = dict(role="reviewer", self_review={"fixture": True}, model="",
                            task_id="code-aaaaaaaa", id="agent-bbbbbbbb")
        self.path = Path("test-task/agents/agent-bbbbbbbb/request.json")
        self.enterContext(patch.dict(os.environ, PRAXIS_REVIEW_BOUND_V1=json.dumps(BOUND)))
        self.enterContext(run_context.bind_run(None))
        self.enterContext(patch.object(llm, "_config", side_effect=self.config))
        self.available = self.enterContext(patch.object(llm, "_available_models", side_effect=self.catalogs.__getitem__))
        self.client = self.enterContext(patch.object(llm, "_client_for", side_effect=self.client_for))
        self.enterContext(patch.object(llm, "_STATE", copy.deepcopy(llm._STATE)))
        for name in ("_endpoint_hold", "_brain_note", "_usage_add", "_call_trace"):
            self.enterContext(patch.object(llm, name, return_value=None))
        self.enterContext(patch.object(forge_worker, "_control"))
        self.enterContext(patch.object(forge_usage, "record"))

    def config(self):
        return llm._BOUND_PROVIDER_CONFIG.get() or self.cfg

    def client_for(self, framework):
        self.assertEqual(framework, "openai", "critic must not reach the Anthropic SDK")
        return self.sdk

    def dispatch_critic(self):
        req = self.request
        journal = Mock()
        journal.state = dict(generation="g", iteration=1, review_policy=forge_wire.policy(llm, req),
                             route_identity=forge_worker._route_identity(req))
        journal.save.side_effect = lambda boundary, _phase, **data: journal.state.update(next_boundary=boundary, **data)
        journal.payload.side_effect = lambda body: {"captured": body}
        response = forge_worker._chat_with_transport_retry(
            req, request_path=self.path, system="Frozen fixture",
            messages=[{"role": "user", "content": "Inspect this text."}], tools=None,
            logical_iteration=2, call_options={"max_tokens": BOUND["reserve"]}, journal=journal)
        return response, journal

    def test_implicit_and_explicit_critic_use_openai_when_both_catalogs_match(self):
        for requested in ("", MODEL):
            with self.subTest(requested=requested):
                self.request["model"] = requested
                self.create.reset_mock()
                answer, journal = self.dispatch_critic()
                self.create.assert_called_once()
                kw = self.create.call_args.kwargs
                self.assertEqual((kw["model"], kw["max_tokens"]), (MODEL, BOUND["reserve"]))
                self.assertEqual(journal.state["provider_binding"], {"framework": "openai", "model": MODEL})
                self.assertEqual(answer.provider_observation["served_model"], MODEL)
                receipt = answer.provider_observation["review_wire"]
                self.assertEqual(json.loads(receipt["request_ref"]["captured"]), kw)

    def test_anthropic_only_match_does_not_dispatch(self):
        self.catalogs["openai"] = []
        with self.assertRaises(forge_worker.WorkerRouteChanged):
            self.dispatch_critic()
        self.client.assert_not_called()
        self.create.assert_not_called()

    def test_actual_sdk_endpoint_mismatch_does_not_dispatch(self):
        self.sdk.base_url = "https://certified.invalid/other/"
        with self.assertRaisesRegex(forge_wire.BudgetError, "actual endpoint outside review policy"):
            self.dispatch_critic()
        self.client.assert_called_once_with("openai")
        self.create.assert_not_called()

    def test_live_voice_option_change_after_preliminary_admission_does_not_dispatch(self):
        def changed_client(framework):
            self.cfg["roles"]["voice"]["reasoning_effort"] = "high"
            self.assertEqual(self.config()["roles"]["voice"]["reasoning_effort"], "low")
            return self.client_for(framework)

        self.client.side_effect = changed_client
        with self.assertRaisesRegex(forge_worker.WorkerRouteChanged, "before admission"):
            self.dispatch_critic()
        self.client.assert_called_once_with("openai")
        self.create.assert_not_called()

    def test_ordinary_and_unsealed_forge_routes_keep_voice_tie_break(self):
        self.assertEqual(llm._resolve_requested_model("voice", MODEL), ("anthropic", MODEL))
        with llm.bind_provider_admission(lambda *_: None):
            self.assertEqual(llm._resolve_requested_model("voice", MODEL), ("anthropic", MODEL))


class MeshToolWire(unittest.TestCase):
    def test_strict_wire_exposes_model_and_result_hash_and_preserves_coordinator_target(self):
        wire = llm.tools_to_openai([forge_worker.MESH_TOOL])[0]["function"]["parameters"]
        self.assertFalse(wire["additionalProperties"])
        for field in ("model", "result_sha256", "target"):
            self.assertIn(field, wire["required"])
            self.assertEqual({variant["type"] for variant in wire["properties"][field]["anyOf"]},
                             {"string", "null"})
        req = dict(task_id="code-aaaaaaaa", id="agent-bbbbbbbb", role="scout", mesh_version=1,
                   node_id="scout", _verified_request_path="test-task/request.json")
        with patch.object(forge_worker.forge, "mesh_command", return_value='{"state":"sent"}') as handler:
            forge_worker._dispatch(req, "mesh", {"action": "send", "target": "", "message": "coordinator",
                                                "model": None, "result_sha256": None}, mesh_call=(1, "call-a"))
        self.assertEqual(handler.call_args.args[1:3], ("send", {"target": "", "message": "coordinator"}))


if __name__ == "__main__":
    unittest.main()
