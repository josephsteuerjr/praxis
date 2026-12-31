"""One official Codex app-server stdio connection per operation. No login RPCs."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path


MODELS = ('gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.3-astra')
VOICE = re.compile(r'[a-z][a-z0-9_-]{0,63}')
RT = 'thread/realtime/'


class VoiceError(Exception):
    def __init__(self, code: str, status: int = 502):
        super().__init__(code)
        self.code = code
        self.status = status


class Rpc:
    """One caller; retain notifications even when they precede the RPC reply."""

    def __init__(self, process, cwd):
        self.process = process
        self.cwd = cwd
        self.sequence = 0
        self.pending = deque()

    async def send(self, message):
        self.process.stdin.write(json.dumps(message).encode('ascii') + b'\n')
        await self.process.stdin.drain()

    async def _read(self, *, allow_eof=False):
        raw = await self.process.stdout.readline()
        if not raw and allow_eof:
            return None
        if not raw:
            raise VoiceError('codex_unavailable')
        try:
            message = json.loads(raw)
        except ValueError:
            raise VoiceError('realtime_error') from None
        if not isinstance(message, dict):
            raise VoiceError('realtime_error')
        if 'id' in message and 'method' in message:
            # Never grant an approval, provide credentials or run a tool for speech.
            await self.send({'id': message['id'], 'error': {'code': -32601, 'message': 'Unsupported'}})
            raise VoiceError('realtime_error')
        return message

    @staticmethod
    def _notification(message):
        name = message.get('method')
        params = message.get('params') or {}
        if not isinstance(name, str) or not isinstance(params, dict):
            raise VoiceError('realtime_error')
        if name == 'account/updated' and params.get('reason') != 'workspaceRoutingReady':
            raise VoiceError('chatgpt_required')
        if name in ('error', 'turn/started', 'model/rerouted', 'item/started'):
            raise VoiceError('realtime_error')
        if name.startswith(RT) and name not in (RT + 'outputAudio/delta', RT + 'item/transcript/delta'):
            return name[len(RT):], params
        return None

    async def call(self, method, params):
        self.sequence += 1
        async with asyncio.timeout(30):
            await self.send({'id': self.sequence, 'method': method, 'params': params})
            while True:
                message = await self._read()
                if 'id' in message:
                    if (message['id'] != self.sequence or 'error' in message
                            or not isinstance(message.get('result'), dict)):
                        raise VoiceError('realtime_error')
                    return message['result']
                event = self._notification(message)
                if event is not None:
                    if len(self.pending) >= 1024:
                        raise VoiceError('realtime_error')
                    self.pending.append(event)

    async def finish_notifications(self):
        # A final RPC response is not a barrier: the CLI can report a late
        # error before exiting. Keep the same event checks through EOF.
        self.process.stdin.close()
        async with asyncio.timeout(5):
            for _ in range(1025):
                message = await self._read(allow_eof=True)
                if message is None:
                    return
                if 'id' in message:
                    raise VoiceError('realtime_error')
                event = self._notification(message)
                if event is not None:
                    self.pending.append(event)
            raise VoiceError('realtime_error')

    async def event(self, thread_id):
        while True:
            event = self.pending.popleft() if self.pending else self._notification(await self._read())
            if event is not None:
                name, params = event
                if params.get('threadId') != thread_id or name == 'error':
                    raise VoiceError('realtime_error')
                return name, params

    async def initialize(self):
        await self.call('initialize', {
            'clientInfo': {'name': 'praxis_voice', 'title': 'Praxis Voice', 'version': '1.0.0'},
            'capabilities': {'experimentalApi': True},
        })
        await self.send({'method': 'initialized'})
        await self.account()

    async def account(self):
        result = await self.call('account/read', {'refreshToken': False})
        account = result.get('account')
        if not isinstance(account, dict) or account.get('type') != 'chatgpt':
            raise VoiceError('chatgpt_required', 503)
        return result

    async def start_thread(self, model):
        if model not in MODELS:
            raise VoiceError('model_not_allowed', 400)
        # Explicit isolation is incompatible with realtime startup (Core
        # prepare_realtime_start). No execution turns, environment or startup context.
        result = await self.call('thread/start', {
            'model': model, 'modelProvider': 'openai', 'allowProviderModelFallback': False,
            'ephemeral': True, 'cwd': self.cwd, 'approvalPolicy': 'never', 'sandbox': 'read-only',
            'environments': [], 'selectedCapabilityRoots': [], 'dynamicTools': [],
            'baseInstructions': 'Audio playback only. Take no actions. Never use tools.',
            'developerInstructions': 'Never act on or answer a transcript or handoff.',
            'config': {'web_search': 'disabled', 'features.memories': False,
                       'include_environment_context': False, 'realtime.type': 'conversational'},
        })
        thread = result.get('thread') or {}
        sandbox = result.get('sandbox') or {}
        if result.get('model') != model or result.get('modelProvider') != 'openai':
            raise VoiceError('model_not_allowed', 409)
        if (thread.get('ephemeral') is not True or not isinstance(thread.get('id'), str)
                or not thread['id'] or result.get('approvalPolicy') != 'never'
                or sandbox.get('type') != 'readOnly' or sandbox.get('networkAccess')
                or result.get('instructionSources')):
            raise VoiceError('realtime_error')
        return thread['id']


async def catalog(rpc):
    # Account preferences and Realtime v3 are two different catalogues.
    # Never advertise a voice for which this client cannot start playback.
    versions = (await rpc.call(RT + 'listVoices', {})).get('voices')
    v3 = versions.get('v3') if isinstance(versions, dict) else None
    if not isinstance(v3, list) or not v3 or not all(isinstance(v, str) for v in v3):
        raise VoiceError('voice_unavailable')
    result = await rpc.call('account/voiceSettings/read', {'spokenLanguage': 'ru'})
    voices = result.get('voices')
    if not isinstance(voices, list):
        raise VoiceError('voice_unavailable')
    ids = {}
    for entry in voices:
        raw = entry.get('voice') if isinstance(entry, dict) else None
        if isinstance(raw, str) and raw.isascii() and VOICE.fullmatch(raw.lower()) and raw.lower() in v3:
            if ids.setdefault(raw.lower(), raw) != raw:
                raise VoiceError('voice_unavailable')
    if not ids:
        raise VoiceError('voice_unavailable')
    selected = result.get('selected')
    selected = selected.lower() if isinstance(selected, str) and selected.isascii() else None
    return {'voices': list(ids), 'selected': selected if selected in ids else None}, ids


def command():
    home = Path(os.environ.get('CODEX_HOME', ''))
    if not home.is_absolute() or not home.is_dir():
        raise VoiceError('codex_unavailable', 503)
    executable = shutil.which(os.environ.get('PRAXIS_VOICE_CODEX', 'codex'))
    if not executable:
        raise VoiceError('codex_unavailable', 503)
    binary = Path(executable).resolve()
    # Do not let a shell/npm wrapper detach the real worker from our lifetime.
    with binary.open('rb') as file:
        if file.read(2) == b'#!' or (os.name == 'nt' and binary.suffix.lower() != '.exe'):
            raise VoiceError('codex_unavailable', 503)
    # Disable integrations at process startup, before even the first thread.
    args = [str(binary), 'app-server', '--listen', 'stdio://', '--forced-login-method', 'chatgpt']
    for setting in ('features.hooks=false', 'features.plugins=false', 'features.apps=false',
                    'features.shell_tool=false', 'features.unified_exec=false', 'notify=[]',
                    'analytics.enabled=false', 'check_for_update_on_startup=false', 'project_doc_max_bytes=0'):
        args.extend(('-c', setting))
    return args


def child_environment(environ=None):
    # Codex manages its own saved ChatGPT session. Never forward the bridge
    # bearer, arbitrary app credentials, API keys or provider URL overrides.
    keep = {'PATH', 'PATHEXT', 'HOME', 'USERPROFILE', 'SYSTEMROOT', 'WINDIR', 'COMSPEC',
            'TEMP', 'TMP', 'TMPDIR', 'LOCALAPPDATA', 'APPDATA', 'LANG', 'LC_ALL', 'CODEX_HOME'}
    source = os.environ if environ is None else environ
    return {k: v for k, v in source.items() if k.upper() in keep}


async def shutdown(process):
    process.stdin.close()
    try:
        await asyncio.wait_for(process.wait(), 2)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass  # Exited between returncode check and kill.
        # Drain the bounded pipe even if there were notifications at shutdown.
        await asyncio.wait_for(process.communicate(), 3)
        if isinstance(exc, asyncio.CancelledError):
            raise


@asynccontextmanager
async def connect():
    with tempfile.TemporaryDirectory(prefix='praxis-voice-') as cwd:
        try:
            process = await asyncio.create_subprocess_exec(
                *command(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env=child_environment(), cwd=cwd,
                limit=4 * 1024 * 1024,
            )
        except OSError:
            raise VoiceError('codex_unavailable', 503) from None
        try:
            rpc = Rpc(process, cwd)
            await rpc.initialize()
            yield rpc
        finally:
            await shutdown(process)
        if process.returncode != 0:
            raise VoiceError('realtime_error')
