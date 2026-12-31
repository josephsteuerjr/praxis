"""Server-owned speech generation records; no Telegram delivery or model imports.

The original cognitive turn owns provenance, not the lifetime of the producer.
An audio artifact is not an outbound intent. Only send_voice creates one in the
existing media spool. Records have no implicit overall deadline or result TTL.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import uuid

from xtts_protocol import MAX_AUDIO, MAX_REQUEST, REQUEST_ID, XttsError, encoded, file_digest, validate_intent

SCHEMA = 'praxis.voice-generation.v1'
TERMINAL = frozenset({'ready', 'failed', 'cancelled', 'unknown'})


def default_root():
    base = Path(os.environ.get('PRAXIS_BASE') or Path(__file__).resolve().parent)
    return base / 'memory/.state/xtts/generations'


def process_owner():
    value = {'pid': os.getpid()}
    if os.name == 'posix':
        value['boot_id'] = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        value['start_ticks'] = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
    return value


def owner_alive(owner):
    from process_liveness import is_process_alive
    pid = owner.get('pid')
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == 'posix':
        try:
            if owner.get('boot_id') != Path('/proc/sys/kernel/random/boot_id').read_text().strip():
                return False
            start = Path('/proc', str(pid), 'stat').read_text().rsplit(')', 1)[1].split()[19]
            if owner.get('start_ticks') != start:
                return False
        except (OSError, IndexError):
            return False
    return is_process_alive(pid)


class Generations:
    def __init__(self, root=None):
        self.root = Path(root) if root is not None else default_root()
        self.lock = threading.RLock()

    @contextmanager
    def locked(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.is_symlink():
            raise XttsError('invalid_generation_store')
        with self.lock, (self.root / '.lock').open('a+b') as lock:
            if os.name == 'posix':
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == 'posix':
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def directory(self, identity):
        if not REQUEST_ID.fullmatch(str(identity or '')):
            raise XttsError('invalid_generation_id')
        path = self.root / identity
        if path.is_symlink():
            raise XttsError('invalid_generation_store')
        return path

    def _read(self, identity):
        path = self.directory(identity) / 'generation.json'
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REQUEST:
            raise XttsError('unknown_generation')
        try:
            value = json.loads(path.read_bytes())
            if value.get('schema') != SCHEMA or value.get('generation_id') != identity:
                raise XttsError('invalid_generation_store')
            validate_intent(value['request'])
            return value
        except (ValueError, KeyError, TypeError) as exc:
            raise XttsError('invalid_generation_store') from exc

    def read(self, identity):
        with self.locked():
            return self._read(identity)

    def _write(self, value):
        directory = self.directory(value['generation_id'])
        directory.mkdir(mode=0o700, exist_ok=True)
        value = {**value, 'updated_at': time.time()}
        temporary = directory / ('.generation-' + uuid.uuid4().hex)
        try:
            with temporary.open('xb') as output:
                output.write(encoded(value))
                output.flush()
                os.fsync(output.fileno())
            temporary.chmod(0o600)
            temporary.replace(directory / 'generation.json')
            event = {key: value.get(key) for key in
                     ('schema', 'generation_id', 'state', 'updated_at', 'error')}
            with (directory / 'events.jsonl').open('ab') as output:
                output.write(encoded(event) + b'\n')
                output.flush()
                os.fsync(output.fileno())
            if os.name == 'posix':
                fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            return value
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _identity(run_id, call_id):
        if not run_id or not call_id:
            raise XttsError('missing_generation_provenance')
        return hashlib.sha256(encoded({'run_id': run_id, 'call_id': call_id})).hexdigest()[:32]

    def lookup(self, text, *, run_id, call_id, channel, delivery, provider, author):
        """Resolve a committed tool call against its own immutable request, not today's profile."""
        identity = self._identity(run_id, call_id)
        with self.locked():
            if not (self.directory(identity) / 'generation.json').exists():
                return None
            value = self._read(identity)
        request = value['request']
        original = request.get('provider', 'xtts')
        if (value.get('channel') != channel or value.get('call_id') != call_id or
                request['request_id'] != identity or request['run_id'] != run_id or
                request['text'] != text or request.get('delivery', '') != delivery or
                (provider and provider != original)):
            raise XttsError('generation_conflict')
        if original == 'codex' and (not author or request.get('author_model') != author):
            raise XttsError('model_not_allowed')
        return value

    def submit(self, text, *, run_id, call_id, channel, selection, delivery=""):
        identity = self._identity(run_id, call_id)
        if not isinstance(delivery, str):
            raise XttsError('fish_invalid_delivery')
        provider = selection.get('provider', 'xtts')
        if provider not in ('fish', 'xtts', 'codex') or ('author_model' in selection and provider != 'codex'):
            raise XttsError('invalid_selection')
        if delivery and provider != 'fish':
            raise XttsError('expressive_speech_requires_fish')
        options = {}
        if provider == 'codex':
            from codex_voice_producer import author_id
            model = selection.get('author_model')
            if selection.get('model_id') != author_id(model):
                raise XttsError('profile_changed')
            options = {'provider': 'codex', 'author_model': model}
        elif provider == 'fish':
            options = {'provider': 'fish', 'delivery': delivery}
        request = validate_intent({
            'schema': 'praxis.xtts.v1', 'request_id': identity, 'run_id': run_id,
            'text': text, 'model_id': selection.get('model_id'),
            'profile_id': selection.get('profile_id'),
            'target_chat_id': str(channel['chat_id']), 'scope': channel['scope'],
            **options,
        })
        immutable = {'request': request, 'call_id': call_id, 'channel': dict(channel)}
        with self.locked():
            path = self.directory(identity) / 'generation.json'
            if path.exists():
                previous = self._read(identity)
                if any(previous.get(key) != value for key, value in immutable.items()):
                    raise XttsError('generation_conflict')
                return previous
            return self._write({
                'schema': SCHEMA, 'generation_id': identity, **immutable,
                'state': 'queued', 'created_at': time.time(), 'error': '',
                'attempt_id': '', 'owner': {},
            })

    def update(self, identity, state, *, expected=(), **fields):
        if state not in TERMINAL | {'queued', 'running', 'paused', 'cancel_requested'}:
            raise XttsError('invalid_generation_state')
        with self.locked():
            value = self._read(identity)
            if expected and value['state'] not in expected:
                return None
            if value['state'] != state:
                fields.setdefault('result_event_created', False)
            return self._write({**value, **fields, 'state': state})

    def cancel(self, identity):
        with self.locked():
            value = self._read(identity)
            if value['state'] in TERMINAL and (value['request'].get('provider') == 'codex' or
                    not (value['state'] == 'unknown' and value.get('attempt_id'))):
                return value
            state = ('cancel_requested' if value['state'] in {'running', 'cancel_requested', 'unknown'}
                     else 'cancelled')
            return self._write({**value, 'state': state, 'result_event_created': False})

    def list(self, states=None):
        with self.locked():
            rows = []
            for directory in sorted(self.root.iterdir()):
                if not REQUEST_ID.fullmatch(directory.name):
                    continue
                value = self._read(directory.name)
                if states is None or value['state'] in states:
                    rows.append(value)
            return sorted(rows, key=lambda item: item['created_at'])

    def audio_path(self, identity):
        return self.directory(identity) / 'audio.ogg'

    def complete(self, identity, metadata, *, attempt=None):
        with self.locked():
            value = self._read(identity)
            if attempt is not None and value['attempt_id'] != attempt:
                raise XttsError('generation_conflict')
            if value['state'] == 'cancel_requested':
                if value['request'].get('provider') == 'codex':
                    # Cancellation can win after the producer's last poll but
                    # before publication. No remote cancellation RPC exists.
                    return self._write({**value, 'state': 'unknown', 'error': 'remote_cancel_unconfirmed'})
                return self._write({**value, 'state': 'cancelled'})
            if value['state'] != 'running':
                raise XttsError('generation_not_running')
            request = value['request']
            if request.get('provider', 'xtts') != metadata.get('provider', 'xtts'):
                raise XttsError('generation_integrity')
            if request.get('provider') == 'codex':
                from codex_voice_producer import CodexProfile, author_id
                if (metadata.get('author_model') != request.get('author_model') or
                        author_id(request.get('author_model')) != request['model_id'] or
                        CodexProfile(metadata.get('voice')).profile_id != request['profile_id']):
                    raise XttsError('generation_integrity')
            path = self.audio_path(identity)
            if (path.is_symlink() or not path.is_file() or not 32 < path.stat().st_size <= MAX_AUDIO
                    or metadata.get('bytes') != path.stat().st_size
                    or metadata.get('sha256') != file_digest(path)
                    or metadata.get('model_id') != request['model_id']
                    or metadata.get('profile_id') != request['profile_id']
                    or metadata.get('request_id') != identity):
                raise XttsError('generation_integrity')
            with path.open('rb') as audio:
                head = audio.read(4096)
            if not head.startswith(b'OggS') or b'OpusHead' not in head:
                raise XttsError('invalid_audio')
            path.chmod(0o600)
            return self._write({**value, 'state': 'ready', 'result': {
                key: metadata[key] for key in ('bytes', 'sha256', 'mime', 'model_id',
                                              'profile_id', 'audio_seconds', 'provider', 'provider_model',
                                              'reference_id', 'input_utf8_bytes', 'provider_input_sha256',
                                              'author_model', 'voice') if key in metadata}})

    def observation(self, value):
        result = {key: value[key] for key in ('generation_id', 'state', 'created_at', 'updated_at')}
        result.update({'run_id': value['request']['run_id'], 'call_id': value['call_id'],
                       'delivery': 'not_requested_by_generation'})
        if value.get('error'):
            result['error'] = value['error']
        if value['request'].get('provider') == 'fish':
            result['provider'] = 'fish'
            result['performance_direction'] = value['request'].get('delivery', '')
        if value['request'].get('provider') == 'codex':
            result.update(provider='codex', author_model=value['request'].get('author_model'),
                          remote_cancel_supported=False)
        if value['state'] == 'ready':
            result['audio'] = {**value['result'], 'path': str(self.audio_path(value['generation_id']))}
        return result

    def execute(self, identity, client=None, *, owner, client_factory=None):
        """One producer attempt. Normal completion of the originating run is irrelevant."""
        if (client is None) == (client_factory is None):
            raise TypeError('supply exactly one speech client or factory')
        attempt = uuid.uuid4().hex
        with self.locked():
            previous = self._read(identity)
            if previous['state'] not in {'queued', 'paused'} or time.time() < previous.get('retry_at', 0):
                return previous
            value = self._write({**previous, 'state': 'running', 'owner': dict(owner),
                                 'attempt_id': attempt, 'error': ''})

        def stopped():
            current = self.read(identity)
            return current['state'] != 'running' or current['attempt_id'] != attempt

        try:
            if client_factory is not None:
                client = client_factory(value['request'])
            result = client.stream_intent({**value['request'], 'attempt_id': attempt},
                                        self.audio_path(identity), stopped=stopped)
            return self.complete(identity, result, attempt=attempt)
        except Exception as exc:
            code = exc.code if isinstance(exc, XttsError) else type(exc).__name__
            # Recheck both the attempt and any concurrent cancel under the write lock.
            with self.locked():
                current = self._read(identity)
                if current['attempt_id'] != attempt or current['state'] not in {'running', 'cancel_requested'}:
                    return current
                native = current['request'].get('provider') == 'codex'
                if current['state'] == 'cancel_requested' or code == 'cancelled':
                    # A closed local socket cannot confirm the remote outcome.
                    if native:
                        state, code = 'unknown', 'remote_cancel_unconfirmed'
                    else:
                        state = 'cancel_requested'
                elif not native and code == 'voice_disabled':
                    state = 'cancel_requested'
                elif not native and code in {'busy', 'warming', 'awaiting_voice'}:
                    state = 'queued'
                elif code in {'unavailable', 'worker_disconnected', 'timeout', 'stream_disconnected',
                              'bridge_stream_failed', 'bridge_timeout', 'voice_transport_error'}:
                    state = 'unknown'
                else:
                    state = 'failed'
                return self._write({**current, 'state': state, 'error': code, 'result_event_created': False,
                                    **({'retry_at': time.time() + 5} if state == 'queued' else {})})

    def emit_result(self, identity):
        """Best-effort typed tool event; never a human chat message or send command."""
        from core import events
        with self.locked():
            value = self._read(identity)
            if value['state'] not in TERMINAL or value.get('result_event_created'):
                return
            event = events.emit('voice_generation_result', value['request'].get('provider', 'xtts'), self.observation(value),
                                dedup_key='voice-generation:' + identity + ':' + value['state'])
            if event is not None:
                self._write({**value, 'result_event_created': True})

    def recover_lost(self):
        """A dead producer is an unknown result, never a fabricated successful replay."""
        with self.locked():
            recovered = []
            for directory in sorted(self.root.iterdir()):
                if not REQUEST_ID.fullmatch(directory.name):
                    continue
                value = self._read(directory.name)
                # Cancellation remains an outstanding capability command even
                # after its producer dies. The clock must still send it and
                # confirm quiescence; producer loss cannot erase that request.
                if (value['state'] == 'cancel_requested' and value['request'].get('provider') == 'codex'
                        and not owner_alive(value.get('owner') or {})):
                    recovered.append(self._write({**value, 'state': 'unknown', 'error': 'remote_cancel_unconfirmed'}))
                elif value['state'] == 'running' and not owner_alive(value.get('owner') or {}):
                    recovered.append(self._write({**value, 'state': 'unknown', 'error': 'executor_lost'}))
            return recovered
