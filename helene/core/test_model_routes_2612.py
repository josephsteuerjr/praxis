"""Hot configuration and interrupted generation through Hélène's real adapters, no sockets."""
from __future__ import annotations

import copy
import io
import json
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import llm
import model_step
import run_patience


def chunk(text='', *, calls=(), finish=None, **kw):
    return NS(choices=[NS(delta=NS(content=text, tool_calls=calls), finish_reason=finish)], **kw)


def terminal(**kw):
    return chunk('diagnostic, not a reply', finish='error', relay_terminal={
        'code': 'subscription_window_exhausted', 'slot': 'main', 'message': 'quota'}, **kw)


def client(*stream):
    create = Mock(side_effect=lambda **kw: iter(stream))
    return NS(chat=NS(completions=NS(create=create)), create=create)


class Routes(unittest.TestCase):
    def setUp(self):
        self.cfg = llm._normalize({'frameworks': {
            key: dict(protocol='openai', base_url=f'https://{key}.invalid/v1',
                      api_key='synthetic-key', api_mode='chat_completions')
            for key in ('one', 'two')}, 'roles': {'voice': {
                'framework': 'one', 'model': 'local', 'fallback_framework': 'two',
                'fallback_model': 'alternate'}}})
        self.account = self.cfg['frameworks']['one']
        self.history = [{'role': 'user', 'content': 'original'}]
        self.spare = client(chunk('spare', finish='stop'))
        self.primary = client(chunk('primary', finish='stop'))
        self.enterContext(patch.object(llm, '_config', return_value=self.cfg))
        self.enterContext(patch.object(llm, '_client_for', side_effect=lambda name:
                                       self.primary if name == 'one' else self.spare))
        for key in ('_TEST_CLIENTS', '_MODELS_CACHE', '_ENDPOINT_HOLD', '_HOLD_JOURNALED', '_LAST_CALL_AT'):
            self.enterContext(patch.object(llm, key, {}))
        self.enterContext(patch.object(llm, '_STATE', copy.deepcopy(llm._STATE)))
        self.enterContext(patch.object(llm, 'EMPTY_RETRY_PAUSE_SEC', 0))
        self.enterContext(patch.object(llm, 'EMPTY_RETRIES', 2))
        for key in ('_journal', '_brain_note', '_usage_add', '_write_quota_state', '_call_trace'):
            self.enterContext(patch.object(llm, key))
        self.enterContext(patch.dict(os.environ, PRAXIS_TEST='1'))

    def discover(self, *catalogues):
        self.opened = self.enterContext(patch('urllib.request.urlopen', side_effect=[
            io.BytesIO(json.dumps({'data': [row]}).encode()) for row in catalogues]))
        os.environ.pop('PRAXIS_TEST')  # only the mocked discovery function may be reached

    def test_switch_url_then_key_refreshes_real_rotation_before_ttl(self):
        self.discover({'id': 'old'}, {'id': 'new'}, {'id': 'local'})
        for change, expected in (({}, 'old'), ({'base_url': 'https://new.invalid/v1'}, 'new'),
                                 ({'api_key': 'other-key'}, 'local')):
            self.account.update(change)
            for _ in range(2):
                self.assertEqual(llm.chat('voice', messages=self.history).model, expected)
                self.assertEqual(self.primary.create.call_args.kwargs['model'], expected)
        self.assertEqual(self.primary.create.call_count, 6)
        self.assertEqual(self.opened.call_count, 3)
        req = self.opened.call_args.args[0]
        self.assertEqual(req.full_url, 'https://new.invalid/v1/models')
        self.assertEqual(req.get_header('Authorization'), 'Bearer other-key')
        self.assertNotIn('other-key', repr(llm._MODELS_CACHE))

    def test_effort_and_tier_cards_do_not_leak_across_keys(self):
        self.account['provider'] = 'relay'
        self.discover({'id': 'local', 'reasoning_efforts': ['low'], 'service_tiers': []},
                      {'id': 'local', 'reasoning_efforts': ['high'], 'service_tiers': ['priority']})
        self.assertEqual(llm._available_models('one'), ['local'])
        with self.assertRaises(llm.UnsupportedReasoningEffort):
            llm.chat('voice', messages=self.history, reasoning_effort='high')
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            llm.chat('voice', messages=self.history, service_tier='priority')
        # Real runs dispatch through a private worker without the parent cache.
        with patch('run_context.current_run', return_value=NS()), patch.object(model_step, 'call') as send:
            with self.assertRaises(llm.UnsupportedReasoningEffort):
                llm.chat('voice', messages=self.history, reasoning_effort='high')
            send.assert_not_called()
        self.primary.create.assert_not_called()
        self.account['api_key'] = 'other-key'
        # Relay uses the explicit selection even before the next discovery.
        llm.chat('voice', messages=self.history, reasoning_effort='high', service_tier='priority')
        self.assertEqual(llm._available_models('one'), ['local'])
        with self.assertRaises(llm.UnsupportedReasoningEffort):
            llm.chat('voice', messages=self.history, reasoning_effort='low')
        self.assertEqual(self.primary.create.call_count, 1)
        self.assertEqual(self.opened.call_count, 2)

    def test_terminal_after_output_survives_private_pipe_without_fallback(self):
        tool = NS(index=0, id='call-1', function=NS(name='', arguments='{"x":'))
        hidden = chunk(); hidden.choices[0].delta.reasoning_content = 'opaque'
        for first, expected in ((chunk('start'), 'text'), (chunk(calls=[tool]), 'tool_use_fragment'),
                                (hidden, 'hidden'), (NS(usage={'completion_tokens': 7}), 'usage')):
            with self.subTest(expected=expected):
                llm._ENDPOINT_HOLD.clear()
                self.primary = client(first, terminal(service_tier='priority'))
                with self.assertRaises(llm.QuotaExhaustedError) as raised:
                    llm.chat('voice', messages=self.history)
                self.primary.create.assert_called_once()
                self.spare.create.assert_not_called()
                self.assertEqual(self.primary.create.call_args.kwargs['messages'], self.history)
                self.assertEqual(self.history, [{'role': 'user', 'content': 'original'}])
                wire = model_step._read(io.BytesIO(model_step._encode(model_step._error(raised.exception))))
                with self.assertRaises(llm.QuotaExhaustedError) as read:
                    model_step._raise(wire)
                self.assertFalse(llm._fallbackable(read.exception))
                partial = read.exception.partial
                self.assertEqual(partial.stop_reason, 'error')
                self.assertEqual(read.exception.service_tier_actual, 'priority')
                self.assertNotIn('diagnostic', repr(partial))
                if expected == 'hidden':
                    self.assertEqual(partial.continuation['payload']['reasoning_content'], 'opaque')
                elif expected == 'usage':
                    self.assertEqual(partial.usage['out'], 7)
                else:
                    self.assertEqual(partial.blocks[0]['type'], expected)
                    self.assertEqual(partial.blocks[0].get('text') or partial.blocks[0].get('arguments'),
                                     'start' if expected == 'text' else '{"x":')
                self.assertEqual(llm.quota_state()['holds'][0]['slot'], 'main')

    def test_quota_before_output_can_switch_endpoint_and_does_not_pollute_history(self):
        self.primary = client(terminal())
        response = llm.chat('voice', messages=self.history)
        self.assertEqual((response.text, response.account_route), ('spare', 'two'))
        self.primary.create.assert_called_once()
        self.spare.create.assert_called_once()
        self.assertEqual(self.spare.create.call_args.kwargs['messages'], self.history)
        self.assertEqual(llm.assistant_message(response)['content'], [{'type': 'text', 'text': 'spare'}])

    def test_status_packet_preserves_structured_output_but_not_diagnostic_text(self):
        tool = NS(index=0, id='a', function=NS(name='probe', arguments='{}'))
        for streaming in (True, False):
            with self.subTest(streaming=streaming):
                llm._ENDPOINT_HOLD.clear()
                event = terminal(calls=[tool])
                if not streaming:
                    event.choices[0].message = event.choices[0].delta
                self.primary.create.side_effect = lambda **kw: iter([event]) if streaming else event
                with self.assertRaises(llm.QuotaExhaustedError) as caught:
                    llm.chat('voice', messages=self.history)
                self.spare.create.assert_not_called()
                self.assertEqual(caught.exception.partial.blocks[0]['name'], 'probe')
                self.assertNotIn('diagnostic', repr(caught.exception.partial))

    def test_usage_before_eof_survives_zero_trailer_and_fences_replay(self):
        for value in (NS(completion_tokens=7), {'completion_tokens': 7}, {'completion_tokens': '7'}):
            with self.subTest(usage=value):
                self.primary = client(NS(usage=value), NS(usage={'completion_tokens': 0}))
                with self.assertRaises(llm.TornStreamError) as caught:
                    llm.chat('voice', messages=self.history, allow_fallback=False)
                self.primary.create.assert_called_once()
                error = caught.exception
                self.assertNotEqual(run_patience.classify_model_error(error).disposition, 'transient')
                if value == {'completion_tokens': '7'}:
                    self.assertNotIn('out', error.partial.usage)
                    self.assertNotIn('output_tokens', llm.failure_facts(error))
                else:
                    self.assertEqual(error.partial.usage['out'], 7)
                    self.assertEqual(llm._call_trace.call_args.kwargs['out_tokens'], 7)
                self.assertEqual(error.partial.blocks, [])
                self.assertTrue(llm.failure_facts(error)['usage_seen'])

    def test_usage_only_interruption_still_allows_explicit_spare(self):
        self.primary = client(NS(usage=NS(completion_tokens=7)), chunk(finish='error'))
        response = llm.chat('voice', messages=self.history)
        self.primary.create.assert_called_once()
        self.spare.create.assert_called_once()
        self.assertEqual(response.text, 'spare')
        self.assertEqual(self.spare.create.call_args.kwargs['messages'], self.history)

    def test_empty_interruption_is_still_retryable(self):
        self.primary = client(NS(usage={'completion_tokens': 0}))
        with self.assertRaises(llm.EmptyResponseError):
            llm.chat('voice', messages=self.history, allow_fallback=False)
        self.assertEqual(self.primary.create.call_count, 3)

    def test_late_timeout_is_not_a_connect_retry(self):
        import httpx
        for timeout in (TimeoutError, httpx.ReadTimeout):
            with self.subTest(timeout=timeout):
                def interrupted(**kwargs):
                    yield NS(usage=NS(completion_tokens=7))
                    raise timeout('late timeout')
                self.primary.create.reset_mock()
                self.primary.create.side_effect = interrupted
                with self.assertRaises(llm.TornStreamError) as caught:
                    llm.chat('voice', messages=self.history, allow_fallback=False)
                self.primary.create.assert_called_once()
                self.assertEqual(caught.exception.partial.usage['out'], 7)

    def test_responses_preserves_generation_before_failed_empty_trailer(self):
        self.account['api_mode'] = 'responses'
        for count in (7, '7'):
            with self.subTest(count=count):
                events = [NS(type='response.in_progress', response={'usage': {'output_tokens': count}}),
                          NS(type='response.failed', response={'status': 'failed', 'output': [],
                                                              'usage': {'output_tokens': 0}})]
                self.primary = NS(responses=NS(create=Mock(side_effect=lambda **kw: iter(events))))
                with self.assertRaises(llm.TornStreamError) as caught:
                    llm.chat('voice', messages=self.history, allow_fallback=False)
                self.primary.responses.create.assert_called_once()
                self.assertEqual(caught.exception.partial.usage.get('out'), 7 if count == 7 else None)

    def test_responses_typed_terminal_does_not_lose_a_tool(self):
        self.account['api_mode'] = 'responses'
        item = {'type': 'function_call', 'call_id': 'a', 'name': 'probe', 'arguments': '{}'}
        events = [NS(type='response.output_item.done', item=item, output_index=0), terminal()]
        self.primary = NS(responses=NS(create=Mock(return_value=iter(events))))
        with self.assertRaises(llm.QuotaExhaustedError) as caught:
            llm.chat('voice', messages=self.history)
        self.primary.responses.create.assert_called_once()
        self.spare.create.assert_not_called()
        self.assertEqual(caught.exception.partial.continuation['payload'], [item])

    def responses(self, *events):
        self.account['api_mode'] = 'responses'
        create = Mock(side_effect=lambda **kw: iter(events))
        self.primary = NS(responses=NS(create=create))
        return create

    def test_typed_terminal_with_output_in_same_or_previous_final(self):
        term = terminal().relay_terminal
        for item in ({'type': 'function_call', 'call_id': 'a', 'name': 'probe', 'arguments': '{}'},
                     {'type': 'reasoning', 'encrypted_content': 'opaque'}):
            for same in (True, False):
                with self.subTest(item=item, same=same):
                    llm._ENDPOINT_HOLD.clear()
                    events = [] if same else [NS(type='response.completed', response={
                        'status': 'completed', 'output': [item]})]
                    events.append(NS(type='response.failed', response={
                        'status': 'failed', 'output': [item] if same else [], 'relay_terminal': term}))
                    create = self.responses(*events)
                    with self.assertRaises(llm.QuotaExhaustedError) as raised:
                        llm.chat('voice', messages=self.history)
                    create.assert_called_once()
                    self.spare.create.assert_not_called()
                    wire = model_step._read(io.BytesIO(model_step._encode(model_step._error(raised.exception))))
                    with self.assertRaises(llm.QuotaExhaustedError) as received:
                        model_step._raise(wire)
                    self.assertEqual(received.exception.partial.stop_reason, 'error')
                    self.assertEqual(received.exception.partial.continuation['payload'], [item])

    def test_inconsistent_empty_final_never_admits_or_retries_prior_tool(self):
        item = {'type': 'function_call', 'call_id': 'a', 'name': 'probe', 'arguments': '{}'}
        for status in ('incomplete', 'completed', 'failed'):
            with self.subTest(status=status):
                create = self.responses(NS(type='response.output_item.done', item=item, output_index=0),
                    NS(type='response.' + status, response={'status': status, 'output': []}))
                with self.assertRaises(llm.TornStreamError) as raised:
                    llm.chat('voice', messages=self.history, allow_fallback=False)
                create.assert_called_once()
                self.assertEqual(raised.exception.partial.stop_reason, 'error')
                self.assertEqual(raised.exception.partial.continuation['payload'], [item])

    def test_responses_item_terminal_and_direct_response_are_not_successes(self):
        item = {'type': 'function_call', 'call_id': 'a', 'name': 'probe', 'arguments': '{}'}
        for direct in (False, True):
            with self.subTest(direct=direct):
                llm._ENDPOINT_HOLD.clear()
                create = self.responses(NS(type='response.output_item.done', item=item, output_index=0,
                                           relay_terminal=terminal().relay_terminal))
                if direct:
                    create.side_effect = None
                    create.return_value = NS(output=[item], status='completed', relay_terminal=terminal().relay_terminal)
                with self.assertRaises(llm.QuotaExhaustedError) as caught:
                    llm.chat('voice', messages=self.history)
                self.spare.create.assert_not_called()
                self.assertEqual(caught.exception.partial.continuation['payload'], [item])

    def test_empty_completed_with_output_is_not_an_empty_retry(self):
        self.primary = client(chunk(finish='stop', usage={'completion_tokens': 7}))
        with self.assertRaises(llm.TornStreamError) as raised:
            llm.chat('voice', messages=self.history, allow_fallback=False)
        self.primary.create.assert_called_once()
        self.assertEqual(raised.exception.partial.usage['out'], 7)
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                first = [NS(type='response.reasoning_text.delta', delta='opaque')] if hidden else []
                create = self.responses(*first, NS(type='response.completed', response={
                    'status': 'completed', 'output': [], 'usage': {'output_tokens': 0 if hidden else 7}}))
                with self.assertRaises(llm.TornStreamError) as raised:
                    llm.chat('voice', messages=self.history, allow_fallback=False)
                create.assert_called_once()
                self.assertTrue(raised.exception.generation_started)

    def test_failed_reserve_cannot_park_generated_primary_for_replay(self):
        import agent
        import run_context
        from test_road_wait_0612 import RoadWaitBase
        fixture = RoadWaitBase()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        limited = RuntimeError('rate limit')
        limited.status_code = 429
        for i, error in enumerate((TimeoutError('offline'), limited, None)):
            with self.subTest(i=i):
                current = fixture._run('reserve-' + str(i))
                self.primary = client(NS(usage={'completion_tokens': 7}))
                self.spare = client(chunk(finish='stop'))
                if error is not None:
                    self.spare.create.side_effect = error
                with run_context.bind_run(current), self.assertRaises(
                        type(error) if error is not None else llm.EmptyResponseError) as caught:
                    agent._terminal_tool_loop(system='sys', messages=self.history, tools=[])
                self.primary.create.assert_called_once()
                self.spare.create.assert_called_once()
                self.assertNotEqual(run_patience.classify_model_error(caught.exception).disposition, 'transient')
                events = list(fixture.manager.iter_events(current.run_id))
                self.assertFalse(any(r.get('to_status') == 'paused' for r in events))
                facts = next(r['protocol'] for r in events if r['kind'] == 'model_failed')
                self.assertTrue(facts['primary_generation_started'])
                self.assertTrue(facts['fallback'])
                self.assertNotIn('output_tokens', facts)  # not the reserve's usage

    def test_retryable_reserve_after_genuinely_empty_primary_stays_retryable(self):
        self.primary = client(chunk(finish='stop'))
        self.spare.create.side_effect = TimeoutError('offline')
        with self.assertRaises(TimeoutError) as raised:
            llm.chat('voice', messages=self.history)
        self.assertEqual(run_patience.classify_model_error(raised.exception).disposition, 'transient')
        self.assertNotIn('primary_generation_started', llm.failure_facts(raised.exception))

    def test_bundled_sdk_does_not_turn_wire_strings_into_measured_usage(self):
        import httpx
        import openai
        wire = getattr(openai._base_client, 'httpx2', httpx)
        for mode in ('chat_completions', 'responses'):
            for count in (7, '7'):
                with self.subTest(mode=mode, count=count):
                    self.account['api_mode'] = mode
                    if mode == 'chat_completions':
                        packet = {'object': 'chat.completion.chunk', 'id': 's', 'created': 1,
                                  'model': 'local', 'choices': [], 'usage': {'prompt_tokens': 3,
                                  'completion_tokens': count, 'total_tokens': 10}}
                    else:
                        packet = {'type': 'response.failed', 'sequence_number': 1, 'response': {
                            'object': 'response', 'id': 'r', 'created_at': 1, 'model': 'local',
                            'status': 'failed', 'output': [], 'usage': {'input_tokens': 3,
                            'output_tokens': count, 'total_tokens': 10}}}
                    send = Mock(side_effect=lambda req: wire.Response(200, headers={
                        'content-type': 'text/event-stream'}, content=('data: ' + json.dumps(packet) + '\n\n').encode()))
                    with wire.Client(transport=wire.MockTransport(send), trust_env=False) as http, \
                            llm._openai_client(api_key='fixture', base_url='https://one.invalid/v1',
                                               http_client=http) as sdk:
                        self.primary = sdk.with_options(max_retries=0)
                        with self.assertRaises(llm.TornStreamError) as caught:
                            llm.chat('voice', messages=self.history, allow_fallback=False)
                    send.assert_called_once()
                    self.assertEqual(caught.exception.partial.usage.get('out'), 7 if count == 7 else None)

    def test_durable_loop_records_failure_without_inserting_or_executing_partial(self):
        import agent
        import run_context
        from test_road_wait_0612 import RoadWaitBase
        fixture = RoadWaitBase()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.cfg['roles']['voice']['fallback_model'] = ''
        tool = NS(index=0, id='a', function=NS(name='probe', arguments='{}'))
        for case, stream, error in (
                ('quota', (chunk('private-start', calls=[tool]), terminal()), llm.QuotaExhaustedError),
                ('usage', (NS(usage={'completion_tokens': 7}),), llm.TornStreamError)):
            with self.subTest(case=case):
                llm._ENDPOINT_HOLD.clear()
                current = fixture._run(case)
                self.primary = client(*stream)
                with run_context.bind_run(current), patch.object(agent, '_call_tool_with_ceiling') as dispatch:
                    with self.assertRaises(error) as raised:
                        agent._terminal_tool_loop(system='sys', messages=self.history,
                            tools=[{'name': 'probe', 'input_schema': {'type': 'object', 'properties': {}}}])
                self.primary.create.assert_called_once()
                dispatch.assert_not_called()
                events = list(fixture.manager.iter_events(current.run_id))
                self.assertEqual([r['kind'] for r in events if r['kind'] in
                                  ('model_output', 'model_completed', 'model_failed')], ['model_failed'])
                failure = next(r for r in events if r['kind'] == 'model_failed')
                self.assertEqual(failure['protocol'], llm.failure_facts(raised.exception))
                self.assertNotIn('private-start', json.dumps(events))
                checkpoint = next(r for r in events if r['kind'] == 'run_checkpoint')
                self.assertEqual(agent._run_result_json(current.run_id, checkpoint)['messages'], self.history)
                self.assertFalse(any(r.get('to_status') == 'paused' for r in events))
