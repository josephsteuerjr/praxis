"""Private Desk controls: only the installed role and a confirmed account voice.

No account preference writes, chat delivery or public endpoint. A preview is
single-use: retain a request marker, never the submitted text or the audio.
"""
import asyncio
import base64
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sys
import threading
import wave

from . import readers


def failure(code):
    return {'ok': False, 'error': code}


def reserve(identity):
    state = Path(os.environ.get('HELENE_DESK_STATE') or '/desk-state') / 'codex-preview'
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    if state.is_symlink():
        raise ValueError('invalid state')
    try:
        (state / identity).touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return False
    return True


def dispatch(action, call, stop):
    if call.role not in ('owner', 'device'):
        return failure('unauthorized')

    # aiohttp retains handlers after a disconnect. Read only the presence of
    # the transport, never touch the socket from this worker thread.
    def stopped():
        return stop.is_set() or call.disconnected()

    base = readers.tree()
    source = str(base.resolve())
    if source not in sys.path:
        sys.path.append(source)
    try:
        from codex_voice import VoiceClient, VoiceError, require_model
        from speech_backend import CodexProfile, SpeechStore
        from speech_input import native_model
        from xtts_protocol import REQUEST_ID, XttsError
    except ImportError:
        return failure('unavailable')
    def admission_model():
        # Do not import the agent's LLM stack into the thin Desk process.
        cfg = json.loads((base / 'memory/llm.json').read_bytes())
        if not isinstance(cfg, dict):
            raise ValueError('invalid role configuration')
        return require_model(native_model(cfg))

    try:
        store = SpeechStore(base / 'memory/.state/speech')
        if action == 'selection':
            state = store.state()
            return dict(ok=True, selection={k:state[k] for k in
                        ('revision','enabled','provider','voice','model') if k in state})
        body = call.body
        if action != 'status':
            if not isinstance(body, dict):
                return failure('invalid_request')
            fields = {'request_id', 'voice'}
            if action == 'select':
                fields.update(('enabled', 'expected_revision'))
                if body.get('enabled') is True:
                    fields.add('expected_model')
            else:
                fields.update(('text', 'expected_model'))
            if (set(body) != fields
                    or not isinstance(body['request_id'], str) or not REQUEST_ID.fullmatch(body['request_id'])):
                return failure('invalid_request')
            profile = CodexProfile(body['voice'])
            if action == 'select':
                if type(body['enabled']) is not bool or not isinstance(body['expected_revision'], str):
                    return failure('invalid_request')
                if not body['enabled']:
                    # A stop must work even when Relay or the configured author is gone.
                    state = store.state()
                    if state.get('provider') != 'codex' or state.get('voice') != profile.voice:
                        return failure('config_changed')
            elif (not isinstance(body['text'], str) or not body['text'].strip()
                  or len(body['text']) > 400):
                return failure('invalid_text')
        if action != 'select' or body['enabled']:
            model = admission_model()
            if action != 'status' and model != body['expected_model']:
                return failure('model_changed')
            if stopped():
                return failure('cancelled')
            client = VoiceClient()
            catalog = client.voices(model, stopped=stopped)
            if stopped():
                return failure('cancelled')
            # The catalogue can take seconds. Never switch roles underneath a
            # preview or bind that a second client started with another model.
            if model != admission_model():
                return failure('model_changed')
            if action == 'status':
                state = store.state()
                return dict(ok=True, model=model, **catalog, selection={k:state[k] for k in
                            ('revision','enabled','provider','voice') if k in state})
            if catalog['selected'] != profile.voice:
                return failure('voice_not_selected')
        if stopped():
            return failure('cancelled')
        if action == 'select':
            store.mutate(provider='codex', profile=profile, enabled=body['enabled'],
                         request_id=body['request_id'], actor=call.role + ':desk',
                         expected_revision=body['expected_revision'])
            state = store.state()
            if (state['provider'] != 'codex' or state.get('voice') != profile.voice
                    or state['enabled'] != body['enabled']):
                return failure('config_changed')
            return dict(ok=True, selection=state)
        if not reserve(body['request_id']):
            return failure('preview_already_requested')
        buff = io.BytesIO()
        with wave.open(buff, 'wb') as wav, closing(client.speech(model, profile.voice, body['text'],
                                                              stopped=stopped)) as pcm:
            wav.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
            for block in pcm:
                if buff.tell() + len(block) > 2 * 1024**2:
                    return failure('oversized_audio')
                wav.writeframesraw(block)
        return dict(ok=True, mime='audio/wav', data=base64.b64encode(buff.getvalue()).decode('ascii'))
    except (VoiceError, XttsError) as exc:
        return failure(exc.code)
    except (ValueError, OSError, wave.Error):
        return failure('unavailable')


def routes(route):
    def endpoint(action):
        async def handler(call):
            stop = threading.Event()
            try:
                return await asyncio.to_thread(dispatch, action, call, stop)
            finally:
                stop.set()
        return handler
    return (route('GET', '/api/speech/codex', endpoint('status'), private=True),
            route('GET', '/api/speech/codex/selection', endpoint('selection'), private=True),
            route('POST', '/api/speech/codex/select', endpoint('select'), max_body_bytes=4096, private=True),
            route('POST', '/api/speech/codex/preview', endpoint('preview'), max_body_bytes=8192, private=True))
