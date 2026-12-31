"""Direct VPS entry with the real channel and an isolated, signed Telegram fixture.

Set HELENE_TEST_MINIAPP_DIST to a built miniapp/dist for the Playwright pass.
"""
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from aiohttp.test_utils import TestClient, TestServer

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK), str(DESK / 'localharness'), str(DESK / 'tests')]
import deskapp
from t_phone import _init_data


class ServerEntry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tree = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        config = tree / 'helene.json'
        config.write_text(json.dumps({'telegram': {'bot_token': 'fixture:token', 'owner_id': 123},
                                      'agent': {'name': 'Fixture'}, 'phone': {'enabled': False}}), encoding='utf8')
        stack.enter_context(patch.dict(os.environ, {'HELENE_SUPERVISOR': 'serverboot', 'HELENE_TG_BOT_TOKENS': '',
            'HELENE_TG_OWNER_ID': '', 'HELENE_DESK_STATE': str(tree / 'channel'), 'HELENE_TREE': str(tree),
            'HELENE_CONFIG': str(config)}))
        stack.enter_context(patch.object(deskapp.readers, 'tree', return_value=tree))
        stack.enter_context(patch.object(deskapp.readers, 'config_path', return_value=config))
        stack.enter_context(patch.multiple(deskapp, TOKEN='fixture-owner', phone_access=None, _PHONE_ACCESS=None))
        deskapp._ensure_local_tree()
        self.client = TestClient(TestServer(deskapp.build_app()))
        self.addAsyncCleanup(self.client.close)
        await self.client.server.start_server(access_log=None)
        self.init = _init_data({'id': 123}, token='fixture:token')

    async def test_server_channel_only_for_signed_server_pairing(self):
        denied = await self.client.post('/pair/telegram', json={'initData': _init_data({'id': 124}, token='fixture:token')})
        self.assertEqual(denied.status, 403)
        with patch.dict(os.environ, {'HELENE_SUPERVISOR': 'desktop'}):
            desktop = await self.client.post('/pair/telegram', json={'initData': self.init, 'server_channel': True})
            self.assertEqual(desktop.status, 200)
            self.assertNotIn('server_channel', await desktop.json())
        response = await self.client.post('/pair/telegram', json={'initData': self.init})
        self.assertEqual(response.status, 200)
        result = await response.json()
        self.assertIs(result['server_channel'], True)
        self.assertNotEqual(result['key'], deskapp.TOKEN)
        auth = {'Authorization': 'Bearer ' + result['key']}
        settings = await self.client.get('/api/agent-config', headers=auth)
        self.assertEqual(settings.status, 200)
        self.assertTrue((await settings.json())['codex_speech'])
        self.assertFalse(deskapp._scope_ok('device', '/api/agent-config'))
        rpc = await self.client.post('/api/program/invoke', json={'command': 'program_bootstrap'}, headers=auth)
        self.assertEqual(rpc.status, 503)  # No desktop host is required or simulated.

    async def check_direct_browser(self):
        from playwright.async_api import async_playwright, expect
        from localharness import emergency
        from miniapp_browser_0511 import SDK
        # Match import_agent's durable transfer Stop, even on a Windows test
        # host. The server reads this latch, never the tester's own Stop.
        tree = deskapp.readers.tree()
        latch = tree / '.owner-stop/stop.json'
        latch.parent.mkdir()
        latch.write_text(json.dumps({'by': 'owner', 'via': 'transfer'}), encoding='utf8')
        inbox = tree / 'memory/.control/desk_inbox'
        self.enterContext(patch.object(emergency.owner_stop, 'seed_file', return_value=latch))
        self.enterContext(patch.object(emergency.owner_stop, 'client_file', return_value=None))
        dist = Path(os.environ['HELENE_TEST_MINIAPP_DIST']).resolve(strict=True)
        origin = str(self.client.make_url('/')).rstrip('/')
        paths, errors = [], []
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel=os.getenv('HELENE_TEST_BROWSER', 'msedge'), headless=True,
                args=['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
            try:
                page = await browser.new_page(viewport={'width': 390, 'height': 844}, reduced_motion='reduce',
                                              locale='en-US', service_workers='block')
                page.set_default_timeout(7000)
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.on('websocket', lambda ws: paths.append(urlsplit(ws.url).path))
                await page.add_init_script("sessionStorage.setItem('helene.program.agent','stale-desktop-id')")

                async def local_only(route):
                    url = route.request.url
                    if url == 'https://telegram.org/js/telegram-web-app.js':
                        return await route.fulfill(body=SDK + '\nTelegram.WebApp.initData=' + json.dumps(self.init),
                                                   content_type='application/javascript')
                    if not url.startswith(origin + '/'):
                        return await route.abort()
                    path = urlsplit(url).path
                    paths.append(path)
                    if path.startswith('/tg/') and path != '/tg/config.js':
                        file = (dist / (path[4:] or 'index.html')).resolve()
                        if file.is_relative_to(dist) and file.is_file():
                            return await route.fulfill(path=file)
                    await route.continue_()

                await page.route('**/*', local_only)
                await page.goto(origin + '/tg/')
                await page.locator('.program-login').wait_for(state='detached')
                send, draft = page.locator('#send'), page.locator('#say')
                await expect(page.locator('#state-text')).to_contain_text('Emergency stop is active')
                await expect(send).to_be_disabled()
                await expect(page.locator('#attach')).to_be_disabled()
                await expect(page.locator('[data-engine-power]')).to_be_hidden()
                await draft.fill('after-server-resume')
                await draft.press('Enter')
                await expect(draft).to_have_value('after-server-resume')
                self.assertFalse(list(inbox.glob('*.md')))
                if shot := os.getenv('HELENE_TEST_MINIAPP_SHOT'):
                    await page.screenshot(path=Path(shot).with_name('server-stop.png'))
                latch.unlink()  # explicit Resume at the server, not a Mini App action
                await expect(send).to_be_enabled(timeout=15000)  # real periodic state read
                await send.click()
                await expect(send).to_be_enabled()
                await expect(draft).to_have_value('')
                note, = inbox.glob('*.md')
                self.assertIn('after-server-resume', note.read_text(encoding='utf8'))
                await page.locator('#toggle-rail').click()
                await page.locator('[data-view="settings"]').click()
                await page.locator('.voice-settings [data-codex-allow]').wait_for()
                self.assertTrue(await page.evaluate("!window.__HELENE__ && DESK_CONFIG_OVERRIDE.local_agent === false"))
                self.assertIn('/pair/telegram', paths)
                self.assertIn('/tunnel', paths)
                self.assertNotIn('/api/program/invoke', paths)
                self.assertFalse(any(path.startswith('/program/') for path in paths))
                self.assertFalse(errors, errors)
                if shot := os.getenv('HELENE_TEST_MINIAPP_SHOT'):
                    await page.locator('.voice-settings').evaluate('e=>e.scrollIntoView()')
                    await page.screenshot(path=shot)
            finally:
                await browser.close()


if __name__ == '__main__':
    # Browser QA requires a separate built distribution, not the source updater.
    if os.getenv('HELENE_TEST_MINIAPP_DIST'):
        ServerEntry.test_direct_browser = ServerEntry.check_direct_browser
    unittest.main()
