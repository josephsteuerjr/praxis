"""Run from the candidate root: python -B -m unittest bridge.tests.test_bridge."""
import asyncio
import base64
import contextlib
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import struct
import sys
import unittest
import wave
from unittest.mock import patch

import av
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bridge.choose_voice import choose
from bridge.codex import MODELS, Rpc, VoiceError, child_environment, command
from bridge.dictation import confirm, wav16
from bridge.media import Audio, Backend, Peer, Transcript, Turn, render
from bridge.server import create_app


KEY = 'k' * 40
AUTH = {'Authorization': 'Bearer ' + KEY}
BODY = {'model': MODELS[0], 'voice': 'cove', 'text': 'Добрый вечер!'}
SPEECH, VOICES = '/v1/voice/speech', '/v1/voice/voices'


def fixture(mode='normal'):
    return [sys.executable, '-I', '-B', str(Path(__file__).with_name('peer_fixture.py').resolve()), mode]


class HTTP(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.command = self.enterContext(patch('bridge.codex.command', return_value=fixture()))
        self.enterContext(patch('aioice.ice.get_host_addresses', return_value=['127.0.0.1']))
        self.dictations = []
        self.heard = 'добрый вечер.'
        async def verify(request):
            self.assertEqual(request.headers.get('Authorization'), AUTH['Authorization'])
            body = await request.json()
            self.assertEqual(set(body), {'model', 'wav'})
            self.assertEqual(body['model'], BODY['model'])
            self.dictations.append(base64.b64decode(body['wav'], validate=True))
            return web.json_response({'text': self.heard})
        app = web.Application()
        app.router.add_post('/v1/voice/transcribe', verify)
        verifier = TestServer(app)
        await verifier.start_server()
        self.addAsyncCleanup(verifier.close)
        self.enterContext(patch.dict(os.environ, RELAY_PORT=str(verifier.port)))
        self.client = TestClient(TestServer(create_app(KEY), handler_cancellation=True))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_real_loopback_rtp_with_fake_stdio(self):
        async with asyncio.timeout(16):
            response = await self.client.post(SPEECH, headers=AUTH, json=BODY)
            data = await response.read()
        self.assertEqual(response.status, 200, data[:100])
        self.assertEqual(response.content_type, 'application/x-ndjson')
        self.assertTrue(data.endswith(b'\n'))
        events = [json.loads(row) for row in data.splitlines()]
        self.assertEqual(events.pop(), {'type': 'done'})
        self.assertTrue(all(row['type'] == 'audio' for row in events))
        pcm = b''.join(base64.b64decode(row['pcm'], validate=True) for row in events)
        samples = [s for s, in struct.iter_unpack('<h', pcm)]
        self.assertEqual(self.dictations, [wav16(pcm)])
        with wave.open(io.BytesIO(self.dictations[0])) as wav:
            self.assertEqual(wav.getparams()[:3], (1, 2, 16000))
            self.assertAlmostEqual(wav.getnframes(), len(samples) * 2 / 3, delta=1)
            self.assertGreater(max(s for s, in struct.iter_unpack('<h', wav.readframes(10000))), 1000)
        self.assertTrue(8400 <= len(samples) <= 14400, len(samples))
        self.assertGreater(max(samples), 1000)
        # 1 kHz at 24 kHz mono: 24 samples per cycle, not 48 or interleaved stereo.
        region = samples[1200:7200]
        cycles = sum(x < 0 <= y for x, y in zip(region, region[1:]))
        self.assertAlmostEqual(cycles, 250, delta=3)

    async def test_no_pcm_on_wrong_text_lost_session_or_account_denial(self):
        for mode, error in [('mismatch', 'transcript_mismatch'), ('lost', 'realtime_error'),
                            ('handoff', 'realtime_error'), ('wrong-turn', 'transcript_mismatch'),
                            ('late', 'realtime_error'), ('abnormal', 'realtime_error'),
                            ('trailing-error', 'realtime_error'),
                            ('denied', 'chatgpt_required'), ('reroute', 'model_not_allowed')]:
            with self.subTest(mode=mode):
                self.command.return_value = fixture(mode)
                async with asyncio.timeout(16):
                    response = await self.client.post(SPEECH, headers=AUTH, json=BODY)
                    self.assertGreaterEqual(response.status, 400)
                    self.assertEqual(await response.json(), {'error': error})
        self.assertFalse(self.dictations)

    async def test_delayed_second_burst_and_independent_mismatch(self):
        self.command.return_value = fixture('delayed')
        self.heard = 'Добрый'
        async with asyncio.timeout(16):
            response = await self.client.post(SPEECH, headers=AUTH, json=BODY)
            self.assertEqual(response.status, 502)
            self.assertEqual(await response.json(), {'error': 'transcript_mismatch'})
        self.assertEqual(len(self.dictations), 1)
        with wave.open(io.BytesIO(self.dictations[0])) as wav:
            samples = [abs(s) for s, in struct.iter_unpack('<h', wav.readframes(wav.getnframes()))]
        self.assertGreater(max(samples[:4000]), 1000)
        self.assertLess(max(samples[10000:24000]), 128)
        self.assertGreater(max(samples[28500:]), 1000)

    async def test_disconnect_during_active_rtp_before_headers(self):
        self.command.return_value = fixture('continuous')
        peers, processes = [], []
        def capture():
            peer = Peer()
            peers.append(peer)
            return peer
        real_start = Rpc.start_thread
        async def start(rpc, model):
            processes.append(rpc.process)
            return await real_start(rpc, model)
        with patch('bridge.media.Peer', capture), patch.object(Rpc, 'start_thread', start):
            async with asyncio.timeout(18):
                # Occupy both slots, then disconnect while there is no response to close.
                tasks = [asyncio.create_task(self.client.post(SPEECH, headers=AUTH, json=BODY)) for _ in range(2)]
                try:
                    while len(peers) < 2 or not all(p.audio.voiced_samples for p in peers):
                        await asyncio.sleep(.02)
                    self.assertFalse(any(t.done() for t in tasks))
                    response = await self.client.post(VOICES, headers=AUTH, json={'model': MODELS[0]})
                    self.assertEqual(response.status, 429)
                    await response.read()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                while any(p.returncode is None for p in processes) or any(p.pc.connectionState != 'closed' for p in peers):
                    await asyncio.sleep(.02)
                self.assertEqual(len(processes), 2)
                self.assertTrue(all(p.reader.done() for p in peers))
                self.assertFalse(self.dictations)
                self.command.return_value = fixture()
                response = await self.client.post(VOICES, headers=AUTH, json={'model': MODELS[0]})
                self.assertEqual(response.status, 200)
                await response.read()

    async def test_stalled_reader_aborts_after_timeout(self):
        closed = asyncio.Event()
        async def flood(*args):
            try:
                while True:
                    yield b'\x11\x22' * 48000
            finally:
                closed.set()
        with patch.object(Backend, 'speech', flood), patch('bridge.server.SPEECH_TIMEOUT', .35):
            reader, writer = await asyncio.open_connection('127.0.0.1', self.client.port, limit=1024)
            try:
                data = json.dumps(BODY).encode()
                writer.write((f'POST {SPEECH} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {KEY}\r\n'
                              f'Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n').encode() + data)
                await writer.drain()
                async with asyncio.timeout(5):
                    self.assertIn(b'200', await reader.readline())
                    await closed.wait()
                    # The handler must terminate *while* the client isn't reading.
                    while self.client.server.runner.server.connections:
                        await asyncio.sleep(.02)
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_catalog_and_choice(self):
        response = await self.client.post(VOICES, headers=AUTH, json={'model': MODELS[1]})
        self.assertEqual(await response.json(), {'selected': 'cove', 'voices': ['cove', 'juniper']})
        response = await self.client.post(SPEECH, headers=AUTH, json={**BODY, 'voice': 'juniper'})
        self.assertEqual(response.status, 409)
        self.assertEqual(await response.json(), {'error': 'voice_not_selected'})

    async def test_reject_before_codex(self):
        for headers, body, status in [({}, BODY, 401), ({**AUTH, 'Origin': 'http://example.org'}, BODY, 400),
                                      (AUTH, {**BODY, 'model': 'older'}, 400),
                                      (AUTH, {**BODY, 'text': 'я' * 1501}, 400),
                                      (AUTH, {**BODY, 'voice': '../x'}, 400),
                                      (AUTH, {**BODY, 'text': ' '}, 400),
                                      (AUTH, {**BODY, 'url': 'x'}, 400)]:
            response = await self.client.post(SPEECH, headers=headers, json=body)
            self.assertEqual(response.status, status)
            await response.read()
        self.command.assert_not_called()

    async def test_midstream_error_does_not_finish(self):
        async def broken(*args):
            yield b'\x11\x22'
            raise VoiceError('realtime_error')
        with patch.object(Backend, 'speech', broken):
            response = await self.client.post(SPEECH, headers=AUTH, json=BODY)
            rows = [json.loads(line) for line in (await response.read()).splitlines()]
            self.assertEqual(rows, [{'type': 'audio', 'pcm': 'ESI='}, {'type': 'error', 'error': 'realtime_error'}])


class Guards(unittest.IsolatedAsyncioTestCase):
    async def test_no_retry_or_redirect_on_failed_verification(self):
        calls = []
        async def redirect(request):
            calls.append(request.path)
            raise web.HTTPTemporaryRedirect('/unexpected')
        app = web.Application()
        app.router.add_post('/{tail:.*}', redirect)
        async with TestServer(app) as server:
            with self.assertRaisesRegex(VoiceError, 'bridge_error'):
                await confirm(KEY, server.port, MODELS[0], BODY['text'], b'\x11\x22' * 48000)
        self.assertEqual(calls, ['/v1/voice/transcribe'])

    async def test_timestamp_gap_and_overlap_are_not_concatenated(self):
        for pts in (480, 960 + 24000):
            audio = Audio()
            frame = av.AudioFrame(format='s16', layout='mono', samples=960)
            frame.planes[0].update(bytes(1920))
            frame.time_base = Fraction(1, 48000)
            frame.sample_rate = 48000
            frame.pts = 0
            audio.feed(frame)
            frame.pts = pts
            with self.assertRaisesRegex(VoiceError, 'realtime_error'):
                audio.feed(frame)

    async def test_invalid_or_duplicate_channel_turn(self):
        for extra in ({'id':'other'}, {'start_ms':10}, {'end_ms':-1}, {'end_ms':True},
                      {'role':'user'}, {'transcript':'Other'}, {}):
            turn = Turn()
            turn.message('{"type":"session.started"}')
            turn.message('{"type":"turn.created","turn":{"id":"a","role":"assistant","start_ms":0,"end_ms":1}}')
            item = json.dumps({'type':'turn.done', 'turn':{'id':'a', 'role':'assistant', 'start_ms':0,
                                                         'end_ms':10, 'transcript':'Hello', **extra}})
            turn.message(item)
            if not extra:
                turn.check('Hello')
                turn.message(item)
            with self.assertRaises(VoiceError):
                turn.check('Hello')

    def test_require_explicit_home_without_starting_codex(self):
        with patch.dict(os.environ, {'CODEX_HOME': ''}):
            with self.assertRaisesRegex(VoiceError, 'codex_unavailable'):
                command()

    def test_no_auth_key_reuse_or_forwarding(self):
        with patch.dict(os.environ, {'RELAY_API_KEY': KEY, 'PRAXIS_VOICE_KEY': KEY,
                                     'OPENAI_API_KEY': 'test', 'OPENAI_BASE_URL': 'test'}):
            for key in ('', 'x' * 31, ' ' * 34, KEY):
                with self.assertRaises(ValueError):
                    create_app(key)
            for name in ('PRAXIS_VOICE_KEY', 'OPENAI_API_KEY', 'RELAY_API_KEY', 'OPENAI_BASE_URL'):
                self.assertNotIn(name, child_environment())

    async def test_transcript_and_silence(self):
        proof = Transcript('Был день.')
        proof.observe('transcript/done', {'role': 'assistant', 'text': 'Был'})
        with self.assertRaises(VoiceError):
            proof.verify()
        proof.observe('transcript/done', {'role': 'assistant', 'text': 'день.'})
        proof.verify()
        with self.assertRaises(VoiceError):
            proof.observe('transcript/done', {'role': 'assistant', 'text': 'Что дальше?'})
        with self.assertRaisesRegex(VoiceError, 'audio_missing'):
            Audio().finish()
        proof = Transcript('Был день.')
        proof.observe('item/completed', {'item': {'type': 'frame', 'channels': {
            'voice_transcript': {'role': 'assistant', 'text': 'Был день.'}}}})
        proof.verify()
        with self.assertRaisesRegex(VoiceError, 'realtime_error'):
            proof.observe('itemAdded', {'item': {'type': 'handoff_request'}})
        for name in ('item/started', 'item/completed'):
            with self.assertRaisesRegex(VoiceError, 'realtime_error'):
                proof.observe(name, {'item': {'type': 'function_call'}})

    async def test_stop_on_cancel(self):
        class Media:
            closed = False
            async def offer(self):
                return 'v=offer'
            async def close(self):
                self.closed = True
        class Stub:
            def __init__(self):
                self.calls = []
                self.waiting = asyncio.Event()
            async def call(self, method, params):
                self.calls.append(method)
            async def event(self, thread_id):
                self.waiting.set()
                await asyncio.Future()
        rpc, peer = Stub(), Media()
        task = asyncio.create_task(render(rpc, peer, 't', 'День'))
        await asyncio.wait_for(rpc.waiting.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(rpc.calls, ['thread/realtime/start', 'thread/realtime/stop'])
        self.assertTrue(peer.closed)

    async def test_never_accept_unexpected_server_decisions(self):
        with self.assertRaises(VoiceError):
            Rpc._notification({'method': 'turn/started', 'params': {'threadId': 't'}})
        with self.assertRaises(VoiceError):
            Rpc._notification({'method': 'account/updated', 'params': {'reason': None}})

    async def test_interactive_confirmation_and_readback(self):
        class Settings:
            selected = 'Cove'
            writes = 0
            reads = 0
            async def account(self):
                return {'userId': 'test'}
            async def call(self, method, params):
                if method == 'thread/realtime/listVoices':
                    return {'voices': {'v3': ['cove','juniper']}}
                if method == 'account/voiceSettings/read':
                    self.reads += 1
                    return {'voices': [{'voice': 'Cove'}, {'voice': 'Juniper'}], 'selected': self.selected}
                if method != 'account/voiceSettings/write':
                    raise AssertionError(method)
                self.writes += 1
                self.selected = params['voice']
        rpc = Settings()
        with contextlib.redirect_stdout(io.StringIO()):
            answers = iter(['juniper', 'yes'])
            await choose(rpc, lambda _: next(answers))
            self.assertEqual(rpc.writes, 0)
            answers = iter(['juniper', 'CHANGE DEDICATED ACCOUNT VOICE TO juniper'])
            await choose(rpc, lambda _: next(answers))
        self.assertEqual((rpc.writes, rpc.reads, rpc.selected), (1, 4, 'Juniper'))
