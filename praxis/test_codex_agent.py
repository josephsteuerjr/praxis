"""Synthetic, offline native speech acceptance at the Praxis tool/media boundaries."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

import httpx

import agent
import codex_voice
import llm
import media
import run_context
import run_manager
import speech_backend
import speech_input
from xtts_generations import Generations
from xtts_protocol import read_intent


MODEL = 'gpt-6.2-sol'


def wav(samples):
    out = io.BytesIO()
    with wave.open(out, 'wb') as stream:
        stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        stream.writeframes(samples)
    return out.getvalue()


class NativeFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'PRAXIS_BASE': str(self.root), 'PRAXIS_TEST': '1'}))
        self.cfg = {'roles': {'voice': {'framework': 'openai', 'model': MODEL}},
                    'frameworks': {'openai': {'base_url': 'http://host.docker.internal:5011/v1'}}}
        self.enterContext(patch.object(llm, '_config', return_value=self.cfg))
        self.spool = media.MediaSpool(self.root / 'media')
        self.enterContext(patch.object(agent, '_media_spool', return_value=self.spool))
        self.ctx = agent.ChannelContext(chat_id='777', is_dm=True, owner=False, _scope_override='owner',
                                       principal_id=agent.PRAXIS_SELF_PRINCIPAL)
        self.requests = []
        self.catalog = {'voices': ['fixture', 'other'], 'selected': 'fixture'}

        def relay(request):
            self.requests.append((request.url.path, json.loads(request.content)))
            self.assertEqual(request.method, 'POST')
            self.assertEqual(request.headers.get('authorization'), 'Bearer ' + 'x'*32)
            if request.url.path == '/v1/voice/voices':
                return httpx.Response(200, json=self.catalog)
            if request.url.path == '/v1/voice/transcribe':
                return httpx.Response(200, json={'text': 'Фраза из записи.'})
            self.fail('unexpected network route')

        self.client = codex_voice.VoiceClient(codex_voice.DEFAULT_URL, 'x'*32,
                                             transport=httpx.MockTransport(relay))
        self.enterContext(patch.object(speech_backend, 'VoiceClient', return_value=self.client))
        self.enterContext(patch.object(codex_voice, 'VoiceClient', return_value=self.client))

    def bind(self, var, value):
        self.addCleanup(var.reset, var.set(value))


class NativeInput(NativeFixture):
    def setUp(self):
        super().setUp()
        settings = dict(speech_input.DEFAULT, recognition='codex')
        directory = speech_backend.root()
        self.assertFalse(speech_input.configure(directory, settings, 'guest', write=True)['ok'])
        self.assertTrue(speech_input.configure(directory, settings, 'device', write=True)['ok'])
        self.assertEqual(speech_input.effective()['recognition'], 'codex')
        self.ref = self.spool.ingest_bytes(wav(b'\x11\x00' * 160), kind='audio', filename='f.wav',
                                           chat_id='777', message_id=1, scope='owner')
        self.local = self.enterContext(patch.object(agent.media_audio, 'transcribe',
                                                    side_effect=AssertionError('unexpected fallback')))
        self.addCleanup(self.local.assert_not_called)

    def test_inbound_validates_media_and_transcribes_once_for_both_views(self):
        with patch.object(speech_input, '_pcm', return_value=b'\x11\x00' * 160) as decode:
            evidence, prompt = agent._media_prompt('полный', (self.ref,), self.ctx, model_text='короткий')
        decode.assert_called_once_with(self.ref.path)
        for view in (evidence, prompt):
            self.assertEqual(view.count('Фраза из записи.'), 1)
        self.assertEqual(len(self.requests), 1)
        path, wire = self.requests[0]
        self.assertEqual(path, '/v1/voice/transcribe')
        self.assertEqual(wire['model'], MODEL)
        self.assertEqual(base64.b64decode(wire['wav'], validate=True), self.ref.path.read_bytes())

    def test_damaged_preference_does_not_change_provider(self):
        (speech_backend.root()/speech_input.NAME).write_bytes(b'{')
        self.assertEqual(speech_input.transcribe_incoming(self.ref.path, self.local, owner_dm=True), '')
        self.assertFalse(self.requests)

    def test_non_native_or_alias_rejected_before_decode(self):
        for fw, name in [('anthropic', MODEL), ('openai', 'gpt-6.1-sol'), ('openai', MODEL+'-alias'),
                         ('openai', 'gpt-6.2'), ('openai', MODEL.upper())]:
            self.cfg['roles']['voice'].update(framework=fw, model=name, fallback_model=MODEL)
            with patch.object(speech_input, '_pcm') as decode:
                self.assertEqual(speech_input.transcribe_incoming(self.ref.path, self.local, owner_dm=True), '')
                decode.assert_not_called()
        self.cfg['roles']['voice'].update(model=MODEL)
        with patch.object(llm, '_config', side_effect=AssertionError('unexpected config read')):
            self.assertEqual(speech_input.native_model(self.cfg), MODEL)
        self.cfg['frameworks']['openai']['base_url'] = 'https://other.invalid/v1'
        self.assertEqual(speech_input.native_model(), '')
        self.assertFalse(self.requests)

    def test_decode_or_native_failure_never_changes_engine(self):
        for samples, error in [(None, None), (b'xx', codex_voice.VoiceError('timeout'))]:
            with patch.object(speech_input, '_pcm', return_value=samples), \
                    patch.object(self.client, 'transcribe', side_effect=error) as call:
                evidence, prompt = agent._media_prompt('', (self.ref,), self.ctx)
            self.assertIn('речь не распознана', prompt)
            self.assertEqual(evidence, prompt)
            self.assertEqual(call.called, bool(samples))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'needs offline ffmpeg')
    def test_real_decode_limit_and_next_sample(self):
        path = self.root / 'test.wav'
        for count in (9_600_000, 9_600_001):
            path.write_bytes(wav(bytes(count * 2)))
            text = speech_input.transcribe_incoming(path, self.local, owner_dm=False)
            self.assertEqual(bool(text), count == 9_600_000)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(base64.b64decode(self.requests[0][1]['wav'])), 19_200_044)


class NativeTools(NativeFixture):
    def setUp(self):
        super().setUp()
        self.manager = run_manager.RunManager(self.root / 'runs')
        self.enterContext(patch.object(agent, '_RUN_MANAGER', self.manager))
        self.run = agent._create_durable_run(ctx=self.ctx, kind='chat_turn', goal='offline voice',
                                             conversation='question')
        self.enterContext(run_context.bind_run(self.run))
        self.store = Generations(self.root / 'jobs')
        self.enterContext(patch.object(agent, '_voice_generations', return_value=self.store))
        self.outbound, self.notes = [], {}
        self.bind(agent._TURN_CHANNEL, self.ctx)
        self.bind(agent._TURN_OUTBOUND, self.outbound)
        self.bind(agent._TURN_MEDIA_GUARD, self.notes)

    def call(self, name, *, author=MODEL, call_id='once', **args):
        with agent._tool_scope({'run_id': self.run.run_id, 'call_id': call_id,
                                'tool': name, '_speech_author': author}):
            return json.loads(agent.TOOL_IMPL[name](**args))

    def choose(self):
        result = self.call('voice_backend', provider='codex', action='select', voice_id='fixture')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['voice'], 'fixture')
        self.assertEqual(result['provider'], 'codex')
        return result

    def test_registered_author_in_real_tool_loop(self):
        catalog = {tool['name']: tool for tool in agent.catalog_tools_for(self.ctx) if tool.get('name')}
        for name in ('voice_backend', 'generate_voice', 'voice_job', 'send_voice'):
            self.assertTrue(callable(agent.TOOL_IMPL[name]))
            self.assertIn(name, catalog)
        for name in ('voice_backend', 'generate_voice'):
            self.assertIn('codex', catalog[name]['input_schema']['properties']['provider']['enum'])
        for i, served in enumerate(['', 'gpt-6.2-astra', MODEL]):
            tool = {'type': 'tool_use', 'id': f'call-{i}', 'name': 'voice_backend',
                    'input': {'action': 'voices', 'provider': 'codex'}}
            first = llm.LLMResponse(blocks=[tool], stop_reason='tool_use', framework='openai', model=MODEL,
                                    provider_observation={'served_model': served,
                                                          'speech_route': 'praxis.relay.response.v1'})
            final = llm.LLMResponse(text='end', blocks=[{'type': 'text', 'text': 'end'}])
            messages = [{'role': 'user', 'content': 'fixture'}]
            with patch.object(agent, '_model_call', side_effect=[first, final]):
                agent._terminal_tool_loop(system='', messages=messages,
                                          tools=[catalog['voice_backend']], max_iters=2)
            self.assertEqual(len(self.requests), int(served == MODEL))
        self.assertEqual(self.requests, [('/v1/voice/voices', {'model': MODEL})])

    def test_relay_stream_through_sdk_for_each_model(self):
        # Relay emits function_call without a model, followed by a finish
        # carrying response.model. Progress is synthetic, not an author.
        import openai
        for prefix in ('', '/v1', '/v1/praxis-speed-v1'):
            base = 'http://127.0.0.1:5011' + prefix
            self.cfg['frameworks']['openai']['base_url'] = base
            for model in codex_voice.MODELS:
                self.cfg['roles']['voice']['model'] = model
                self.assertEqual(speech_input.native_model(), model)

                def wire(request):
                    self.assertEqual(request.url.path, prefix + '/chat/completions')
                    self.assertEqual(json.loads(request.content)['model'], model)
                    self.assertTrue(json.loads(request.content)['stream'])
                    common = dict(id='fixture', object='chat.completion.chunk', created=0)
                    call = dict(type='function', id='fixture-call', index=0, function=dict(
                        name='voice_backend', arguments='{"action":"voices","provider":"codex"}'))
                    packets = [
                        dict(common, model='', choices=[dict(index=0, delta=dict(tool_calls=[call]),
                                                           finish_reason=None)]),
                        dict(common, model=model, choices=[], relay_generation={
                            'schema': 'relay.generation.v1', 'argument_bytes': 10}),
                        dict(common, model=model, choices=[dict(index=0, delta={}, finish_reason='tool_calls')]),
                        dict(common, model='', choices=[], usage={'completion_tokens': 3}),
                    ]
                    stream = ''.join('data: ' + json.dumps(packet) + '\n\n' for packet in packets)
                    return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                          text=stream + 'data: [DONE]\n\n')

                with httpx.Client(transport=httpx.MockTransport(wire), trust_env=False) as transport:
                    client = openai.OpenAI(api_key='fixture', base_url=base, http_client=transport,
                                           max_retries=0)
                    result = llm._call_openai(client, model, system='', messages=[
                        {'role': 'user', 'content': 'fixture'}], tools=agent.VOICE_TOOLS,
                        max_tokens=1024, thinking=None)
                    self.assertEqual(result.stop_reason, 'tool_use')
                    self.assertEqual(result.blocks[0]['name'], 'voice_backend')
                    self.assertEqual(agent._speech_author(result.framework, result.model,
                                                          result.provider_observation), model)

    def test_nested_hand_keeps_outer_author(self):
        for index, author in enumerate(['', MODEL]):
            runtime = agent._AgentHandRuntime({'call_id': f'outer-{index}', '_speech_author': author})
            runtime._execute_tool(call_id=f'inner-{index}', name='voice_backend',
                                  call_input={'provider': 'codex', 'action': 'voices'})
            self.assertEqual(len(self.requests), index)

    def test_synthetic_progress_cannot_supply_or_obscure_served_model(self):
        progress = {'schema': 'relay.generation.v1', 'argument_bytes': 3}
        echo = SimpleNamespace(id='relay-generation', model=MODEL, relay_generation=progress, choices=[])
        choice = SimpleNamespace(delta=SimpleNamespace(content='end'), finish_reason='stop')
        for observed in ('', 'gpt-6.3-astra', MODEL):
            actual = SimpleNamespace(model=observed, choices=[choice], relay_generation=progress)
            result = llm._openai_from_stream([echo, actual], MODEL)
            self.assertEqual(result.provider_observation['served_model'], observed)
            self.assertFalse(agent._speech_author('openai', MODEL, result.provider_observation))

    def test_resume_uses_only_saved_sdk_author_evidence(self):
        import openai
        self.choose()
        native = self.cfg['frameworks']['openai']['base_url']
        other = 'https://other.invalid/v1'
        for case in ('legacy', 'progress', 'provisional', 'trailer', 'duplicate', 'mismatch',
                     'conflict', 'foreign', 'redirect', 'stop', 'native'):
            with self.subTest(case=case):
                context = agent._create_durable_run(ctx=self.ctx, kind='chat_turn', goal='resume',
                                                    conversation='question')
                base = other if case == 'foreign' else native
                self.cfg['frameworks']['openai']['base_url'] = base
                args = {'text': 'original'}  # no pin: old tools default to the current selection
                def wire(request):
                    if case == 'redirect' and request.url.host != 'other.invalid':
                        return httpx.Response(307, headers={'location': other + '/chat/completions'})
                    common = dict(id='fixture', object='chat.completion.chunk', created=0)
                    call = dict(type='function', id=case, index=0, function=dict(
                        name='generate_voice', arguments=json.dumps(args)))
                    # Older chat Relay could expose response.created from a losing
                    # slot before sending the winner's tool with no model at finish.
                    prefix = {'conflict': 'gpt-6.3-astra', 'provisional': MODEL}.get(case, '')
                    terminal = '' if case in ('progress', 'provisional', 'trailer', 'duplicate') else MODEL
                    if case == 'mismatch':
                        terminal = 'gpt-6.3-astra'
                    packets = [
                        dict(common, model=prefix, choices=[]),
                        dict(common, model='', choices=[dict(index=0, delta=dict(tool_calls=[call]),
                                                             finish_reason=None)]),
                        dict(common, model=MODEL, choices=[], relay_generation={
                            'schema': 'relay.generation.v1', 'argument_bytes': 3}),
                        dict(common, model=terminal,
                             choices=[dict(index=0, delta={}, finish_reason=(
                                 'stop' if case == 'stop' else 'tool_calls'))]),
                    ]
                    if case == 'trailer':
                        packets.append(dict(common, model=MODEL, choices=[], usage={'completion_tokens': 3}))
                    if case == 'duplicate':
                        packets.append(dict(packets[-1], model=MODEL))
                    stream = ''.join('data: ' + json.dumps(packet) + '\n\n' for packet in packets)
                    return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                          text=stream + 'data: [DONE]\n\n')

                with httpx.Client(transport=httpx.MockTransport(wire), trust_env=False,
                                  follow_redirects=True) as transport:
                    sdk = openai.OpenAI(api_key='fixture', base_url=base, http_client=transport,
                                        max_retries=0)
                    def chat(role, *, end_after_spoken, **kwargs):
                        result = llm._call_openai(sdk, MODEL, max_tokens=1024, thinking=None, **kwargs)
                        if case == 'legacy':
                            result.provider_observation.pop('speech_route', None)
                        return result
                    with run_context.bind_run(context), patch.object(llm, 'chat', side_effect=chat):
                        agent._model_call('test', [{'role': 'user', 'content': 'fixture'}], agent.VOICE_TOOLS)
                self.cfg['frameworks']['openai']['base_url'] = native
                self.manager.transition(context.run_id, 'paused', expected='running',
                                        reason='process restarted; no uncertain side effect observed')
                if os.name == 'posix':
                    plan = agent.run_resume.plan_resume(self.manager, context.run_id)
                    self.assertEqual(plan.kind, 'replay_model_tool_response', plan.reason)
                else:
                    # The production planner requires POSIX openat/no-follow.
                    # Still exercise the saved output and dispatcher on Windows.
                    ref, = (row['result'] for row in self.manager.events(context.run_id)
                            if row['kind'] == 'model_output')
                    saved = json.loads((self.manager.path(context.run_id) / ref['path']).read_bytes())
                    manifest = self.manager.manifest(context.run_id)
                    plan = agent.run_resume.ResumePlan(
                        run_id=context.run_id, kind='replay_model_tool_response', status='paused',
                        revision=manifest['revision'], event_seq=manifest['event_seq'], context=context,
                        reason='Windows fixture', model_output=saved)
                observed = plan.model_output['provider_observation']
                self.assertEqual('speech_route' in observed, case == 'native')
                self.assertNotIn(base, json.dumps(observed))
                self.manager.claim_resume(context.run_id, expected_revision=plan.revision,
                                          expected_event_seq=plan.event_seq, actor='test', reason='test')
                agent._AgentResumeRuntime(plan)._execute_tool(call_id=case, name='generate_voice',
                                                              call_input=args)
                self.assertEqual(len(self.store.list()), int(case == 'native'))

    def test_replay_precedes_catalogue_current_role_and_pause(self):
        selected = self.choose()
        generation = self.call('generate_voice', call_id='g', text='spoken')
        paused = self.call('voice_backend', action='enable', enabled=False, call_id='pause')
        self.assertTrue(paused['ok'])
        self.cfg['roles']['voice']['model'] = 'other'
        with patch.object(self.client, 'voices', side_effect=AssertionError('unexpected catalogue')):
            self.assertEqual(self.choose(), selected)
            self.assertEqual(self.call('generate_voice', call_id='g', text='spoken'), generation)
            self.assertEqual(self.call('generate_voice', call_id='g', text='changed')['error'],
                             'generation_conflict')
            self.assertEqual(self.call('voice_backend', action='enable', enabled=False,
                                       call_id='pause'), paused)
        self.assertEqual(speech_backend.SpeechStore().state()['revision'], paused['revision'])
        self.assertEqual(len(self.store.list()), 1)

    def test_legacy_unpinned_enable_keeps_original_operation_fingerprint(self):
        from xtts_protocol import digest
        store = speech_backend.SpeechStore()
        store.mutate(provider='fish', profile=speech_backend.FishProfile('test-voice'),
                     actor='local', request_id='1'*32)
        key = digest({'run': self.run.run_id, 'call': 'legacy-enable'})[:32]
        legacy = store.mutate(enabled=True, actor='praxis:self', request_id=key)
        self.choose()
        self.assertEqual(self.call('voice_backend', action='enable', call_id='legacy-enable'), legacy)
        self.assertEqual(store.state()['provider'], 'codex')

    def test_pause_while_waiting_for_catalogue_wins_even_with_same_voice(self):
        self.choose()
        for i, action in enumerate(('select', 'enable')):
            def pause(model):
                speech_backend.SpeechStore().mutate(enabled=False, actor='owner', request_id=str(i)*32)
                return self.catalog
            with patch.object(self.client, 'voices', side_effect=pause):
                result = self.call('voice_backend', provider='codex', action=action,
                                   voice_id='fixture', call_id='late-' + action)
            self.assertEqual(result['error'], 'config_changed')
            self.assertFalse(speech_backend.SpeechStore().state()['enabled'])

    def test_only_account_selection_can_be_bound_no_model_override(self):
        for voice_id, code in [('unknown', 'voice_unavailable'), ('other', 'voice_not_selected')]:
            self.assertEqual(self.call('voice_backend', provider='codex', action='select',
                                       voice_id=voice_id)['error'], code)
        self.assertEqual(self.call('voice_backend', provider='codex', action='voices',
                                   model=MODEL)['error'], 'model_override_not_allowed')
        self.assertFalse((speech_backend.root() / 'selection.json').exists())
        self.assertEqual(self.choose(), self.choose())
        self.assertTrue(all(path == '/v1/voice/voices' for path, _ in self.requests))
        pause = dict(provider='codex', action='enable', enabled=False, call_id='pause')
        paused = self.call('voice_backend', **pause)
        self.assertTrue(paused['ok'])
        self.assertEqual(self.call('voice_backend', **pause), paused)
        self.assertEqual(self.call('generate_voice', text='test')['error'], 'voice_disabled')
        self.catalog['selected']='other'
        self.assertEqual(self.call('voice_backend', provider='codex', action='enable',
                                   enabled=True, call_id='resume')['error'], 'voice_not_selected')
        self.assertFalse(speech_backend.SpeechStore().state()['enabled'])

    def test_split_generation_send_and_origin_guard(self):
        self.choose()
        for model in codex_voice.MODELS:
            self.cfg['roles']['voice']['model'] = model
            args = dict(text='Проверка', provider='codex', call_id=model, author=model)
            result = self.call('generate_voice', **args)
            self.assertTrue(result['ok'], result)
            self.assertEqual(self.call('generate_voice', **args), result)
            identity = result['generation_id']
            request = self.store.read(identity)['request']
            self.assertEqual(request['author_model'], model)
            self.assertEqual(request['provider'], 'codex')
            self.assertEqual(self.call('voice_job', action='status', generation_id=identity,
                                       author=model)['state'], 'queued')
        self.assertFalse(self.outbound)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.call('send_voice', generation_id=identity, author='')['error'],
                         'model_not_allowed')
        self.assertFalse(self.outbound)
        for _ in range(2):
            self.assertEqual(self.call('send_voice', generation_id=identity,
                                       author=model)['delivery'], 'staged')
        self.assertEqual(len(self.outbound), 1)
        item = self.outbound[0]
        staged = read_intent(item.path)
        self.assertEqual(staged['author_model'], model)
        self.assertEqual(staged['generation_id'], identity)
        self.assertEqual(staged['profile_id'], request['profile_id'])
        self.assertIn('Проверка', self.notes[item.queue_id])
        self.bind(agent._TURN_CHANNEL, agent.ChannelContext(chat_id='666', is_dm=False, owner=False))
        self.assertEqual(self.call('send_voice', generation_id=identity, author=model)['error'],
                         'generation_audience_mismatch')

    def test_no_fallback_or_catalogue_rotation(self):
        self.choose()
        with patch.object(agent.media_audio, 'get_default_backend') as old:
            self.assertIn('generate_voice', agent.TOOL_IMPL['speak']('test'))
            old.assert_not_called()
        self.assertFalse(self.outbound)
        self.assertFalse(agent._speech_author('anthropic', MODEL, {'served_model': MODEL}))
        for author in ('', 'gpt-6.1-sol', 'gpt-6.2-astra', MODEL+'-x'):
            self.assertEqual(self.call('generate_voice', text='test', author=author)['error'],
                             'model_not_allowed')
            self.assertEqual(self.call('voice_backend', action='voices', author=author)['error'],
                             'model_not_allowed')
        self.assertEqual(self.call('generate_voice', text='test', delivery='slow')['error'],
                         'unsupported_delivery')
        self.assertEqual(self.call('generate_voice', text='test', provider='fish')['error'],
                         'voice_provider_changed')
        self.assertFalse(self.store.list())
        self.assertEqual(len(self.requests), 1)
