"""Edition tiers and traces. No server Mini App speed-models dump or ultrafast route.

Use the bundled OpenAI client with a synthetic HTTP transport; exercise the
edition's model selection and actual serialized request, without a listener.
"""
import copy
import json
from types import SimpleNamespace as Packet

import httpx
import openai
import pytest

import llm
import model_step


def test_normalization_preserves_only_recognized_speed():
    for value, expected in [('fast', 'priority'), ('priority', 'priority'), ('auto', 'auto'),
                            ('default', 'default'), ('', None), (None, None)]:
        cfg = llm._normalize({'roles': {'voice': {'service_tier': value, 'reasoning_effort': 'high'}}})
        assert cfg['roles']['voice'].get('service_tier') == expected
        assert cfg['roles']['voice']['reasoning_effort'] == 'high'
    for invalid in ('ultrafast', 'ultra', ['fast']):
        with pytest.raises(ValueError, match='service_tier'):
            llm._normalize({'roles': {'voice': {'service_tier': invalid}}})


def test_service_tier_reaches_physical_request(tmp_path, monkeypatch):
    wire = getattr(openai._base_client, 'httpx2', httpx)
    model = 'fixture-gpt'
    trace = tmp_path / 'llm_calls.jsonl'
    role = dict(model=model, framework='one', service_tier='fast')
    profile = dict(provider='relay', protocol='openai', base_url='https://relay.invalid/v1',
                   api_key='synthetic', api_mode='chat_completions')
    config = {'roles': {'voice': role}, 'frameworks': {'one': profile}}
    sent = []

    def reply(request):
        assert request.url.path == '/v1/chat/completions'
        sent.append(json.loads(request.content))
        packet = dict(id='sample', created=1, model=model, object='chat.completion.chunk',
                      choices=[dict(index=0, delta={'content': 'fixture answer'}, finish_reason='stop')],
                      service_tier='default')
        return wire.Response(200, headers={'content-type': 'text/event-stream'},
                             content=('data: ' + json.dumps(packet) + '\n\ndata: [DONE]\n\n').encode())

    monkeypatch.setenv('PRAXIS_TEST', '1')
    monkeypatch.setattr(llm, '_config', lambda: config)
    monkeypatch.setattr(llm, '_STATE', copy.deepcopy(llm._STATE))
    monkeypatch.setattr(llm, '_MODELS_CACHE', {})
    monkeypatch.setattr(llm, '_CALL_TRACE', trace)
    monkeypatch.setattr(llm, 'USAGE_PATH', tmp_path / 'usage.json')
    monkeypatch.setattr(llm, '_resolve_requested_model', lambda *args: ('one', model))
    monkeypatch.setattr(llm, '_endpoint_hold', lambda *args: None)
    monkeypatch.setattr(llm, 'vision_prepass_enabled', lambda role: False)
    for name in ('_journal', '_brain_note', '_note_truncation'):
        monkeypatch.setattr(llm, name, lambda *args, **kw: None)
    with wire.Client(transport=wire.MockTransport(reply), trust_env=False) as http, \
            llm._openai_client(api_key='synthetic', base_url=profile['base_url'], http_client=http) as cli:
        monkeypatch.setattr(llm, '_client_for', lambda framework: cli)
        for override, requested in [('formerly-listed', None), (model, 'priority')]:
            # Resolving an obsolete override back to the role must not buy Fast.
            result = llm.chat('voice', messages=[{'role': 'user', 'content': 'fixture'}], model=override)
            assert result.text == 'fixture answer'
            assert sent[-1]['model'] == model
            assert sent[-1].get('service_tier') == requested
            assert result.service_tier_requested == requested
            assert result.service_tier == 'default'
            row = json.loads(trace.read_text('utf8').splitlines()[-1])
            assert row['service_tier_requested'] == requested
            assert row['service_tier_actual'] == 'default'
        assert len(sent) == 2


def test_call_trace_records_service_tiers(tmp_path, monkeypatch):
    trace = tmp_path / 'llm_calls.jsonl'
    monkeypatch.setattr(llm, '_CALL_TRACE', trace)
    for fields in ({}, {'service_tier_requested': 'priority'},
                   {'service_tier_requested': 'priority', 'service_tier_actual': 'default'}):
        llm._call_trace('voice', 'fixture', ok=True, cached=0, prompt=10,
                        out_tokens=2, latency_ms=12.5, **fields)
        row = json.loads(trace.read_text('utf8').splitlines()[-1])
        assert {k: v for k, v in row.items() if k.startswith('service_tier_')} == fields


@pytest.mark.parametrize('code', ['upstream_error', 'speed_request_rejected', 'upstream_torn'])
def test_speed_terminal_without_choices_keeps_partial_in_worker_envelope(code):
    prefix = Packet(choices=[Packet(delta=Packet(content='half'), finish_reason=None)])
    terminal = Packet(choices=[], relay_terminal={'code': code})
    with pytest.raises(llm.SpeedStreamRejected) as error:
        llm._openai_from_stream(iter([prefix, terminal]), 'fixture', speed_route=True)
    with pytest.raises(llm.SpeedStreamRejected) as result:
        model_step._raise(model_step._error(error.value))
    assert result.value.partial.text == 'half'
    assert not llm._fallbackable(result.value)
