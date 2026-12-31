"""Synthetic account, silent samples, real wire parser and Ogg/Opus codec."""
import asyncio
import base64
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

import httpx

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK), str(DESK/'localharness')]
import deskapp
import runner
import telegram_inputs
from deskd import agentcfg, readers
from localharness import (async_speech, codex_speech, codex_voice, config_cli, owner_stop,
                          probation_settings, speech_client, speech_protocol, voice, voice_bridge)

MODEL = 'gpt-6.3-astra'
PORT = 55012
TOKEN = 'a' * 64
VOICE = 'cove'
REQUEST = 'b' * 32
ENDPOINT = '/api/speech/codex'


def wav(samples=1600):
    out = io.BytesIO()
    with wave.open(out, 'wb') as file:
        file.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        file.writeframes(bytes(samples * 2))
    return out.getvalue()


class Backend(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tree = self.root/'data'
        self.tree.mkdir()
        self.path = self.root/'helene.json'
        self.cfg = {'model': {'model': MODEL, 'framework': 'openai', 'provider': 'chatgpt',
                              'base_url': f'http://127.0.0.1:{PORT}', 'key': 'fake-api'},
                    'relay': {'enabled': True, 'port': PORT}, 'tree': 'data',
                    'voice': {'codex_enabled': True, 'voice': 'codex', 'speak': True,
                              'codex_voice': VOICE, 'recognition': 'codex', 'enabled': True}}
        self.persist()
        self.calls = []
        self.tail = {'type':'done'}
        self.transcript = 'synthetic transcript'
        self.enterContext(patch.object(owner_stop, 'stopped', return_value=False))
        self.enterContext(patch.object(readers, 'tree', return_value=self.tree))
        self.enterContext(patch.object(readers, 'config_path', return_value=self.path))
        self.enterContext(patch.object(voice_bridge, 'voice_key', return_value=TOKEN))
        self.available = self.enterContext(patch.object(voice_bridge, 'available', return_value=True))
        self.enterContext(patch.object(codex_speech, 'VoiceClient', side_effect=lambda port,key:
            codex_voice.VoiceClient(port, key, transport=httpx.MockTransport(self.handle))))

    def persist(self):
        self.path.write_text(json.dumps(self.cfg), encoding='utf8')
        self.rev = str(self.path.stat().st_mtime_ns)

    def handle(self, request):
        self.assertEqual(request.method, 'POST')
        self.assertEqual(request.headers['authorization'], 'Bearer ' + TOKEN)
        self.assertEqual(request.url.host, '127.0.0.1')
        self.assertEqual(request.url.port, PORT)
        body = json.loads(request.content)
        self.assertEqual(body['model'], MODEL)
        action = request.url.path.removeprefix('/v1/voice/')
        self.calls.append((action, body))
        if action == 'voices':
            return httpx.Response(200, json={'selected': VOICE, 'voices': [VOICE,'ash']})
        if action == 'transcribe':
            self.assertEqual(set(body), {'model','wav'})
            data = base64.b64decode(body['wav'], validate=True)
            with wave.open(io.BytesIO(data)) as audio:
                self.assertEqual(audio.getparams()[:3], (1, 2, 16000))
            return httpx.Response(200, json={'text': self.transcript})
        self.assertEqual(action, 'speech')
        self.assertEqual(body['voice'], VOICE)
        self.assertLessEqual(len(body['text'].encode()), 3000)
        events = [{'type': 'audio', 'pcm': base64.b64encode(bytes(n)).decode()} for n in (200, 4000, 880)]
        if self.tail:
            events.append(self.tail)
        return httpx.Response(200, headers={'content-type': 'application/x-ndjson'},
                              content=''.join(json.dumps(e) + '\n' for e in events).encode())

    def rpc(self, body=None, role='owner'):
        answer = asyncio.run(deskapp._tunnel_dispatch('GET' if body is None else 'POST',
            ENDPOINT + ('' if body is None else '/preview'), body, local=True, role=role))
        return answer.get('body', answer)

    def test_owner_catalog_preview_and_wrong_voice(self):
        self.assertEqual(self.rpc(role='device')['status'], 403)
        self.assertEqual(self.calls, [])
        status = self.rpc()
        self.assertEqual(status['selection']['voice'], VOICE)
        self.assertNotIn(TOKEN, str(status))
        self.assertNotIn('fake-api', str(deskapp._voice_config()))
        request = dict(request_id=REQUEST, voice=VOICE, text='preview', expected_model=MODEL)
        self.assertEqual(self.rpc(dict(request, voice='ash'))['error'], 'voice_not_selected')
        self.assertEqual(self.rpc(dict(request, expected_model='wrong'))['error'], 'model_changed')
        preview = self.rpc(request)
        with wave.open(io.BytesIO(base64.b64decode(preview['data']))) as f:
            self.assertEqual(f.getparams()[:4], (1,2,24000,2540))
        self.assertEqual(self.rpc(request)['error'], 'preview_already_requested')
        self.assertEqual([k for k,_ in self.calls].count('speech'), 1)
        self.assertFalse((self.tree/'media').exists())
        self.assertEqual(json.loads(self.path.read_text()), self.cfg)

    def test_validate_normal_and_server_save_with_current_catalog(self):
        old = copy.deepcopy(self.cfg)
        self.cfg['voice'].update(voice='xtts', speak=False)
        self.persist()
        result = config_cli.save(self.path, json.dumps(old), self.rev)
        self.assertEqual(result['code'], 'voice_conflict')
        self.assertTrue(self.rpc()['ok'])
        answer = config_cli.save(self.path, json.dumps(old), self.rev)
        self.assertTrue(answer['ok'], answer)
        self.assertEqual(config_cli.save(self.path, json.dumps(self.cfg), self.rev)['code'], 'stale')
        self.assertTrue(agentcfg.state()['codex_speech'])
        self.assertTrue(agentcfg.save({'voice':self.cfg['voice']},answer['mtime_ns'])['ok'])
        seen = agentcfg.state()['mtime_ns']
        self.assertFalse(agentcfg.save({'voice':old['voice']},seen)['ok'])
        self.assertTrue(self.rpc()['ok'])
        self.assertTrue(agentcfg.save({'voice':old['voice']},seen)['ok'])
        self.assertEqual([k for k,_ in self.calls], ['voices','voices'])
        self.assertEqual(probation_settings.frozen(old), probation_settings.frozen(self.cfg))

    def test_opt_in_and_matching_role_before_network(self):
        for value in (False, None, 'true', 1):
            self.cfg['voice']['codex_enabled'] = value
            self.persist()
            self.assertEqual(self.rpc()['error'], 'voice_disabled')
        self.cfg['voice']['codex_enabled'] = True
        self.cfg['model']['base_url'] = 'https://example.invalid/v1'
        self.persist()
        self.assertEqual(self.rpc()['error'], 'model_not_allowed')
        self.assertEqual(self.calls, [])

    def test_silent_real_ogg_telegram_and_author_gate(self):
        deliveries = []
        def send(path, **kw):
            import av
            self.assertTrue(kw['voice_note'])
            self.assertEqual(kw['chat_id'], '42')
            with av.open(str(path)) as clip:
                self.assertEqual(clip.streams.audio[0].codec_context.name, 'opus')
                deliveries.append(sum(f.samples for f in clip.decode(audio=0)))
            return 'synthetic'
        self.enterContext(patch.multiple(runner, _bot=Mock(deliver_file=send), _agent=Mock(DirectSendRefusal=())))
        service = async_speech.SpeechJobs(self.tree, configuration=lambda:self.cfg,
            cancelled=lambda _:False, delivery=runner.deliver_speech)
        self.addCleanup(service.close)
        params = dict(identity=REQUEST,run_id='synthetic',chat_id='42')
        for author in [None, ('wrong',PORT), (MODEL,PORT+1)]:
            with self.assertRaises(ValueError):
                service.submit('test', '', author=author, **params)
        service.submit('test', '', author=(MODEL,PORT), **params)
        service.pending.join()
        result = service.submit('test', '', author=(MODEL,PORT), **params)
        self.assertEqual(result['status'], 'delivered', result)
        self.assertEqual(deliveries, [5080])
        self.assertEqual([k for k,_ in self.calls], ['speech'])
        self.assertFalse(list((self.tree/'media/tts').glob('*')))

    def test_partial_stream_discarded_no_second_bill(self):
        self.tail = {'type':'error','error':'unknown private provider text'}
        for expected in ['voice_relay_error','speech_already_requested']:
            with self.assertRaisesRegex(codex_voice.VoiceError, expected):
                speech_client.synthesize('private',self.tree,self.tree/'out',configuration=lambda:self.cfg,request_id=REQUEST)
        self.assertFalse((self.tree/'out').exists())
        self.assertEqual(len(self.calls), 1)
        self.tail = None
        self.assertEqual(self.rpc(dict(request_id=REQUEST,voice=VOICE,text='sample',expected_model=MODEL))['error'],
                         'stream_disconnected')

    def test_incoming_window_and_telegram_no_whisper_no_bridge(self):
        self.available.return_value = False
        self.enterContext(patch.multiple(runner, _tree=self.tree, _recognition=None, _voice_config_path=self.path))
        self.enterContext(patch.object(voice, 'library', side_effect=AssertionError('Whisper contacted')))
        self.assertTrue(voice.stt_state(self.tree, self.cfg)['ready'])
        self.assertFalse(voice.speech_state(self.tree, self.cfg)['ready'])
        rel='attachments/stamp/voice-1.wav'
        window = self.tree/'memory/.control/desk_inbox'/rel
        window.parent.mkdir(parents=True)
        window.write_bytes(wav(31 * 16000))
        for _ in range(2):
            self.assertIn(self.transcript, runner._hear_attachments([rel])[0][0])
        self.assertEqual(runner.voice_admission.state(window)['provider'], 'codex')
        telegram = self.tree/'memory/telegram-media/1.wav'
        telegram.parent.mkdir(parents=True)
        telegram.write_bytes(wav())
        record = dict(room='11',sender_id='11',is_dm=True,owner_id='11',input_text='caption',nonce='fixture',
                      message_id='1',row=dict(media_path='memory/telegram-media/1.wav',media_source={'voice':{}},media_kind='audio'))
        self.assertIn(self.transcript, telegram_inputs.prepare(runner,record)['message']['content'])
        self.transcript = '[inaudible]'
        window.write_bytes(wav(2000))
        self.assertNotIn('[inaudible]', runner._transcribe_note(rel))
        runner.voice_admission.retry(window)
        self.assertNotIn('[Транскрипт', runner._transcribe_note(rel))
        self.assertEqual(window.read_bytes(), wav(2000))
        window.write_bytes(wav(601 * 16000))
        self.assertNotIn('[Транскрипт', runner._transcribe_note(rel))
        self.assertEqual([k for k,_ in self.calls], ['transcribe']*3)

    def test_chunking_unicode_and_cancel_before_send(self):
        text = 'тест 🐋! ' * 360
        split = codex_voice.split_text(text)
        self.assertEqual(''.join(split),text)
        self.assertTrue(all(len(item.encode())<=3000 for item in split))
        model, client = codex_speech.client(self.cfg,self.tree,synthesis=True)
        with self.assertRaisesRegex(codex_voice.VoiceError, 'cancelled'):
            list(client.speech(model,VOICE,'test',stopped=lambda:True))
        self.assertEqual(self.calls, [])

    def test_sdk_actual_terminal_not_echoed_request_or_fallback(self):
        import llm
        import agent
        from localharness import boot
        from openai import OpenAI
        cfg = boot._brain_config(self.cfg)
        frame = dict(id='test', object='chat.completion.chunk', created=0, model=MODEL,
                     relay_served_model=MODEL, choices=[dict(index=0,finish_reason='tool_calls',
                     delta={'tool_calls':[dict(index=0,id='one',type='function',
                     function={'name':'speak','arguments':'{"text":"test"}'})]})])
        def answer(request):
            return httpx.Response(200,headers={'content-type':'text/event-stream'},
                                  content=f'data: {json.dumps(frame)}\n\ndata: [DONE]\n\n'.encode())
        transport = httpx.MockTransport(answer)
        cli = self.enterContext(OpenAI(api_key='fixture',base_url=self.cfg['model']['base_url'],
                                    http_client=httpx.Client(transport=transport)))
        cfg['frameworks']['voice_fallback']=cfg['frameworks']['voice_primary']
        self.enterContext(patch.object(llm, '_config', return_value=cfg))
        self.enterContext(patch.object(llm, '_client_for', return_value=cli))
        self.enterContext(patch.dict(llm._TEST_CLIENTS, {'voice_primary':cli,'voice_fallback':cli}))
        def author(framework):
            result = llm._call(framework,MODEL,_resolved=True,messages=[{'role':'user','content':'test'}],
                               system='test',tools=[],max_tokens=10,thinking=None)
            return agent._speech_author(result.framework,result.model,result.provider_observation)
        self.assertEqual(author('voice_primary'),(MODEL,PORT))
        self.assertIsNone(author('voice_fallback'))
        frame['relay_served_model']='other'
        self.assertIsNone(author('voice_primary'))
        frame.pop('relay_served_model')
        self.assertIsNone(author('voice_primary'))


if __name__ == '__main__':
    unittest.main()
