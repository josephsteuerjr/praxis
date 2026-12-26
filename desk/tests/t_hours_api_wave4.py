"""Invoke the actual desk channel dispatcher with synthetic records only."""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import deskapp
from t_hours_wave4 import manifest


class HourRoute(unittest.TestCase):
    def test_mix_page_roles_and_legacy(self):
        def request(query='', role='owner', room='window'):
            return asyncio.run(deskapp._tunnel_dispatch('GET', '/api/chat/' + room + '?' + query, None, role=role))
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(deskapp.readers, 'tree', return_value=Path(folder)), \
                patch.object(deskapp.readers, 'chat_tail', return_value=[{'text': 'owner'}]) as chat:
            for i in range(4):
                manifest(Path(folder), i)
            self.assertEqual(request('hours=1&fast=1')['body'], [{'text': 'owner'}])
            self.assertEqual(request('hours=only', 'computer-controller')['status'], 403)
            for role in ('owner', 'device'):
                self.assertEqual(request('n=1', role)['body'], [{'text': 'owner'}])
                self.assertEqual(request('hours=1', role, 'window-01234567')['body'], [{'text': 'owner'}])
                self.assertEqual(len(request('n=1&hours=1', role)['body']), 2)
                mixed = request('n=1&hours=1&hour_limit=3', role)['body']
                self.assertEqual(len(mixed), 4)
                self.assertNotIn('PRIVATE', str(mixed))
                chat.reset_mock()
                query = 'hours=only&hour_limit=3'
                newest = request(query, role)['body']
                self.assertFalse(newest['incomplete'])
                self.assertEqual(newest['rows'], mixed[1:])
                earlier = request(query + '&before=' + quote(newest['next_before']), role)['body']
                self.assertEqual(len(earlier['rows']), 1)
                self.assertEqual(earlier['next_before'], '')
                self.assertEqual(request(query + '&before=x', role)['status'], 400)
                self.assertEqual(request('hours=1&hour_limit=x', role)['status'], 400)
                chat.assert_not_called()
                self.assertEqual(request('n=1&hours=1&hour_limit=3&fast=1', role)['body'], mixed)
            manifest(Path(folder), 1).write_text('bad', encoding='utf8')
            self.assertTrue(request('hours=only')['body']['incomplete'])


if __name__ == '__main__':
    unittest.main()
