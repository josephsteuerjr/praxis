"""Private Relay catalogue cancellation and ambiguous-response regressions."""
import asyncio
import json
import unittest
from unittest.mock import Mock

import httpx

from codex_voice import VoiceError
from test_codex_voice import AUDIO, DONE, KEY, MODEL, Fragments, client, stream_response, wav


class Transport(unittest.TestCase):
    def test_cancellable_catalog_preserves_request_and_remote_errors(self):
        catalog = {'voices': ['cove'], 'selected': 'cove'}
        calls = []

        def relay(request):
            calls.append(request.url.path)
            self.assertEqual(request.headers['authorization'], 'Bearer ' + KEY)
            self.assertEqual(json.loads(request.content), {'model': MODEL})
            if len(calls) == 1:
                return httpx.Response(200, json=catalog)
            return httpx.Response(429, json={'error': 'bridge_busy'})

        api = client(relay)
        self.assertEqual(api.voices(MODEL, stopped=lambda: False), catalog)
        with self.assertRaisesRegex(VoiceError, 'bridge_busy'):
            api.voices(MODEL, stopped=lambda: False)
        self.assertEqual(calls, ['/v1/voice/voices'] * 2)

    def test_cancel_catalog_before_request_headers_and_during_body(self):
        unused = Mock()
        with self.assertRaisesRegex(VoiceError, 'cancelled'):
            client(unused).voices(MODEL, stopped=lambda: True)
        unused.assert_not_called()
        steps = []

        async def stall(_):
            steps.append('entered')
            try:
                await asyncio.sleep(5)
                self.fail('request was not interrupted')
            finally:
                steps.append('closed')

        with self.assertRaisesRegex(VoiceError, 'cancelled'):
            client(stall).voices(MODEL, stopped=lambda: bool(steps))
        self.assertEqual(steps, ['entered', 'closed'])
        steps.clear()

        class Stalled(Fragments):
            async def __aiter__(self):
                yield b'{"voices":'
                await stall(None)

        stream = Stalled(())
        response = httpx.Response(200, headers={'content-type': 'application/json'}, stream=stream)
        with self.assertRaisesRegex(VoiceError, 'cancelled'):
            client(lambda _: response).voices(MODEL, stopped=lambda: bool(steps))
        self.assertEqual(steps, ['entered', 'closed'])
        self.assertTrue(stream.closed)
        self.assertTrue(response.is_closed)

    def test_ambiguous_frames_and_partial_or_empty_dictation_are_not_success(self):
        for frame in (b'{"type":"error","type":"done"}\n', b'{"type":"done","error":"bad"}\n',
                      b'{"type":"audio","pcm":"AQI=","error":"bad"}\n' + DONE):
            with self.assertRaisesRegex(VoiceError, 'invalid_voice_response'):
                list(client(lambda _: stream_response(AUDIO + frame)).speech(MODEL, 'cove', 'Hi'))
        for status, payload in [(206, {'text': 'partial'}), (200, {'text': '  '}),
                                (200, {'text': 'ambiguous', 'error': 'failed'})]:
            with self.assertRaises(VoiceError):
                client(lambda _: httpx.Response(status, json=payload)).transcribe(MODEL, wav())
