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
import model_step
import appetite
import usage_cost
import frame_language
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
                  patch.object(llm, "NET_RETRIES", 0),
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


class EditionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, PRAXIS_TEST='1'))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.trace = folder / 'llm_calls.jsonl'
        self.enterContext(patch.object(llm, '_CALL_TRACE', self.trace))
        self.enterContext(patch.object(llm, 'USAGE_PATH', folder / 'usage.json'))
        self.enterContext(patch.object(llm, '_STATE', copy.deepcopy(llm._STATE)))
        self.enterContext(patch.object(llm, '_MODELS_CACHE', {}))
        for name in ('_journal', '_brain_note', '_note_truncation'):
            self.enterContext(patch.object(llm, name))
        self.enterContext(patch.object(llm, '_endpoint_hold', return_value=None))
        self.enterContext(patch.object(llm, 'NET_RETRIES', 0))
        self.route = dict(provider='relay', protocol='openai', base_url='https://relay.invalid/v1',
                          api_key='private-fixture', api_mode='chat_completions')
        self.rc = dict(model=MODEL, framework='one', service_tier='priority',
                       fallback_framework='other', fallback_model='backup')
        self.profiles = {'one': self.route, 'other': dict(self.route)}
        self.enterContext(patch.object(llm, '_config', return_value={
            'roles': {'voice': self.rc}, 'frameworks': self.profiles}))

    def test_fast_fallback_at_actual_sdk_boundary(self):
        for change, advertised, expected in [({}, None, 'priority'), ({}, [], None),
                ({'api_key':'separate-account'}, None, None), ({'base_url':'https://two.invalid/v1'}, None, None),
                ({'provider':'compatible'}, None, None)]:
            with self.subTest(changed=list(change), advertised=advertised):
                spare = dict(self.route, **change)
                self.profiles['other'] = spare
                primary = Client(response=TimeoutError('offline'))
                fallback = Client()
                llm._MODELS_CACHE.clear()
                if advertised is not None:
                    llm._MODELS_CACHE['other'] = dict(binding=llm._catalog_binding('other', spare),
                        expires=llm._time.time()+60, models={'backup': {'service_tiers': advertised,
                                                                        'additional_speed_tiers': ['fast']}})
                with patch.object(llm, '_client_for', side_effect={'one':primary,'other':fallback}.get):
                    out = llm.chat('voice', messages=MESSAGES)
                self.assertEqual([x.get('service_tier') for x in primary.calls + fallback.calls], ['priority', expected])
                self.assertEqual((out.account_route, out.service_tier_requested), ('other', expected))
                rows = [json.loads(x) for x in self.trace.read_text('utf8').splitlines()][-2:]
                self.assertEqual([r['service_tier_requested'] for r in rows], ['priority', expected])
                self.assertEqual([r['request_cache']['cached_tokens'] for r in rows], [None, 0])
                self.assertEqual(rows[1]['measured']['cache_read'], 0)
                self.assertNotIn('private-fixture', repr(rows))
                self.assertNotIn('fixture opening', repr(rows))
                self.assertTrue(rows[1]['fallback'])

    def test_override_does_not_inherit_speed(self):
        cli = Client()
        with patch.object(llm, '_client_for', return_value=cli):
            llm.chat('voice', messages=MESSAGES, framework='other', model='override')
            self.assertNotIn('service_tier', cli.calls[-1])
            self.profiles['other']['provider'] = 'compatible'
            with self.assertRaises(ValueError):
                llm.chat('voice', messages=MESSAGES, framework='other', model='override', service_tier='fast')
            self.assertEqual(len(cli.calls), 1)

    def test_cache_subset_and_raw_types(self):
        for value in [31, -1, True, '7', 1.5, None]:
            with self.subTest(value=value):
                usage = llm._openai_usage(llm._openai_usage_values(openai_usage(value)))
                self.assertEqual(usage, {'schema':llm.USAGE_SCHEMA, 'in':30})
        usage = llm._openai_usage(llm._openai_usage_values(None))
        self.assertNotIn('in', usage)
        self.assertNotIn('cache_read', usage)

    def test_torn_responses_cache_survives_error_ipc(self):
        events = [NS(type='response.in_progress', response={'usage': {'input_tokens':30, 'output_tokens':7,
                    'input_tokens_details':{'cached_tokens':17}}}),
                  NS(type='response.failed', response={'status':'failed','output':[], 'usage': {
                    'output_tokens':0, 'input_tokens_details':{'cached_tokens':0}}})]
        cli = NS(responses=NS(create=lambda **kw: iter(events)))
        with self.assertRaises(llm.TornStreamError) as c:
            llm._call_responses(cli, MODEL, system=SYSTEM, messages=MESSAGES, tools=None, max_tokens=48, thinking=None)
        with self.assertRaises(llm.TornStreamError) as ipc:
            model_step._raise(json.loads(json.dumps(model_step._error(c.exception))))
        self.assertEqual(ipc.exception.request_cache['cached_tokens'], 0)
        self.assertEqual(ipc.exception.request_cache['output_tokens'], 7)
        self.assertEqual(ipc.exception.request_cache['prompt_tokens'], 30)
        self.assertNotIn('private fixture', repr(ipc.exception.request_cache))

    def test_bundled_openai_sdk_must_not_coerce_cache_strings(self):
        import openai
        import httpx
        wire = getattr(openai._base_client, 'httpx2', httpx)
        for value in ['7', True, 0, 8]:
            data = dict(id='c', created=1, model=MODEL, object='chat.completion.chunk',
                choices=[dict(index=0, delta={'content':'okay'}, finish_reason='stop')],
                usage=dict(openai_usage(value), total_tokens=37))
            def respond(req):
                return wire.Response(200, headers={'content-type':'text/event-stream'},
                    content=('data: '+json.dumps(data)+'\n\ndata: [DONE]\n\n').encode())
            with wire.Client(transport=wire.MockTransport(respond), trust_env=False) as http, \
                 llm._openai_client(api_key='fixture', base_url='https://one.invalid/v1', http_client=http) as cli:
                result = call(cli)
            self.assertEqual(result.usage.get('cache_read'), value if type(value) is int else None)

    def test_numbered_pledge_is_not_a_cap_or_complete_price(self):
        for model in ('known', 'missing'):
            llm._usage_add('voice', {'in':500000, 'cache_read':0, 'out':0}, model=model)
        prices = {'known':{'in_per_1m':1}}
        state = dict(mode='pledged', promise={'daily_cost':1}, external_provider_boundary='absent')
        with patch.object(llm, 'pricing', return_value=prices), patch.object(appetite, '_load', return_value=state):
            self.assertIsNone(appetite.estimated_cost_today())
            self.assertIsNone(appetite.background_hold())
            self.assertEqual(appetite.observed_today()['cost_coverage']['subtotal'], .5)
            for lang in frame_language.LANGUAGES:
                with frame_language.use(lang):
                    self.assertIn('0.5', appetite.promise_line())
                    self.assertIn('0.5', appetite.state_line())
            prices['missing'] = {'in_per_1m':3}
            self.assertEqual(appetite.estimated_cost_today(), 2)
            prices['missing'] = prices['known'] = {'in_per_1m':0}
            self.assertEqual(appetite.estimated_cost_today(), 0)

    def test_cache_prices_and_missing_counts_are_not_free(self):
        row = {'in':1000,'out':0,'cache_read':5000,'calls':1,'measured_calls':1}
        day = {'voice':dict(row, models={'a':row})}
        price = {'a':{'in_per_1m':1}}
        self.assertEqual(usage_cost.estimate(day,price)['status'], 'partial')
        for value in [False, -1, float('nan'), float('inf'), '0', 0]:
            price['a']['cache_read_per_1m'] = value
            self.assertEqual(usage_cost.estimate(day,price)['estimate'], .001 if type(value) is int and value==0 else None)
        day['voice']['in'] += 1
        self.assertIsNone(usage_cost.estimate(day,price)['estimate'])
        row['measured_calls'] = 0
        self.assertIsNone(usage_cost.estimate({'voice':dict(row, models={'a':row})}, price)['estimate'])
