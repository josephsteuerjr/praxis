"""Private Relay voice transport; no account writes, retries or speaker access.

A PCM prefix is *not* success. Consumers must exhaust speech() and discard
partial artifacts on exceptions. Closing the iterator releases the HTTP stream;
it does not prove that the remote provider stopped.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager, contextmanager
import ipaddress
import json
import os
import re
import struct

import httpx

MODELS = ('gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.3-astra')
VOICE = re.compile(r'[a-z][a-z0-9_-]{0,63}')
DEFAULT_URL = 'http://127.0.0.1:5011/v1'
MAX_SAMPLES = 600 * 16000
MAX_LINE = 256 * 1024
MAX_JSON = 1024 * 1024
MAX_TEXT_BYTES = 3000
_RELAY_ERRORS = frozenset({
    'unauthorized', 'invalid_request', 'model_not_allowed', 'voice_not_selected',
    'voice_unavailable', 'bridge_busy', 'bridge_timeout', 'codex_unavailable',
    'chatgpt_required', 'realtime_error', 'transcript_mismatch', 'audio_missing',
    'bridge_error', 'invalid_wav', 'invalid_text', 'invalid_voice', 'invalid_model',
    'voice_disabled', 'transcription_failed', 'transcription_timeout', 'bridge_unavailable',
    'bridge_stream_failed', 'invalid_voice_response', 'voice_transport_error',
    'subscription_needs_login', 'transcription_rate_limited', 'transcription_unauthorized',
})


class VoiceError(RuntimeError):
    """Only a local code, never provider text, the submitted script or a key."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def require_model(model):
    if not isinstance(model, str) or model not in MODELS:
        raise VoiceError('model_not_allowed')
    return model


def _base_url(value):
    try:
        url = httpx.URL(value)
        if (url.scheme not in ('http', 'https') or not url.host or url.userinfo or
                url.query or url.fragment or url.path.rstrip('/') != '/v1'):
            raise VoiceError('invalid_voice_url')
        if url.scheme == 'http':
            try:
                private = ipaddress.ip_address(url.host).is_loopback
            except ValueError:
                private = url.host in ('localhost', 'host.docker.internal')
            if not private:
                raise VoiceError('invalid_voice_url')
        return str(url).rstrip('/')
    except (ValueError, TypeError, httpx.InvalidURL):
        raise VoiceError('invalid_voice_url') from None


def split_text(text):
    """Split at whitespace where possible, never drop or repeat UTF-8 bytes."""
    if not isinstance(text, str) or not text.strip() or '\0' in text:
        raise VoiceError('invalid_text')
    try:
        text.encode('utf-8')
    except UnicodeError:
        raise VoiceError('invalid_text') from None
    parts = []
    start = 0
    while start < len(text):
        # Bridge validates a complete phrase before playing its first sample.
        # Keep the first one short; prefer punctuation, then a word boundary.
        target = 160 if not parts else MAX_TEXT_BYTES // 4  # At most four bytes per character.
        part = text[start:start + target]
        if start + len(part) < len(text):
            breaks = [m.end() for m in re.finditer(r'[.!?…]\s+|\n', part)]
            if not breaks or breaks[-1] < target // 2:
                breaks = [m.end() for m in re.finditer(r'\s+', part)]
            if breaks and breaks[-1] >= target // 2:
                part = part[:breaks[-1]]
            if len(text) - start <= MAX_TEXT_BYTES and not text[start + len(part):].strip():
                part = text[start:]
                if len(part.encode('utf-8')) > MAX_TEXT_BYTES:
                    raise VoiceError('invalid_text')
        if not part.strip():
            raise VoiceError('invalid_text')
        parts.append(part)
        start += len(part)
    return parts


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate field')
    return result


def _json(raw):
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise VoiceError('invalid_voice_response') from None
    if not isinstance(value, dict):
        raise VoiceError('invalid_voice_response')
    return value


def _read_json(response):
    payload = bytearray()
    for chunk in response.iter_bytes():
        if len(payload) + len(chunk) > MAX_JSON:
            raise VoiceError('invalid_voice_response')
        payload.extend(chunk)
    return _json(payload)


async def _async_json(response):
    payload = bytearray()
    async for chunk in response.aiter_bytes():
        if len(payload) + len(chunk) > MAX_JSON:
            raise VoiceError('invalid_voice_response')
        payload.extend(chunk)
    return _json(payload)


async def _events(response):
    # iter_lines() buffers a newline-free upstream without a size bound.
    pending = bytearray()
    async for chunk in response.aiter_bytes():
        lines = chunk.split(b'\n')
        for i, line in enumerate(lines):
            if len(pending) + len(line) > MAX_LINE:
                raise VoiceError('invalid_voice_response')
            pending.extend(line)
            if i + 1 < len(lines):
                yield _json(pending)
                pending.clear()
    if pending:
        raise VoiceError('stream_disconnected')


def _remote_error(value):
    code = value.get('error')
    if isinstance(code, str) and code in _RELAY_ERRORS:
        raise VoiceError(code)
    raise VoiceError('voice_relay_error')


async def _wait(start, stopped):
    # Cancelling an async read also works while awaiting *headers*, before
    # there is any response to close. No extra thread survives a cancelled job.
    if stopped():
        raise VoiceError('cancelled')
    task = asyncio.create_task(start())
    try:
        while not task.done():
            await asyncio.wait((task,), timeout=.2)
            if stopped():
                raise VoiceError('cancelled')
        return task.result()
    except httpx.TimeoutException:
        raise VoiceError('timeout') from None
    except (httpx.HTTPError, OSError):
        raise VoiceError('worker_disconnected') from None
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class VoiceClient:
    def __init__(self, base_url=None, key=None, *, transport=None):
        self.base_url = _base_url(os.getenv('PRAXIS_VOICE_URL', DEFAULT_URL)
                                  if base_url is None else base_url)
        key = os.getenv('PRAXIS_VOICE_KEY', '') if key is None else key
        if not isinstance(key, str) or not re.fullmatch(r'[!-~]{32,256}', key):
            raise VoiceError('voice_not_configured')
        self._key = key
        self._transport = transport

    @contextmanager
    def _post(self, path, body, accept='application/json'):
        headers = {'Authorization': 'Bearer ' + self._key, 'Accept': accept,
                   'Accept-Encoding': 'identity'}
        timeout = httpx.Timeout(900 if path == 'transcribe' else 120, connect=5, write=60)
        try:
            with httpx.Client(transport=self._transport, trust_env=False, timeout=timeout,
                              follow_redirects=False) as client:
                with client.stream('POST', self.base_url + '/voice/' + path,
                                   headers=headers, json=body) as response:
                    mime = response.headers.get('content-type', '').partition(';')[0].strip().lower()
                    if response.status_code != 200:
                        if mime == 'application/json':
                            _remote_error(_read_json(response))
                        raise VoiceError('voice_relay_error')
                    if mime != accept:
                        raise VoiceError('invalid_voice_response')
                    yield response
        except httpx.TimeoutException:
            raise VoiceError('timeout') from None
        except (httpx.HTTPError, OSError):
            raise VoiceError('worker_disconnected') from None

    @asynccontextmanager
    async def _async_post(self, path, body, accept):
        headers = {'Authorization': 'Bearer ' + self._key, 'Accept': accept,
                   'Accept-Encoding': 'identity'}
        timeout = httpx.Timeout(360 if path == 'speech' else 120, connect=5, write=60)
        async with httpx.AsyncClient(transport=self._transport, trust_env=False, timeout=timeout,
                                     follow_redirects=False) as client:
            async with client.stream('POST', self.base_url + '/voice/' + path,
                                     headers=headers, json=body) as response:
                mime = response.headers.get('content-type', '').partition(';')[0].strip().lower()
                if response.status_code != 200:
                    if mime == 'application/json':
                        _remote_error(await _async_json(response))
                    raise VoiceError('voice_relay_error')
                if mime != accept:
                    raise VoiceError('invalid_voice_response')
                yield response

    async def _catalog(self, body):
        async with self._async_post('voices', body, 'application/json') as response:
            return await _async_json(response)

    def voices(self, model, *, stopped=None):
        """Use the cancellable form in a worker thread, as for speech()."""
        body = {'model': require_model(model)}
        if stopped is None:
            with self._post('voices', body) as response:
                result = _read_json(response)
        else:
            result = asyncio.run(_wait(lambda: self._catalog(body), stopped))
        voices, selected = result.get('voices'), result.get('selected')
        if (set(result) != {'voices', 'selected'} or not isinstance(voices, list) or
                not all(isinstance(v, str) and VOICE.fullmatch(v) for v in voices) or
                len(set(voices)) != len(voices) or (selected is not None and selected not in voices)):
            raise VoiceError('invalid_voice_response')
        return {'voices': voices, 'selected': selected}

    def transcribe(self, model, wav: bytes) -> str:
        require_model(model)
        if not isinstance(wav, bytes) or not 46 <= len(wav) <= 44 + 2 * MAX_SAMPLES or len(wav) % 2:
            raise VoiceError('invalid_wav')
        expected = struct.pack('<4sI8sIHHIIHH4sI', b'RIFF', len(wav)-8, b'WAVEfmt ',
                               16, 1, 1, 16000, 32000, 2, 16, b'data', len(wav)-44)
        if wav[:44] != expected:
            raise VoiceError('invalid_wav')
        body = {'model': model, 'wav': base64.b64encode(wav).decode('ascii')}
        with self._post('transcribe', body) as response:
            result = _read_json(response)
        text = result.get('text')
        if set(result) != {'text'} or not isinstance(text, str):
            raise VoiceError('invalid_voice_response')
        if not text.strip():
            raise VoiceError('transcription_failed')
        return text

    def speech(self, model, voice, text, stopped=lambda: False):
        """Synchronous iterator for a worker thread (not the event-loop thread)."""
        require_model(model)
        if not isinstance(voice, str) or not VOICE.fullmatch(voice):
            raise VoiceError('invalid_voice')
        with asyncio.Runner() as loop:
            for part in split_text(text):
                stream = self._speech_part({'model': model, 'voice': voice, 'text': part})
                try:
                    while (pcm := loop.run(_wait(lambda: anext(stream, None), stopped))) is not None:
                        yield pcm
                finally:
                    loop.run(stream.aclose())

    async def _speech_part(self, body):
        done = heard = False
        async with self._async_post('speech', body, 'application/x-ndjson') as response:
            async for event in _events(response):
                if done:
                    raise VoiceError('invalid_voice_response')
                kind = event.get('type')
                if kind == 'error':
                    _remote_error(event)
                if event == {'type': 'done'}:
                    done = True
                    continue
                if kind != 'audio' or set(event) != {'type', 'pcm'} or not isinstance(event['pcm'], str):
                    raise VoiceError('invalid_voice_response')
                try:
                    pcm = base64.b64decode(event['pcm'], validate=True)
                except ValueError:
                    raise VoiceError('invalid_audio') from None
                if not pcm or len(pcm) % 2:
                    raise VoiceError('invalid_audio')
                heard = True
                yield pcm
        if not done:
            raise VoiceError('stream_disconnected')
        if not heard:
            raise VoiceError('audio_missing')
