"""Real loopback proxy cancellation and transport boundaries, no account, Docker or SSH."""
import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from aiohttp import web, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deskd import program
from localharness import session_host


class Channel(TestServer):
    # TestServer forces cancellation by default, unlike both deployed hops.
    async def _make_runner(self, **kwargs):
        return web.AppRunner(self.app, handler_cancellation=False)


class Forward(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []
        self.release = asyncio.Event()
        self.started = {k: asyncio.Event() for k in ('preview', 'other', 'save')}
        self.stopped = {k: asyncio.Event() for k in self.started}
        async def handler(request):
            operation = request.query.get('id')
            self.seen.append(request.path)
            if request.path == '/tunnel':
                raise web.HTTPFound('/api/redirected')
            if operation:
                await request.read()
                self.started[operation].set()
                while not self.release.is_set():
                    if request.transport is None or request.transport.is_closing():
                        self.stopped[operation].set()
                        break
                    await asyncio.sleep(.01)
            return web.json_response({'ok': True}, headers={
                'Content-Security-Policy': "default-src 'none'", 'X-Content-Type-Options': 'nosniff'})
        upstream = web.Application()
        upstream.router.add_route('*', '/{tail:.*}', handler)
        self.backend = Channel(upstream)
        await self.backend.start_server()
        self.addAsyncCleanup(self.backend.close)
        target = {'base': str(self.backend.make_url('/')), 'key': 'synthetic'}
        async def front(request):
            return await program.forward(request, target, '/' + request.match_info['tail'],
                                         native=request.match_info['mode'] == 'native')
        app = web.Application()
        app.router.add_route('*', '/{mode}/{tail:.*}', front)
        self.client = TestClient(Channel(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.addCleanup(self.release.set)

    def test_gateway_key_and_base_are_not_overridden_by_native_discovery(self):
        with patch.object(program, 'session', return_value=({}, 'main')), \
             patch.object(session_host, '_rpc', return_value={'agent_id':'main', 'base':'https://stale.invalid',
                     'key':'host', 'local_agent':False, 'discover_server':True, 'transport_base':'https://local.invalid'}):
            self.assertEqual(program.invoke({'command':'program_bootstrap'}),
                             {'base':'/program/main', 'agent_id':'main', 'local_agent':False})

    async def test_native_only_pair_and_retained_preview_headers(self):
        self.assertEqual((await self.client.post('/mini/pair/new')).status, 404)
        response = await self.client.post('/native/pair/new')
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['Content-Security-Policy'], "default-src 'none'")
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(self.seen, ['/pair/new'])

    async def test_no_websocket_redirect(self):
        with self.assertRaises(WSServerHandshakeError) as refusal:
            await self.client.ws_connect('/mini/tunnel')
        self.assertEqual(refusal.exception.status, 502)
        self.assertEqual(self.seen, ['/tunnel'])

    async def test_only_disconnected_preview_is_cancelled_before_headers(self):
        # Ordinary aiohttp production server (no global cancellation). Observe
        # the same upstream transport loss that codex_ui checks before each part.
        async def start(operation):
            tail = '/api/agent-config' if operation == 'save' else '/api/speech/codex/preview'
            url = self.client.make_url('/mini'+tail+'?id='+operation)
            reader, writer = await asyncio.open_connection(url.host, url.port)
            writer.write(f'POST {url.raw_path_qs} HTTP/1.1\r\nHost: {url.host}\r\nContent-Length: 2\r\n\r\n{{}}'.encode())
            await writer.drain()
            self.addCleanup(writer.close)
            await asyncio.wait_for(self.started[operation].wait(), 10)
            return reader, writer
        _, preview = await start('preview')
        _, save = await start('save')
        other, _ = await start('other')
        save.close()
        preview.close()
        await asyncio.wait_for(self.stopped['preview'].wait(), 10)
        await asyncio.sleep(.15)
        self.assertFalse(self.stopped['save'].is_set())
        self.assertFalse(self.stopped['other'].is_set())
        self.release.set()
        self.assertIn(b'200 OK', await asyncio.wait_for(other.readline(), 10))


if __name__ == '__main__':
    unittest.main()
