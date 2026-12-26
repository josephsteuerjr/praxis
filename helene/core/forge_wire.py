"""Per-attempt admission for the frozen text critic only. No generic token heuristic."""
from __future__ import annotations

import hashlib
import json
import os
import re


# Per provider call, including all output and reasoning. A smaller route wins.
REVIEW_LIMIT = 872_000
RELAY_METHOD = 'relay-utf8-budget-v1'
METHODS = ('openai-utf8-upper-v1', RELAY_METHOD)


class BudgetError(ValueError):
    pass


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise BudgetError('ambiguous review bound')
    return obj


EDITION_METHOD = "helene-adapter-input-v1"


def edition_policy(llm, request):
    """Size windows at the common SDK adapter boundary, not a relay token claim.

    A configured wire contract still takes precedence. Bind the logical input
    and the resolved slot independently, without ever saving provider secrets.
    """
    voice = llm._config()["roles"]["voice"]
    model = (request.get("model") or voice.get("model") or "").strip()
    reserve = int(voice.get("max_tokens") or llm.DEFAULT_MAX_TOKENS["voice"])
    # Conservative local working set for review pages. The explicit route
    # limit, when available, also covers this role's ordinary output budget.
    limit = min(REVIEW_LIMIT, int(voice.get("context_window") or (reserve + 96 * 1024)))
    if not model or reserve <= 0 or limit <= reserve:
        raise BudgetError("invalid review route or response budget")
    return dict(method=EDITION_METHOD, model=model, reserve=reserve, limit=limit,
                route_limit=limit, fixed=2048, per_message=16, per_tool=128, extra_bytes=256)


def policy(llm, request):
    # Installed by the operator, never from a tool call, prompt, or worker request.
    raw = os.environ.get('PRAXIS_REVIEW_BOUND_V1')
    if not raw:
        try:
            return edition_policy(llm, request)
        except (AttributeError, KeyError, ValueError, TypeError) as exc:
            raise BudgetError("review slot is not configured") from exc
    p = json.loads(raw, object_pairs_hook=_unique)
    keys = {'model', 'endpoint_sha256', 'certificate', 'route_limit', 'reserve',
            'fixed', 'per_message', 'per_tool', 'extra_bytes', 'method'}
    if (type(p) is not dict or set(p) != keys or p['method'] not in METHODS
            or not all(type(p[k]) is str and p[k].strip() for k in ('certificate','model','endpoint_sha256'))
            or not re.fullmatch('[a-f0-9]{64}', p['endpoint_sha256'])
            or any(type(p[k]) is not int or p[k] < 0 for k in
                   ('route_limit','reserve','fixed','per_message','per_tool','extra_bytes'))):
        raise BudgetError('invalid review route contract')
    p['limit'] = min(REVIEW_LIMIT, p['route_limit'])
    if not 0 < p['reserve'] < p['limit']:
        raise BudgetError('no room for review input and generation')
    if (request.get('model') or '').strip() not in ('', p['model']):
        raise BudgetError('review model not covered by this bound')
    return p


def check_usage(policy, usage, wire):
    # Client-side admission counts the final JSON in UTF-8 with overhead.
    # On the Relay route also require actual accounting for each credited step.
    # An unknown outcome never authorizes a second dispatch.
    if policy['method'] == RELAY_METHOD and (
            not isinstance(usage, dict) or 'out' not in usage
            or not ('in' in usage or 'cache_read' in usage)):
        raise BudgetError('review usage unavailable')
    if not isinstance(usage, dict):
        return
    for name in ('in', 'cache_read', 'out'):
        value = usage.get(name, 0)
        if type(value) is not int or value < 0:
            raise BudgetError('invalid review token observation')
    prompt = usage.get('in', 0) + usage.get('cache_read', 0)
    output = usage.get('out', 0)
    if policy['method'] == RELAY_METHOD and (not prompt or not output):
        raise BudgetError('missing review accounting')
    if (prompt > wire['input_bound'] or output > policy['reserve']
            or prompt + output > min(REVIEW_LIMIT, policy['limit'])):
        raise BudgetError('observed use contradicts review budget')


def _body(llm, p, system, messages, tools, *, layout=None):
    if p["method"] == EDITION_METHOD:
        return dict(model=p["model"], system=system, messages=messages, tools=tools)
    # Reuse R16 lowering: includes strict schemas and serialized argument strings.
    for msg in messages:
        blocks = msg['content']
        if isinstance(blocks, str):
            continue
        if not isinstance(blocks, list) or any(b['type'] not in ('text','tool_use','tool_result') for b in blocks):
            raise BudgetError('text critic only; unknown replay cost')
    return llm.openai_request_body(p['model'], system=system, messages=messages, tools=tools,
                                   layout=layout or llm.openai_cache_layout())[0]


def _bound(p, kw):
    return (len(_json(kw).encode('utf-8')) + p['fixed'] + p['per_message'] * len(kw['messages'])
            + p['per_tool'] * len(kw.get('tools') or []))


def fits(llm, policy, system, messages, tools):
    # Plan for the longer of the two output fields; check actual extras again at create().
    kw = _body(llm, policy, system, messages, tools)
    kw['max_completion_tokens'] = policy['reserve']
    return _bound(policy, kw) + policy['extra_bytes'] + policy['reserve'] <= min(REVIEW_LIMIT, policy['limit'])


def _verify(llm, p, kw, original, *, layout=None):
    if _json(original['policy']) != _json(p):
        raise BudgetError('review input policy changed')
    layout = 'legacy' if p['method'] == EDITION_METHOD else (layout or llm.openai_cache_layout())
    base = _body(llm, p, original['system'], original['messages'], original['tools'], layout=layout)
    field = 'max_tokens' if 'max_tokens' in kw else 'max_completion_tokens'
    base[field] = p['reserve']
    if p['method'] == EDITION_METHOD:
        if field != 'max_tokens' or _json(kw) != _json(base):
            raise BudgetError('review adapter input changed')
    elif 'service_tier' in kw and kw['service_tier'] in ('default', 'priority', 'auto'):
        base['service_tier'] = kw['service_tier']
    extra = kw.get('extra_body', {})
    if (not isinstance(extra, dict) or set(extra) - {'prompt_cache_key','service_tier','reasoning_effort'}
            or _json({k:v for k,v in kw.items() if k != 'extra_body'}) != _json(base)):
        raise BudgetError('admitted review input differs from final request')
    bound = _bound(p, kw)
    if bound > _bound(p, base) + p['extra_bytes'] or bound + p['reserve'] > min(REVIEW_LIMIT, p['limit']):
        raise BudgetError('review envelope exceeds configured allowance')
    facts = dict(limit=p['limit'], reserve=p['reserve'], input_bound=bound,
                 policy_sha256=_sha(_json(p)), input_sha256=_sha(_json(original)))
    if layout == 'split-v1' and isinstance(original['system'], list):
        facts['cache_layout'] = layout
    return facts


class Probe:
    def __init__(self, llm, request, journal, original, recheck):
        self.llm, self.request, self.journal = llm, request, journal
        self.original = original
        self.recheck = recheck
        self.receipt = None

    @property
    def canonical(self):
        return self.original["policy"]["method"] != EDITION_METHOD

    def adapter(self, model, system, messages, tools, maximum):
        if self.original["policy"]["method"] == EDITION_METHOD:
            self(None, dict(model=model, system=system, messages=messages, tools=tools, max_tokens=maximum))

    def __call__(self, cli, kw):
        if cli is not None and self.original["policy"]["method"] == EDITION_METHOD:
            return  # already measured before provider-specific lowering
        if self.receipt is not None:
            raise BudgetError('second dispatch on one admission')
        p = policy(self.llm, self.request)
        endpoint = str(getattr(cli, 'base_url', '') or '')
        if p["method"] == EDITION_METHOD:
            if cli is not None:
                return
        elif not endpoint or _sha(endpoint) != p['endpoint_sha256']:
            raise BudgetError('actual endpoint outside review policy')
        facts = _verify(self.llm, p, kw, self.original)
        ref = self.journal.payload(_json(kw))
        self.receipt = dict(facts, request_ref=ref)
        # Do not insert events between model_start and model_result (R16 recovery).
        self.journal.save(self.journal.state['next_boundary'], 'model', review_wire=self.receipt)
        self.recheck()

    def attach(self, response):
        if not self.receipt:
            raise BudgetError('unobserved review wire')
        observed = response.provider_observation or {}
        if self.original["policy"]["method"] == EDITION_METHOD:
            if observed.get("served_model", response.model) != self.original["policy"]["model"]:
                raise BudgetError("reviewer route changed")
            observed = dict(observed, adapter_model=response.model)
        elif observed.get('served_model') != self.original['policy']['model']:
            raise BudgetError('unconfirmed reviewer identity')
        response.provider_observation = dict(observed, review_wire=self.receipt)


def check_receipt(directory, policy, observation, original_input, *, raw=None):
    import forge_runtime
    import llm
    receipt = observation.get('review_wire') or {}
    model = observation.get("served_model")
    if policy["method"] == EDITION_METHOD:
        if observation.get("adapter_model") != policy["model"]:
            raise BudgetError("adapter model changed")
        model = observation.get("served_model", observation["adapter_model"])
    if model != policy['model'] or not receipt.get('request_ref'):
        raise BudgetError('missing review wire or identity')
    ref = receipt['request_ref']
    if raw is not None:
        data = raw(forge_runtime._payload_path(directory, ref['sha256']))
        if len(data) != ref['size_bytes'] or hashlib.sha256(data).hexdigest() != ref['sha256']:
            raise BudgetError('wire payload changed')
        raw = data.decode('utf-8')
    else:
        raw = forge_runtime.read_payload_full(directory, ref)
    kw = json.loads(raw, object_pairs_hook=_unique)
    layout = receipt.get('cache_layout', 'legacy')
    if layout not in ('legacy', llm.OPENAI_CACHE_SPLIT):
        raise BudgetError('unknown review wire layout')
    facts = _verify(llm, policy, kw, original_input, layout=layout)
    if raw != _json(kw) or _json(receipt) != _json(dict(facts, request_ref=ref)):
        raise BudgetError('review wire does not match input')
