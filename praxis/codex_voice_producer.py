"""Relay PCM → growing private Opus artifact. No Telegram or account authority."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import subprocess

from codex_voice import VOICE, VoiceClient, VoiceError, require_model
from fish_tts_client import opus_seconds
from xtts_protocol import MAX_AUDIO, XttsError, digest, file_digest, validate_intent


def author_id(model):
    try:
        return digest({'provider': 'codex', 'author_model': require_model(model)})
    except VoiceError as exc:
        raise XttsError(exc.code) from None


@dataclass(frozen=True)
class CodexProfile:
    # The author belongs to each turn, not to the persistent voice choice.
    voice: str

    def __post_init__(self):
        if not isinstance(self.voice, str) or not VOICE.fullmatch(self.voice):
            raise XttsError('invalid_voice')

    @property
    def profile_id(self):
        return digest({'schema': 'praxis.codex.voice.v1', 'voice': self.voice})

    def selection(self, model=None):
        result = {'provider': 'codex', 'voice': self.voice, 'profile_id': self.profile_id}
        if model is not None:
            result.update(author_model=model, model_id=author_id(model))
        return result


def _encode(pcm, output):
    # Headerless, mono PCM16LE at 24 kHz. ffmpeg is already in requirements-apt.
    # stdout is the reserved file, not a pipe: no drain thread or stderr deadlock.
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-f', 's16le', '-ar', '24000',
               '-ac', '1', '-i', 'pipe:0', '-c:a', 'libopus', '-b:a', '48k',
               '-f', 'ogg', '-flush_packets', '1', '-page_duration', '20000', 'pipe:1']
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output,
                                   stderr=subprocess.DEVNULL, bufsize=0,
                                   env={k: os.environ[k] for k in ('PATH', 'SystemRoot') if k in os.environ})
    except OSError:
        raise XttsError('encoder_unavailable') from None
    try:
        for chunk in pcm:
            remaining = memoryview(chunk)
            while remaining:
                count = process.stdin.write(remaining)
                if not count:
                    raise XttsError('encoding_failed')
                remaining = remaining[count:]
            if os.fstat(output.fileno()).st_size > MAX_AUDIO:
                raise XttsError('oversized_audio')
        process.stdin.close()
        if process.wait(timeout=15):
            raise XttsError('encoding_failed')
    except (OSError, subprocess.TimeoutExpired):
        raise XttsError('encoding_failed') from None
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdin.close()


class CodexProducer:
    def __init__(self, store):
        self.store = store

    def stream_intent(self, intent, destination, *, stopped=lambda: False):
        request = validate_intent(intent)
        if request.get('provider') != 'codex' or request.get('delivery'):
            raise XttsError('invalid_intent')
        model = request.get('author_model')
        if request['model_id'] != author_id(model):
            raise XttsError('profile_changed')
        profile = self.store.codex_profile(request['profile_id'])
        if stopped():
            raise XttsError('cancelled')
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise XttsError('generation_conflict') from None
        keep = False
        try:
            with os.fdopen(fd, 'wb') as output:
                with closing(VoiceClient().speech(model, profile.voice, request['text'], stopped)) as pcm:
                    _encode(pcm, output)
                os.fsync(output.fileno())
            if stopped():
                raise XttsError('cancelled')
            size = path.stat().st_size
            if size > MAX_AUDIO:
                raise XttsError('oversized_audio')
            text = request['text'].encode('utf-8')
            result = {'request_id': request['request_id'], 'model_id': request['model_id'],
                      'profile_id': profile.profile_id, 'provider': 'codex', 'author_model': model,
                      'voice': profile.voice, 'mime': 'audio/ogg', 'bytes': size,
                      'audio_seconds': opus_seconds(path), 'sha256': file_digest(path),
                      'input_utf8_bytes': len(text), 'provider_input_sha256': hashlib.sha256(text).hexdigest()}
            keep = True
            return result
        except VoiceError as exc:
            raise XttsError(exc.code) from None
        finally:
            if not keep:
                path.unlink(missing_ok=True)
