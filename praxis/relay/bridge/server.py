"""Private loopback HTTP interface for Praxis Relay. No public or browser mode."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import re
from contextlib import aclosing

from aiohttp import web

from .codex import MODELS, VOICE, VoiceError
from .media import Backend


NO_STORE = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
SPEECH_TIMEOUT = 300


def parse_body(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError('duplicate key')
    return obj


async def validate(request, bearer, speech):
    auth = request.headers.getall('Authorization', [])
    if len(auth) != 1 or not auth[0].isascii() or not hmac.compare_digest(auth[0], bearer):
        raise VoiceError('unauthorized', 401)
    if (request.content_type != 'application/json' or 'Content-Encoding' in request.headers
            or 'Origin' in request.headers or request.query_string):
        raise VoiceError('invalid_request', 400)
    try:
        body = json.loads((await request.read()).decode('utf-8'), object_pairs_hook=parse_body)
        fields = {'model', 'text', 'voice'} if speech else {'model'}
        if not isinstance(body, dict) or set(body) != fields or not all(isinstance(v, str) for v in body.values()):
            raise ValueError()
        if speech and (not VOICE.fullmatch(body['voice']) or not body['text'].strip()
                       or '\x00' in body['text'] or len(body['text'].encode('utf-8')) > 3000):
            raise ValueError()
    except (ValueError, RecursionError, web.HTTPRequestEntityTooLarge):
        raise VoiceError('invalid_request', 400) from None
    if body['model'] not in MODELS:
        raise VoiceError('model_not_allowed', 400)
    return body


def line(kind, **fields):
    return (json.dumps({'type': kind, **fields}, separators=(',', ':')) + '\n').encode('ascii')


def create_app(key, backend=None):
    if (not isinstance(key, str) or not re.fullmatch(r'[!-~]{32,256}', key)
            or key in (os.getenv('RELAY_API_KEY'), os.getenv('RELAY_ADMIN_KEY'))):
        raise ValueError('Set a dedicated PRAXIS_VOICE_KEY (32–256 printable ASCII, no spaces)')
    bearer = 'Bearer ' + key
    if backend is None:
        relay_port = int(os.getenv('RELAY_PORT', '5011'))
        if not 1 <= relay_port <= 65535 or relay_port == int(os.getenv('PRAXIS_VOICE_BRIDGE_PORT', '5027')):
            raise ValueError('Set RELAY_PORT to the separate private Relay port')
        backend = Backend(key, relay_port)
    gate = asyncio.Semaphore(2)

    async def handle(request):
        speech = request.path.endswith('/speech')
        stream = None
        try:
            async with asyncio.timeout(10):
                body = await validate(request, bearer, speech)
            if gate.locked():
                raise VoiceError('bridge_busy', 429)
            async with gate, asyncio.timeout(SPEECH_TIMEOUT if speech else 50):
                if not speech:
                    return web.json_response(await backend.voices(body['model']), headers=NO_STORE)
                async with aclosing(backend.speech(body['model'], body['voice'], body['text'])) as audio:
                    async for block in audio:
                        if not block or len(block) % 2 or len(block) > 96_000:
                            raise VoiceError('realtime_error')
                        if stream is None:
                            stream = web.StreamResponse(headers=NO_STORE)
                            stream.content_type = 'application/x-ndjson'
                            await stream.prepare(request)
                        await stream.write(line('audio', pcm=base64.b64encode(block).decode('ascii')))
                if stream is None:
                    raise VoiceError('audio_missing')
                await stream.write_eof(line('done'))
                return stream
        except VoiceError as exc:
            code, status = exc.code, exc.status
        except TimeoutError:
            code, status = 'bridge_timeout', 504
        except Exception:
            # Never include app-server, account, SDP, text or media details.
            code, status = 'bridge_error', 502
        if stream is None or not stream.prepared:
            return web.json_response({'error': code}, status=status, headers=NO_STORE)
        if code != 'bridge_timeout':
            try:
                async with asyncio.timeout(1):
                    await stream.write_eof(line('error', error=code))
                return stream
            except (TimeoutError, ConnectionError):
                pass  # No terminal can be delivered. Abort even queued bytes.
        stream.force_close()
        if request.transport is not None:
            request.transport.abort()
        return stream

    app = web.Application(client_max_size=24 * 1024, handler_args={'auto_decompress': False})
    app.router.add_post('/v1/voice/voices', handle)
    app.router.add_post('/v1/voice/speech', handle)
    return app


def main():
    port = int(os.getenv('PRAXIS_VOICE_BRIDGE_PORT', '5027'))
    if not 1 <= port <= 65535:
        raise ValueError('Invalid PRAXIS_VOICE_BRIDGE_PORT')
    web.run_app(create_app(os.getenv('PRAXIS_VOICE_KEY')), host='127.0.0.1', port=port,
                handler_cancellation=True, access_log=None, shutdown_timeout=10)


if __name__ == '__main__':
    main()
