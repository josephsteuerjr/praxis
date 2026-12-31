"""One independent check of the actual, finalized audio via private Relay."""
import base64
import io
import json
import re
import sys
import unicodedata
import wave
from array import array

import aiohttp
import av

from .codex import VoiceError


def wav16(pcm):
    """Resample exactly the PCM16LE bytes we will release, including the tail."""
    out = io.BytesIO()
    resampler = av.AudioResampler(format='s16', layout='mono', rate=16000)
    with wave.open(out, 'wb') as wav:
        wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        for offset in range(0, len(pcm) + 48000, 48000):
            block = pcm[offset:offset + 48000]
            frame = None
            if block:
                frame = av.AudioFrame(format='s16', layout='mono', samples=len(block) // 2)
                frame.sample_rate = 24000
                frame.planes[0].update(_swap(block))
            for samples in resampler.resample(frame):
                # wave consumes native-endian samples and writes little-endian WAV.
                wav.writeframesraw(bytes(samples.planes[0])[:samples.samples * 2])
    return out.getvalue()


def _swap(block):
    if sys.byteorder == 'little':
        return block
    data = array('h', block)
    data.byteswap()
    return data.tobytes()


def _words(text):
    # Dictation chooses its own case and punctuation. No fuzzy matching,
    # number expansion, suffix tolerance or transcript hints to the recognizer.
    return re.findall(r'\w+', unicodedata.normalize('NFC', text).casefold())


async def confirm(key, relay_port, model, text, pcm):
    if type(relay_port) is not int or not 1 <= relay_port <= 65535:
        raise VoiceError('bridge_error')
    expected = _words(text)
    if not expected:
        raise VoiceError('transcript_mismatch')
    url = f'http://127.0.0.1:{relay_port}/v1/voice/transcribe'
    headers = {'Authorization': 'Bearer ' + key, 'Accept-Encoding': 'identity'}
    body = {'model': model, 'wav': base64.b64encode(wav16(pcm)).decode('ascii')}
    timeout = aiohttp.ClientTimeout(total=190, connect=5)
    try:
        async with aiohttp.ClientSession(trust_env=False, auto_decompress=False, timeout=timeout) as client:
            async with client.post(url, headers=headers, json=body, allow_redirects=False) as response:
                if response.status != 200 or response.content_type != 'application/json':
                    raise VoiceError('bridge_error')
                raw = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    if len(raw) + len(chunk) > 65536:
                        raise VoiceError('bridge_error')
                    raw.extend(chunk)
        result = json.loads(raw.decode('utf-8'))
    except (aiohttp.ClientError, ValueError, RecursionError):
        raise VoiceError('bridge_error') from None
    if not isinstance(result, dict) or set(result) != {'text'} or not isinstance(result['text'], str):
        raise VoiceError('bridge_error')
    if _words(result['text']) != expected:
        raise VoiceError('transcript_mismatch')
