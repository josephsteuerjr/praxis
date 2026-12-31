"""Per-agent Relay voice admission. No secrets in configuration or model prompts.

The local catalogue receipt lets both settings writers check a selection without
holding their configuration lock over a bridge call. It does NOT authorize audio:
Relay checks the account's selection again at each speech request.
"""
from __future__ import annotations

from contextlib import closing
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit
import wave

from . import speech_protocol as ipc
from .codex_voice import VOICE, VoiceClient, VoiceError, require_model
from .private_files import write_private


def route(cfg):
    """Use exactly this profile's ChatGPT primary, never its API or fallback."""
    if (cfg.get('voice') or {}).get('codex_enabled') is not True:
        raise VoiceError('voice_disabled')
    relay, model = cfg.get('relay') or {}, cfg.get('model') or {}
    from deskd.readers import RELAY_PORT_DEFAULT
    port = relay.get('port') or RELAY_PORT_DEFAULT
    try:
        address = urlsplit(model.get('base_url') or '')
        if (relay.get('enabled') is not True or type(port) is not int or not 1 <= port <= 65535
                or (model.get('framework') or 'openai') != 'openai'
                or address.scheme != 'http' or address.hostname not in ('127.0.0.1', 'localhost')
                or address.username is not None or address.port != port or address.query or address.fragment
                or address.path.rstrip('/') not in ('', '/v1', '/v1/praxis-speed-v1')):
            raise VoiceError('model_not_allowed')
    except (ValueError, TypeError, AttributeError):
        raise VoiceError('model_not_allowed') from None
    return require_model(model.get('model')), port


def client(cfg, tree, *, synthesis):
    model, port = route(cfg)
    from . import voice_bridge

    def check_transport(expected=None):
        key = voice_bridge.voice_key(cfg, tree, live=True)
        if not key or (expected is not None and key != expected):
            raise VoiceError('voice_not_configured')
        if synthesis and not voice_bridge.available(cfg, tree):
            raise VoiceError('bridge_unavailable')
        return key

    # A long preview may issue several POSTs across a roster refresh.
    key = check_transport()
    transport = VoiceClient(port, key)
    transport.before_send = lambda: check_transport(key)
    return model, transport


def name(value):
    if not isinstance(value, str) or not VOICE.fullmatch(value):
        raise VoiceError('invalid_voice')
    return value


def _receipt(tree):
    return Path(tree) / 'memory/.state/codex-preview/selection.json'


def remember(tree, revision, model, selected):
    value = {'revision': str(revision), 'model': model, 'voice': selected, 'time': time.time()}
    write_private(_receipt(tree), json.dumps(value).encode())


def validate_change(previous, cfg, path, revision):
    """Check only activation/binding changes. An offline user can always pause."""
    before, after = previous.get('voice') or {}, cfg.get('voice') or {}
    if not isinstance(after, dict) or after.get('codex_enabled') is not True:
        return
    if not isinstance(before, dict):
        before = {}
    def active(v):
        return (v.get('voice') == 'codex' and v.get('speak') is True
                and v.get('codex_enabled') is True)
    if not active(after) or (active(before) and before.get('codex_voice') == after.get('codex_voice')):
        return
    model, port = route(cfg)
    if not revision or route(previous) != (model, port) or previous.get('tree') != cfg.get('tree'):
        raise VoiceError('config_changed')
    tree = (Path(path).parent / (previous.get('tree') or 'data')).resolve()
    proof = ipc.read(_receipt(tree))
    if (proof.get('revision') != str(revision) or proof.get('model') != model
            or proof.get('voice') != name(after.get('codex_voice'))
            or type(proof.get('time')) not in (int, float) or not 0 <= time.time() - proof['time'] <= 600):
        raise VoiceError('voice_not_selected')


def reserve(tree, identity, lane):
    if not ipc.identity(identity):
        raise VoiceError('invalid_request')
    folder = Path(tree) / 'memory/.state' / ('codex-' + lane)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (folder / identity).open('xb') as fp:
            fp.write(b'started\n')
            fp.flush()
            os.fsync(fp.fileno())
    except FileExistsError:
        raise VoiceError(lane + '_already_requested') from None


def preview(transport, model, voice, text, stopped):
    out = io.BytesIO()
    with wave.open(out, 'wb') as wav, closing(transport.speech(model, voice, text, stopped)) as pcm:
        wav.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
        for chunk in pcm:
            if out.tell() + len(chunk) + 44 > 2 * 1024**2:
                raise VoiceError('oversized_audio')
            wav.writeframesraw(chunk)
    return out.getvalue()


def _opus(transport, model, voice, text, stopped):
    # The base runtime ships PyAV for incoming media; never shell out, launch
    # XTTS or require its optional libraries for a subscription voice note.
    import av
    out = io.BytesIO()
    with av.open(out, 'w', 'ogg') as sink:
        stream = sink.add_stream('libopus', rate=24000)
        stream.layout = 'mono'
        stream.bit_rate = 48000
        samples = 0
        with closing(transport.speech(model, voice, text, stopped)) as pcm:
            for block in pcm:
                count = len(block) // 2
                if samples + count > 24000 * 1800:
                    raise VoiceError('oversized_audio')
                frame = av.AudioFrame(format='s16', layout='mono', samples=count)
                frame.sample_rate = 24000
                frame.time_base = Fraction(1, 24000)
                frame.pts = samples
                frame.planes[0].update(block)
                samples += count
                sink.mux(stream.encode(frame))
        sink.mux(stream.encode(None))
    return out.getvalue()


def synthesize(text, tree, output_dir, cfg, *, check, request_id, timeout):
    from .fish_speech import validate_audio
    voice = name(cfg['voice'].get('codex_voice'))
    deadline = time.monotonic() + timeout
    def stopped():
        check()
        if time.monotonic() >= deadline:
            raise VoiceError('timeout')
        return False
    stopped()
    model, transport = client(cfg, tree, synthesis=True)
    reserve(tree, request_id, 'speech')
    data = _opus(transport, model, voice, text, stopped)
    stopped()
    destination = Path(output_dir) / (request_id + '.ogg')
    try:
        write_private(destination, data)
        validate_audio(destination, 'ogg_opus')
        stopped()
        return destination
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
