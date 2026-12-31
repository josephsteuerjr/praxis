"""One disposable renderer → one configured remote channel, never a renderer-supplied URL."""
from __future__ import annotations

import asyncio
import secrets
import threading
from concurrent.futures import Future
from urllib.parse import urlsplit

from aiohttp import web
from deskd import program
from .remote_computer_client import secure_base


class WindowProxy:
    def __init__(self, origin, channel):
        self.origin = origin
        self.channel = channel
        self.alias = secrets.token_urlsafe(32)
        # Never try a cached Telegram URL. Only a native successful locate can set it.
        self.base = '' if channel.get('discover_server') else channel['base']
        self.ready = Future()
        self.thread = threading.Thread(target=self._run, name='helene-window-channel', daemon=True)
        self.thread.start()
        self.ready.result()

    def _run(self):
        try:
            asyncio.run(self._serve())
        except Exception as error:
            if self.ready.done():
                raise
            self.ready.set_exception(error)

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        self.stop = asyncio.Event()
        app = web.Application()
        app.router.add_route('*', '/{tail:.*}', self._request)
        app.on_response_prepare.append(self._cors)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await runner.setup()
        try:
            await web.TCPSite(runner, '127.0.0.1', 0).start()
            self.host = '127.0.0.1:' + str(runner.addresses[0][1])
            self.ready.set_result(None)
            await self.stop.wait()
        finally:
            await runner.cleanup()

    def close(self):
        self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(3)
        if self.thread.is_alive():
            raise RuntimeError('Remote window channel shutdown unconfirmed')

    async def _cors(self, request, response):
        if request.headers.get('Host') == self.host and request.headers.get('Origin') == self.origin:
            response.headers.update({'Access-Control-Allow-Origin': self.origin, 'Vary': 'Origin',
                                     'Access-Control-Allow-Headers': 'Content-Type, Authorization',
                                     'Access-Control-Allow-Methods': 'GET, POST, DELETE'})

    async def _request(self, request):
        if request.headers.get('Host') != self.host:
            raise web.HTTPForbidden()
        origin = request.headers.get('Origin')
        # Media elements may omit Origin. Their unguessable local alias remains mandatory.
        media = request.method == 'GET' and request.path in ('/api/media', '/api/artifact')
        if origin != self.origin and not (media and origin is None):
            raise web.HTTPForbidden()
        if request.method == 'OPTIONS':
            return web.Response(status=204)
        bearer = request.headers.get('Authorization', '')
        key = bearer[7:] if bearer.startswith('Bearer ') else request.query.get('key', '')
        if not key.isascii() or not secrets.compare_digest(key, self.alias):
            raise web.HTTPForbidden()
        tail = request.path
        if request.method not in ('GET', 'POST', 'DELETE') or any(c in tail for c in '?#%'):
            raise web.HTTPNotFound()
        try:
            base = secure_base(self.base)
            if urlsplit(base).path:
                raise ValueError('Expected an origin')
        except ValueError:
            raise web.HTTPServiceUnavailable() from None
        return await program.forward(request, {'base': base, 'key': self.channel['key']}, tail, native=True)
