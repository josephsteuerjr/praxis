"""Private account-voice catalogue and one-shot samples. Never change the account."""
import asyncio
import base64
import threading
import wave

from localharness import codex_speech, owner_stop, speech_protocol
from localharness.config_transaction import read_snapshot
from . import readers


def dispatch(call, preview, stop):
    if call.role != 'owner':
        return {'ok': False, 'error': 'unauthorized'}
    path, tree = readers.config_path(), readers.tree().resolve()
    if path is None:
        return {'ok': False, 'error': 'voice_not_configured'}
    try:
        cfg, revision = read_snapshot(path)
        generation = owner_stop.pause_generation(tree)
        def stopped():
            return (stop.is_set() or call.disconnected() or speech_protocol.blocked(tree)
                    or (generation or {}).get('paused') is True
                    or readers.tree().resolve() != tree or readers.config_path() != path
                    or str(path.stat().st_mtime_ns) != revision
                    or owner_stop.pause_generation(tree) != generation)
        body = call.body
        if preview:
            if (not isinstance(body, dict) or set(body) != {'request_id','voice','text','expected_model'}
                    or not speech_protocol.identity(body.get('request_id'))):
                return {'ok': False, 'error': 'invalid_request'}
            if not isinstance(body['text'], str) or not body['text'].strip() or len(body['text']) > 400:
                return {'ok': False, 'error': 'invalid_text'}
            codex_speech.name(body['voice'])
        if stopped():
            return {'ok': False, 'error': 'cancelled'}
        model, client = codex_speech.client(cfg, tree, synthesis=True)
        if preview and model != body['expected_model']:
            return {'ok': False, 'error': 'model_changed'}
        catalog = client.voices(model, stopped=stopped)
        if stopped():
            return {'ok': False, 'error': 'config_changed'}
        codex_speech.remember(tree, revision, model, catalog['selected'])
        if not preview:
            flags = cfg['voice']
            provider = flags.get('voice') or 'xtts'
            selection = {'provider': provider, 'revision': revision, 'enabled': flags.get('speak') is True}
            if provider == 'codex':
                selection['voice'] = flags.get('codex_voice') or ''
            return dict(ok=True, model=model, selection=selection, **catalog)
        if catalog['selected'] != body['voice']:
            return {'ok': False, 'error': 'voice_not_selected'}
        codex_speech.reserve(tree, body['request_id'], 'preview')
        data = codex_speech.preview(client, model, body['voice'], body['text'], stopped)
        if stopped():
            return {'ok': False, 'error': 'cancelled'}
        return {'ok': True, 'mime': 'audio/wav', 'data': base64.b64encode(data).decode('ascii')}
    except codex_speech.VoiceError as exc:
        return {'ok': False, 'error': exc.code}
    except (ValueError, OSError, RuntimeError, wave.Error):
        return {'ok': False, 'error': 'unavailable'}


async def request(call, *, preview):
    stop = threading.Event()
    try:
        return await asyncio.to_thread(dispatch, call, preview, stop)
    finally:
        stop.set()
