"""Exercise the desk adapter with a real speech store in the test tree."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from test_praxis_phone import app, TREE


class PerceptionHTTP(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # The production mount provides /data. A standalone checkout has
        # the same modules in the top-level praxis directory.
        repo = Path(__file__).resolve().parent.parent.parent.parent
        source = repo / 'praxis'
        if (source / 'speech_input.py').is_file():
            self.enterContext(patch.object(sys, 'path', [str(source), *sys.path]))
        self.enterContext(patch.dict(os.environ, {'HELENE_TREE': str(TREE)}))
        app.TOKEN = 'synthetic-owner'
        app._DEVICES_CACHE = {'stamp': None, 'rows': []}
        app._save_devices([{'id': 'fixture', 'hash': app._key_hash('synthetic-phone')}])
        self.api = TestClient(TestServer(app.build_app()))
        await self.api.start_server()
        self.base = '/api/speech/perception'
        self.owner = {'Authorization': 'Bearer synthetic-owner'}
        self.phone = {'Authorization': 'Bearer synthetic-phone'}

    async def asyncTearDown(self):
        await self.api.close()

    async def test_access(self):
        for method, headers in [('GET', {}), ('POST', {}),
                                ('POST', dict(self.phone, Origin='https://other.invalid'))]:
            r = await self.api.request(method, self.base, headers=headers,
                                       json={} if method == 'POST' else None)
            self.assertEqual(r.status, 403)

    async def test_save(self):
        r = await self.api.get(self.base, headers=self.phone)
        first = await r.json()
        self.assertTrue(first['ok'], first)
        old = first['settings']
        self.assertEqual(old['recognition'], 'whisper')
        r = await self.api.post(self.base, headers=self.phone, json=dict(old, recognition='auto'))
        result = await r.json()
        self.assertTrue(result['ok'], result)
        r = await self.api.post(self.base, headers=self.owner, json=old)
        self.assertEqual((await r.json())['error'], 'revision_conflict')
        r = await self.api.get(self.base, headers=self.owner)
        self.assertEqual((await r.json())['settings']['recognition'], 'auto')
        self.assertFalse((TREE / 'memory/.state/speech/selection.json').exists())

    async def test_fish(self):
        r = await self.api.get('/api/speech/status', headers=self.phone)
        self.assertEqual(r.status, 200)
        result = await r.json()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['saved_fish'], [])
