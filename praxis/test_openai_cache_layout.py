"""Synthetic SDK boundary, transcript fidelity and frozen Forge wire replay."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import forge_wire
import llm


FLAG = "PRAXIS_OPENAI_CACHE_LAYOUT"
MODEL = "fixture-gpt"
STABLE = "Private fixture persona.\n\n"
SYSTEM = [{"type": "text", "text": STABLE, "cache_control": {"type": "ephemeral"}},
          {"type": "text", "text": "audience_key=owner\nSTATE=1"}]
MESSAGES = [
    {"role": "user", "content": "fixture opening"},
    {"role": "assistant", "content": [{"type": "tool_use", "id": "call_a", "name": "inspect",
                                         "input": {"query": "find exact evidence"}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_a",
                                    "content": "private fixture evidence"}]},
]
TOOLS = [{"name": "inspect", "description": "Read a fixture", "input_schema": {
    "type": "object", "properties": {"query": {"type": "string"}}}}]


def openai_usage(cached=None):
    usage = {"prompt_tokens": 30, "completion_tokens": 7}
    if cached is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return usage


class Client:
    def __init__(self, base_url="http://fixture-relay.invalid/v1/", response=None):
        self.base_url = base_url
        self.response = response
        self.chat = NS(completions=self)
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        if isinstance(self.response, Exception):
            raise self.response
        if self.response is not None:
            return self.response
        return NS(model=MODEL, usage=openai_usage(0), choices=[NS(finish_reason="stop",
                  message=NS(content="A valid fixture answer.", tool_calls=[]))])


def call(cli, *, system=SYSTEM, messages=MESSAGES, tools=TOOLS, reserve=64):
    return llm._call_openai(cli, MODEL, system=system, messages=messages, tools=tools,
                            max_tokens=reserve, thinking=None)


class BoundaryTests(unittest.TestCase):
    def test_exact_off_on_off_wire_and_route_contract(self):
        for endpoint, field in (("http://fixture-relay.invalid/v1/", "max_tokens"),
                                ("https://api.openai.com/v1/", "max_completion_tokens")):
            with self.subTest(endpoint=endpoint):
                cli = Client(endpoint)
                for flag in ("", "split-v1", "unrecognized"):
                    with patch.dict(os.environ, {FLAG: flag}):
                        call(cli)
                legacy, split, rolled_back = cli.calls
                self.assertEqual(legacy, rolled_back)
                self.assertEqual(legacy["messages"][0], {"role": "system", "content": llm.system_text(SYSTEM)})
                self.assertEqual(split["messages"][:2], [
                    {"role": "system", "content": SYSTEM[0]["text"]},
                    {"role": "system", "content": SYSTEM[1]["text"]}])
                self.assertEqual(split["messages"][2:], legacy["messages"][1:])
                self.assertEqual([msg["role"] for msg in split["messages"]],
                                 ["system", "system", "user", "assistant", "tool"])
                self.assertEqual({k: v for k, v in split.items() if k != "messages"},
                                 {k: v for k, v in legacy.items() if k != "messages"})
                self.assertEqual(set(split["extra_body"]), {"prompt_cache_key"})
                self.assertEqual(split[field], 64)
                self.assertNotIn("cache_control", json.dumps(split))

    def test_legacy_string_and_anthropic_keep_original_shapes(self):
        cli = Client()
        with patch.dict(os.environ, {FLAG: "split-v1"}):
            call(cli, system="original single system")
            call(cli, system="")
            anth = NS(model=MODEL, usage=NS(input_tokens=12, output_tokens=2),
                      stop_reason="end_turn", content=[NS(type="text", text="answer")])
            with patch.object(cli, "messages", cli, create=True), patch.object(cli, "create", return_value=anth) as send:
                llm._call_anthropic(cli, MODEL, system=SYSTEM, messages=MESSAGES, tools=None,
                                    max_tokens=64, thinking=None)
            self.assertEqual(send.call_args.kwargs["system"], SYSTEM)
        self.assertEqual(cli.calls[0]["messages"][0], {"role": "system", "content": "original single system"})
        self.assertEqual(cli.calls[1]["messages"][0], MESSAGES[0])

    def test_probe_checks_actual_sdk_prefix_and_preserves_no_text(self):
        cli = Client()
        moved = copy.deepcopy(SYSTEM)
        moved[1]["text"] = "audience_key=owner\nSTATE=97; latest turn, agenda and barrier changed"
        with patch.dict(os.environ, {FLAG: "split-v1"}):
            a = call(cli).provider_observation["request_cache"]
            b = call(cli, system=moved).provider_observation["request_cache"]
            c = call(cli, system=moved, tools=[]).provider_observation["request_cache"]
        with patch.dict(os.environ, {FLAG: ""}):
            legacy = call(cli, system=moved).provider_observation["request_cache"]
        for p, q in ((a, b), (a, c), (a, legacy)):
            self.assertEqual(p["stable_system_sha256"], q["stable_system_sha256"])
            self.assertEqual(p["affinity_sha256"], q["affinity_sha256"])
            self.assertNotEqual(p["request_sha256"], q["request_sha256"])
        self.assertEqual(a["system_message_sha256"][0], b["system_message_sha256"][0])
        self.assertNotEqual(a["system_message_sha256"][1], b["system_message_sha256"][1])
        self.assertEqual(a["prefix_sha256"], b["prefix_sha256"])
        self.assertNotEqual(b["prefix_sha256"], c["prefix_sha256"])
        self.assertNotEqual(b["prefix_sha256"], legacy["prefix_sha256"])
        self.assertEqual(a["cached_tokens"], 0)
        self.assertEqual(a["prompt_tokens"], 30)
        self.assertNotIn("fixture", json.dumps([a, b, c, legacy]).lower())
        self.assertEqual([a["system_messages"], legacy["system_messages"]], [2, 1])

    def test_trace_distinguishes_zero_unknown_and_does_not_invent_failure_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "llm_calls.jsonl"
            rc = {"framework": "openai", "model": MODEL, "fallback_model": ""}
            missing = NS(model=MODEL, choices=[NS(finish_reason="stop", message=NS(content="ok", tool_calls=[]))],
                         usage=openai_usage())
            clients = [Client(), Client(response=missing), Client(response=TimeoutError("fixture"))]
            with (patch.object(llm, "_config", return_value={"roles": {"voice": rc}}),
                  patch.object(llm, "_resolve_model", return_value=MODEL),
                  patch.object(llm, "_endpoint_hold", return_value=None),
                  patch.object(llm, "_usage_add"), patch.object(llm, "_brain_note"),
                  patch.object(llm, "_note_truncation"), patch.object(llm, "_CALL_TRACE", path),
                  patch.object(llm, "_client_for", side_effect=clients)):
                for _ in range(2):
                    llm.chat("voice", system=SYSTEM, messages=MESSAGES)
                with self.assertRaises(TimeoutError):
                    llm.chat("voice", system=SYSTEM, messages=MESSAGES)
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["request_cache"]["cached_tokens"] for r in rows], [0, None, None])
            self.assertEqual([r["request_cache"]["prompt_tokens"] for r in rows], [30, 30, None])
            self.assertEqual([r["ok"] for r in rows], [True, True, False])

    def test_warm_worker_uses_callers_flag_without_new_sdk_fields(self):
        import model_step
        import run_context

        cli = Client()
        kwargs = dict(system=SYSTEM, messages=MESSAGES, tools=TOOLS, max_tokens=64, thinking=None)
        with (patch.object(run_context, "current_run", return_value=NS()),
              patch.object(model_step, "call") as ipc,
              patch.object(llm, "os", NS(environ={}, getenv={FLAG: "split-v1"}.get)),
              patch.object(llm, "_config", return_value={})):
            llm._call("openai", MODEL, _resolved=True, **kwargs)
        transported = ipc.call_args.args[2]
        self.assertEqual(transported["_cache_layout"], "split-v1")
        with patch.dict(os.environ, {FLAG: ""}):
            llm._call_openai(cli, MODEL, **transported)
        self.assertEqual(cli.calls[-1]["messages"][1]["role"], "system")
        self.assertNotIn("_cache_layout", cli.calls[-1])


class StreamTests(unittest.TestCase):
    def test_missing_and_explicit_zero_follow_same_rule_as_completion(self):
        def finish():
            return NS(choices=[NS(finish_reason="stop", delta=NS(content="answer", tool_calls=[]))])

        def parse(*samples):
            cli = Client(response=iter([finish(), *(NS(choices=[], usage=u) for u in samples)]))
            return call(cli)

        unknown = parse(openai_usage())
        self.assertNotIn("cache_read", unknown.usage)
        self.assertIsNone(unknown.provider_observation["request_cache"]["cached_tokens"])
        zero = parse(openai_usage(17), openai_usage(0), {})
        self.assertEqual(zero.usage, {"schema": llm.USAGE_SCHEMA, "in": 30, "out": 7, "cache_read": 0})
        self.assertEqual(call(Client()).usage, zero.usage)
        hit = parse(NS(prompt_tokens=30, prompt_tokens_details=NS(cached_tokens=17)), {"completion_tokens": 7})
        self.assertEqual(hit.usage, {"schema": llm.USAGE_SCHEMA, "in": 13, "out": 7, "cache_read": 17})

    def test_partial_sse_cache_usage_does_not_change_retry_admission(self):
        # A late compatibility trailer can reset cache_read to zero; it cannot
        # erase previously observed completion tokens and authorize replay.
        def stream():
            yield NS(choices=[], usage=openai_usage(3))
            yield NS(choices=[], usage={"completion_tokens": 0, "prompt_tokens_details": {"cached_tokens": 0}})
        with self.assertRaises(llm.TornStreamError) as raised:
            call(Client(response=stream()))
        self.assertEqual(raised.exception.request_cache["cached_tokens"], 0)
        self.assertEqual(raised.exception.partial.usage["out"], 7)

    def test_string_output_counter_blocks_empty_retry_without_inventing_usage(self):
        cli = Client(response=iter([NS(choices=[], usage={"completion_tokens": "7"})]))
        with self.assertRaises(llm.TornStreamError) as raised:
            call(cli)
        self.assertNotIn("out", raised.exception.partial.usage)
        self.assertIsNone(raised.exception.request_cache["output_tokens"])


class ForgeAdmissionTests(unittest.TestCase):
    def test_shared_body_exact_budget_guard_and_receipt_after_toggle(self):
        cli = Client()
        endpoint = hashlib.sha256(cli.base_url.encode()).hexdigest()
        configured = dict(route_limit=65000, reserve=64, fixed=12, per_message=3, per_tool=2,
                          extra_bytes=256, model=MODEL, method=forge_wire.RELAY_METHOD,
                          certificate="fixture-v1", endpoint_sha256=endpoint)
        for width in ("", "split-v1"):
            with self.subTest(layout=width), patch.dict(os.environ, {
                    FLAG: width, "PRAXIS_REVIEW_BOUND_V1": json.dumps(configured), "PRAXIS_CACHE_KEY": "on"}):
                policy = forge_wire.policy(llm, {"model": MODEL})
                original = dict(policy=policy, system=SYSTEM, messages=MESSAGES, tools=TOOLS)
                checked = {}
                journal = NS(state={"next_boundary": "model_in_flight"}, save=lambda *a, **k: None,
                             payload=lambda text: dict(sha256=hashlib.sha256(text.encode()).hexdigest(),
                                                       size_bytes=len(text.encode())))
                probe = forge_wire.Probe(llm, {"model": MODEL}, journal, original,
                                         lambda: checked.update(calls_before=len(cli.calls)))
                with llm.bind_provider_admission(NS(review_wire=probe)):
                    out = call(cli, reserve=policy["reserve"])
                probe.attach(out)
                self.assertEqual(checked["calls_before"], len(cli.calls) - 1)
                kw = cli.calls[-1]
                receipt = out.provider_observation["review_wire"]
                self.assertEqual("cache_layout" in receipt, bool(width))
                self.assertEqual(receipt["input_bound"], forge_wire._bound(policy, kw))
                swapped = copy.deepcopy(kw)
                swapped["messages"][0]["content"] += " tampered"
                with self.assertRaisesRegex(forge_wire.BudgetError, "differs"):
                    forge_wire._verify(llm, policy, swapped, original)
                body = forge_wire._body(llm, policy, SYSTEM, MESSAGES, TOOLS)
                body["max_completion_tokens"] = policy["reserve"]
                edge = forge_wire._bound(policy, body) + policy["reserve"] + policy["extra_bytes"]
                self.assertTrue(forge_wire.fits(llm, dict(policy, limit=edge), SYSTEM, MESSAGES, TOOLS))
                self.assertFalse(forge_wire.fits(llm, dict(policy, limit=edge - 1), SYSTEM, MESSAGES, TOOLS))
                with patch.dict(os.environ, {FLAG: "" if width else "split-v1"}):
                    forge_wire.check_receipt(Path("synthetic"), policy, out.provider_observation, original,
                                             raw=lambda _: forge_wire._json(kw).encode())
