"""Opt-in Praxis Relay voice transport; media dependencies live in a separate venv.

The supervisor owns the optional loopback listener just like its other children.
Only the listener invokes the official Codex CLI. Dictation never needs either.
"""
from __future__ import annotations

import hmac
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys


KEY = 'PRAXIS_VOICE_KEY'
PORT = 'PRAXIS_VOICE_BRIDGE_PORT'
READY = '/_helene/voice/ready'


def scrub(env):
    for name in (KEY, PORT, 'PRAXIS_VOICE_CODEX', 'HELENE_VOICE_PYTHON', 'HELENE_VOICE_CODEX_HOME'):
        env.pop(name, None)


def _enabled(cfg):
    voice = cfg.get('voice')
    return isinstance(voice, dict) and voice.get('codex_enabled') is True


def _ports(cfg):
    relay_port = (cfg.get('relay') or {}).get('port') or 5011
    if type(relay_port) is not int or not 1 <= relay_port <= 65535:
        raise ValueError('invalid relay port')
    # Separate local agents already require different relay ports. Keep the
    # familiar 5011 -> 5027; never change a port in the user's configuration.
    return relay_port, 1024 + (relay_port - 1024 + 16) % (65536 - 1024)


def _token_path(tree):
    tree = Path(tree)
    path = tree / 'memory/.secrets/helene-codex-voice-ipc/token'
    for entry in (tree, path.parent.parent.parent, path.parent.parent, path.parent, path):
        if entry.is_symlink() or getattr(entry, 'is_junction', lambda: False)():
            raise ValueError('linked voice token')
    return path


def bind_relay(env, pid):
    """Only a successful desktop spawn binds this profile's IPC key to a process.

    Keep the binding in the same private, never-transferred file as the key.
    Provisioning a spec (or finding an occupied port) is NOT a spawn.
    """
    if not env.get(KEY):
        return
    import psutil
    from localharness.private_files import write_private
    try:
        path = _token_path(Path(env['RELAY_AUTH_DIR']).parent.parent)
        binding = [int(env['RELAY_PORT']), pid, psutil.Process(pid).create_time()]
        write_private(path, (env[KEY] + '\n' + json.dumps(binding)).encode('ascii'))
    except (OSError, ValueError, psutil.Error):
        print('[relay] voice listener identity unavailable', file=sys.stderr, flush=True)


def _listening(binding, port):
    # Per-process inspection also works without a system-wide macOS census.
    import psutil
    try:
        expected, pid, birth = json.loads(binding)
        if expected != port or type(pid) is not int or pid <= 0:
            return False
        process = psutil.Process(pid)
        return (process.create_time() == birth and any(
            row.status == psutil.CONN_LISTEN and row.laddr == ('127.0.0.1', port)
            for row in process.net_connections(kind='tcp4')) and process.is_running())
    except (OSError, ValueError, TypeError, OverflowError, psutil.Error):
        return False


def voice_key(cfg, tree, *, live=False):
    """Spec construction needs the key alone; desktop callers need their listener."""
    if not _enabled(cfg):
        return ''
    from localharness import private_files, server_components
    try:
        path = _token_path(tree)
        if not path.is_file():
            return ''
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return ''
            if server_components.roles():
                if not server_components.shared_key(info):
                    return ''
            else:
                private_files._verify(fd, private_files._Windows() if os.name == 'nt' else None)
            token, _, binding = source.read(256).decode('ascii').partition('\n')
        if not re.fullmatch('[a-f0-9]{64}', token):
            return ''
        # serverboot owns a single profile in its own network namespace; the
        # two unprivileged roles cannot inspect its root-owned Relay process.
        server = os.name == 'posix' and os.environ.get('HELENE_SUPERVISOR') == 'serverboot'
        if live and not server and not _listening(binding, _ports(cfg)[0]):
            return ''
        return token
    except (OSError, ValueError):
        return ''


def _provision(cfg, tree):
    from localharness.config_transaction import transaction
    from localharness.private_files import write_private
    from localharness.server_components import share_fish
    key = voice_key(cfg, tree)
    if key:
        return key
    path = _token_path(tree)
    with transaction(path, timeout_sec=1):
        if not voice_key(cfg, tree):
            # This is our disposable IPC secret, not the Relay API key or a
            # subscription login. A transferred profile gets a fresh token.
            write_private(path, secrets.token_hex(32).encode('ascii'))
            share_fish(path)
        return voice_key(cfg, tree)


def configure(env, cfg):
    """Apply to a Relay child copy only; never use ambient operator credentials."""
    env.pop(KEY, None)
    env.pop(PORT, None)
    if not _enabled(cfg):
        return
    try:
        relay_port, port = _ports(cfg)
        auth = Path(env.get('RELAY_AUTH_DIR', ''))
        if (env.get('RELAY_PORT') != str(relay_port) or not auth.is_absolute()
                or auth.parts[-2:] != ('relay', 'local_auth')):
            return
        key = _provision(cfg, auth.parent.parent)
        if key and key not in (env.get('RELAY_API_KEY'), env.get('RELAY_ADMIN_KEY')):
            env.update({KEY: key, PORT: str(port)})
    except (OSError, ValueError):
        # A broken optional component must not interrupt a running text agent.
        print('[relay] private voice transport unavailable', file=sys.stderr, flush=True)


def launch(env, cfg, *, settings=None):
    """Build a stable child spec. No incoming config or account can select an executable."""
    if not _enabled(cfg) or not env.get(KEY) or not env.get(PORT):
        return None
    # The server starts Relay first; a bridge targeting the channel's port
    # must not lock the owner out. Dictation remains available through Relay.
    if env[PORT] == str(cfg.get('port') or 8094):
        return None
    settings = env if settings is None else settings
    python = Path(settings.get('HELENE_VOICE_PYTHON') or '')
    home = Path(settings.get('HELENE_VOICE_CODEX_HOME') or '')
    binary = Path(settings.get('PRAXIS_VOICE_CODEX') or '')
    if not (python.is_absolute() and home.is_absolute() and binary.is_absolute()
            and python.is_file() and home.is_dir() and binary.is_file()):
        return None
    from localharness.codex_bridge.codex import child_environment
    clean = child_environment(env)
    if env.get('HELENE_SUPERVISOR') == 'serverboot':
        clean['HOME'] = '/home/desk'
    clean.update(CODEX_HOME=str(home), PRAXIS_VOICE_CODEX=str(binary),
                 RELAY_PORT=env['RELAY_PORT'], **{KEY: env[KEY], PORT: env[PORT]})
    return [str(python), '-I', '-B', str(Path(__file__).resolve())], clean


def _proof(key, relay_port, nonce):
    message = f'helene-voice-ready-v1:{relay_port}:{nonce}'.encode('ascii')
    return hmac.digest(key.encode('ascii'), message, 'sha256').hex().encode('ascii')


def available(cfg, tree):
    """Check our listener before sending text. A busy port is not a bridge.

    This checks local wiring only; it does not contact a provider or prove login.
    """
    key = voice_key(cfg, tree)
    if not key:
        return False
    try:
        relay_port, port = _ports(cfg)
        nonce = secrets.token_hex(16)
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=0.5)
        try:
            conn.request('GET', READY, headers={'X-Helene-Challenge': nonce})
            with conn.getresponse() as response:
                return response.status == 200 and hmac.compare_digest(
                    response.read(65), _proof(key, relay_port, nonce))
        finally:
            conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        return False


def _serve():
    # -I drops cwd and PYTHONPATH. Import only the shipped bridge and the
    # operator's dedicated media environment, not desktop or agent modules.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from localharness.codex_bridge.server import create_app, web, NO_STORE
    from localharness.codex_bridge.codex import command, VoiceError
    key = os.environ[KEY]
    relay_port = int(os.environ['RELAY_PORT'])
    port = int(os.environ[PORT])
    try:
        command()  # validate the native binary, without opening a session
    except (VoiceError, OSError):
        raise SystemExit('Codex Voice: native CLI or dedicated profile unavailable') from None
    app = create_app(key)

    async def ready(request):
        nonce = request.headers.get('X-Helene-Challenge', '')
        if 'Origin' in request.headers or request.query_string or not re.fullmatch('[0-9a-f]{32}', nonce):
            raise web.HTTPBadRequest()
        return web.Response(body=_proof(key, relay_port, nonce), headers=NO_STORE)

    app.router.add_get(READY, ready, allow_head=False)
    web.run_app(app, host='127.0.0.1', port=port, handler_cancellation=True,
                access_log=None, shutdown_timeout=10)


if __name__ == '__main__':
    _serve()
