"""Offline Python window → distinct serverboot channel. Requires desk/app npm ci, Playwright."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK))
import deskapp
import python_app
from localharness import remote_locator


async def check(root, engine):
    ui = root / 'ui'
    ui.mkdir()
    (ui / 'index.html').write_text('<html><head></head><body><script src="api.js"></script></body></html>')
    subprocess.run(['node', 'node_modules/rolldown/bin/cli.mjs', '../ui-kit/window/api.ts',
                    '-f', 'iife', '-n', 'client', '-o', str(ui / 'api.js')], cwd=DESK/'app', check=True)
    deskapp._ensure_local_tree()
    requests, sockets = [], []

    @web.middleware
    async def record(request, handler):
        if request.path == '/tunnel':
            sockets.append(request.transport)
        requests.append((request.method, request.path, request.headers.get('Origin'),
                         request.headers.get('Authorization') == 'Bearer ' + deskapp.TOKEN,
                         'key' in request.query))
        return await handler(request)

    channel = deskapp.build_app()
    channel.middlewares.insert(0, record)
    async with TestServer(channel) as server, async_playwright() as pw:
        base = str(server.make_url('/')).rstrip('/')
        desktop = root/'desktop'
        desktop.mkdir()
        config = dict(mode='remote', base='http://127.0.0.1:1', key=deskapp.TOKEN,
                      agent={'name':'Fixture'}, server_locator='telegram-menu')
        (desktop/'helene.json').write_text(json.dumps(config))
        controller = python_app.Controller(desktop, None)
        app = python_app.Application(desktop, ui, controller)
        locate = patch.object(remote_locator, 'locate', return_value=base)
        lookup = locate.start()
        app.serve()
        try:
            browser = await pw.chromium.launch(channel=engine, args=['--disable-background-networking',
                '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
            page = await browser.new_page(service_workers='block')
            await page.goto(app.origin)
            assert app.origin != base
            assert deskapp.TOKEN not in await page.content()
            assert await page.evaluate('''async () =>
              (await fetch(client.channelURL('/api/state'))).status === 503''')
            assert not requests, 'stale base used before discovery'
            result = await page.evaluate('''async () => {
              const http = await client.api('/api/state').then(v=>!!v.autonomy, ()=>false);
              const hello = await new Promise(resolve=>{
                client.onConnection(resolve); client.connect(); setTimeout(()=>resolve(false),5000);
              });
              const ws = hello && !!(await client.api('/api/state')).autonomy;
              return {http,hello,ws};
            }''')
            print('distinct origins, HTTP and WS:', result)
            assert all(result.values())
            assert all(authorized and not key_in_url for _, _, _, authorized, key_in_url in requests), requests
            assert [path for _, path, *_ in requests] == ['/api/state', '/tunnel'], requests
            # An open tunnel must not replace the HTTP-only upload or Bearer paths.
            assert await page.evaluate('''async () => {
              const response = await fetch(client.channelURL('/api/rooms'), {
                method:'POST', headers:{'Content-Type':'application/json'},
                body: JSON.stringify({title: 'Offline fixture'})
              });
              return response.ok && !!(await response.json()).peer_id;
            }''')
            assert requests[-1][0:2] == ('POST', '/api/rooms')
            assert await page.evaluate('''async () => {
              const response = await fetch(client.channelBase() + '/api/state', {
                headers:{Authorization:'Bearer ' + client.cfg.key}, redirect:'error'
              });
              return response.ok && !!(await response.json()).autonomy;
            }''')
            assert requests[-1] == ('GET', '/api/state', None, True, False)
            # Neither a different observer, nor an absent alias, nor an arbitrary route.
            address = await page.evaluate("client.channelURL('/api/state')")
            before = len(requests)
            async with ClientSession() as client:
                for url, origin, status in ((address, base, 403), (address.split('?')[0], app.origin, 403),
                                            (address.replace('/api/state', '/program/main/tunnel'), app.origin, 404)):
                    async with client.get(url, headers={'Origin': origin}) as denied:
                        assert denied.status == status
                        if origin != app.origin:
                            assert 'Access-Control-Allow-Origin' not in denied.headers
            assert len(requests) == before
            # Simulate the VPS changing its tunnel URL during an update.
            replacement = deskapp.build_app()
            replacement.middlewares.insert(0, record)
            async with TestServer(replacement) as updated:
                lookup.return_value = str(updated.make_url('/')).rstrip('/')
                await page.evaluate('''() => {
                    window.reconnected = false;
                    client.onConnection(ok => {window.reconnected = ok});
                }''')
                sockets[0].close()
                await page.wait_for_function('window.reconnected', timeout=12000)
                assert await page.evaluate('client.cfg.base') == lookup.return_value
                assert await page.evaluate("client.api('/api/state').then(v=>!!v.autonomy)")
                assert len(sockets) == 2 and requests[-1] == ('GET', '/tunnel', None, True, False)
                # Switching away retires the listener and active remote socket, not just its UI.
                relay = app.window_proxy
                await asyncio.to_thread(app.event, 'replace-window', {'script':
                    'window.DESK_CONFIG_OVERRIDE = {"control_only":true,"key":"","base":""};'})
                assert app.window_proxy is None and not relay.thread.is_alive()
                await page.wait_for_function('window.client?.cfg?.control_only === true', timeout=7000)
                assert await page.evaluate('''async () => {
                  await client.connect();
                  return (await Promise.allSettled([client.api('/api/state'),client.post('/api/rooms',{})]))
                    .every(r=>r.status==='rejected');
                }''')
                await page.close()
            await browser.close()
        finally:
            locate.stop()
            app.close()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'HELENE_SUPERVISOR': 'serverboot', 'HELENE_TREE': str(Path(tmp)/'tree'),
            'HELENE_CONFIG': str(Path(tmp)/'helene.json'), 'HELENE_DESK_STATE': str(Path(tmp)/'state')}), \
            patch.object(deskapp, 'TOKEN', 'synthetic-window-owner'), patch.object(deskapp, 'phone_access', None):
        (Path(tmp)/'helene.json').write_text('{}')
        asyncio.run(check(Path(tmp), sys.argv[1] if len(sys.argv)>1 else 'msedge'))
