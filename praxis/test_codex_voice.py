"""Relay contract without a network, an account, or an audio device."""
import asyncio
import base64
import io
import json
import os
import unittest
from unittest import mock
import wave

import httpx

from codex_voice import (DEFAULT_URL, MAX_LINE, MAX_SAMPLES, VoiceClient,
                         VoiceError, require_model, split_text)

KEY = 'fake-only-never-a-real-token-00000000'
MODEL = 'gpt-6.2-sol'
AUDIO = b'{"type":"audio","pcm":"AQI="}\n'
DONE = b'{"type":"done"}\n'


def wav(samples=1, rate=16000):
    fp = io.BytesIO()
    with wave.open(fp, 'wb') as audio:
        audio.setparams((1, 2, rate, samples, 'NONE', ''))
        audio.writeframes(bytes(samples * 2))
    return fp.getvalue()


class Fragments(httpx.AsyncByteStream):
    def __init__(self, fragments):
        self.fragments = fragments
        self.closed = False

    async def __aiter__(self):
        for chunk in self.fragments:
            yield chunk

    async def aclose(self):
        self.closed = True


def stream_response(*chunks):
    return httpx.Response(200, headers={'content-type': 'application/x-ndjson; charset=UTF-8'},
                          stream=Fragments(chunks))


def client(handler):
    return VoiceClient(DEFAULT_URL, KEY, transport=httpx.MockTransport(handler))


class RelayContract(unittest.TestCase):
    def test_identity_url_and_key_before_network(self):
        for model in ('gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.3-astra'):
            self.assertEqual(require_model(model), model)
        handler = mock.Mock()
        for model in (None, '', 'gpt-6.1', 'gpt-6.2-sol-preview', 'openai:gpt-6.2-sol', 'GPT-6.2-SOL'):
            with self.assertRaisesRegex(VoiceError, 'model_not_allowed'):
                list(client(handler).speech(model, 'coral', 'Hi'))
            with self.assertRaises(VoiceError): client(handler).voices(model)
            with self.assertRaises(VoiceError): client(handler).transcribe(model, wav())
        handler.assert_not_called()
        for key in ('', 'a'*31, 'a'*257, 'Ж'*32, KEY + '\n'):
            with self.assertRaisesRegex(VoiceError, 'voice_not_configured'):
                VoiceClient(DEFAULT_URL, key)
        for url in ('http://public.example/v1', 'http://10.0.0.1/v1', 'http://127.0.0.1:99/v1?foo',
                    'https://x:y@domain.example/v1', 'file:///v1', 'http://localhost/v1/voice'):
            with self.assertRaisesRegex(VoiceError, 'invalid_voice_url'):
                VoiceClient(url, KEY)
        for url in ('http://host.docker.internal:5011/v1', 'http://[::1]:5011/v1', 'https://private.example/v1'):
            self.assertEqual(VoiceClient(url, KEY).base_url, url)
        with mock.patch.dict(os.environ, {'PRAXIS_VOICE_KEY': KEY, 'PRAXIS_VOICE_URL': DEFAULT_URL + '/'}):
            self.assertEqual(VoiceClient().base_url, DEFAULT_URL)

    def test_catalog_and_canonical_wav_only(self):
        calls = []
        def relay(request):
            self.assertEqual(request.method, 'POST')
            self.assertEqual(request.headers['authorization'], 'Bearer ' + KEY)
            calls.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json=({'voices': ['coral', 'ash'], 'selected': 'ash'}
                                            if len(calls) == 1 else {'text': 'Расшифровка.'}))
        voice = client(relay)
        self.assertEqual(voice.voices(MODEL)['selected'], 'ash')
        self.assertEqual(voice.transcribe(MODEL, wav()), 'Расшифровка.')
        self.assertEqual(calls, [('/v1/voice/voices', {'model': MODEL}),
                                 ('/v1/voice/transcribe', {'model': MODEL, 'wav': base64.b64encode(wav()).decode()})])
        for bad in (wav(0), wav(rate=24000), wav()[:-1], wav() + b'\0\0', wav(MAX_SAMPLES + 1)):
            with self.assertRaisesRegex(VoiceError, 'invalid_wav'):
                voice.transcribe(MODEL, bad)
        self.assertEqual(len(calls), 2)
        for result in ({'voices':['coral'], 'selected':'ash'}, {'voices':['A'], 'selected':None},
                       {'voices':['ash','ash'], 'selected':'ash'}, {'voices':[]}):
            with self.assertRaisesRegex(VoiceError, 'invalid_voice_response'):
                client(lambda _: httpx.Response(200, json=result)).voices(MODEL)

    def test_chunk_framing_authorization_and_exact_long_text(self):
        calls = []
        def relay(request):
            self.assertEqual(request.url.path, '/v1/voice/speech')
            self.assertEqual(request.headers['authorization'], 'Bearer ' + KEY)
            body = json.loads(request.content)
            self.assertEqual(set(body), {'voice', 'model', 'text'})
            self.assertEqual((body['voice'], body['model']), ('coral', MODEL))
            self.assertTrue(0 < len(body['text'].encode()) <= 3000)
            calls.append(body['text'])
            return stream_response(AUDIO[:1], AUDIO[1:] + AUDIO + DONE[:3], DONE[3:])
        text = 'Добрый вечер. ' * 200 + '🪼' * 990 + 'Конец.'
        pcm = list(client(relay).speech(MODEL, 'coral', text))
        self.assertEqual(pcm, [b'\1\2'] * (2 * len(calls)))
        self.assertGreater(len(calls), 1)
        self.assertEqual(''.join(calls), text)
        self.assertEqual(calls, split_text(text))
        self.assertEqual(split_text('a' * 160 + '\n'), ['a' * 160 + '\n'])
        with self.assertRaisesRegex(VoiceError, 'invalid_text'):
            split_text('x\x00y')

    def test_no_retry_redirect_or_raw_error(self):
        for status, error in ((307, KEY), (503, 'bridge_busy')):
            handler = mock.Mock(return_value=httpx.Response(status, json={'error': error},
                                                          headers={'Location': 'https://elsewhere.invalid'}))
            with self.assertRaises(VoiceError) as failure:
                list(client(handler).speech(MODEL, 'ash', 'hi'))
            self.assertEqual(failure.exception.code, 'bridge_busy' if status == 503 else 'voice_relay_error')
            handler.assert_called_once()
        for payload, code in ((AUDIO, 'stream_disconnected'), (DONE, 'audio_missing'),
                              (AUDIO + DONE + DONE, 'invalid_voice_response'),
                              (AUDIO + b'{"type":"error","error":"transcript_mismatch"}\n', 'transcript_mismatch'),
                              (b'{"type":"audio","pcm":"xz=="}\n', 'invalid_audio'),
                              (b'x'*(MAX_LINE+1), 'invalid_voice_response')):
            response = stream_response(payload)
            with self.assertRaisesRegex(VoiceError, code):
                list(client(lambda _: response).speech(MODEL, 'ash', 'hi'))
            self.assertTrue(response.is_closed)

    def test_cancel_before_headers_and_close_midstream(self):
        started = []
        async def stalled(_):
            started.append(True)
            try:
                await asyncio.sleep(10)
                self.fail('request was not interrupted')
            finally:
                started.append(False)
        with self.assertRaisesRegex(VoiceError, 'cancelled'):
            list(client(stalled).speech(MODEL, 'ash', 'hi', stopped=lambda: bool(started)))
        self.assertEqual(started, [True, False])
        response = stream_response(AUDIO, DONE)
        stream = client(lambda _: response).speech(MODEL, 'ash', 'hi')
        self.assertEqual(next(stream), b'\1\2')
        self.assertFalse(response.is_closed)
        stream.close()
        self.assertTrue(response.is_closed)
