"""Owner schedule through both desk transports, without an agent or live profile."""
import asyncio
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deskapp
from deskd import agenda, readers


class AgendaSnapshot(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.tree = Path(tmp)
        self.path = self.tree / 'memory/tasks.json'
        self.path.parent.mkdir()
        self.enterContext(patch.object(readers, 'tree', return_value=self.tree))
        self.enterContext(patch.object(readers, 'product_config', return_value={}))
        self.enterContext(patch.object(readers, 'config_path', return_value=None))
        self.enterContext(patch.object(readers, 'health', return_value={'alarms': []}))
        self.enterContext(patch.object(readers, 'mode_state', return_value={}))
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    def write(self, items):
        self.path.write_text(json.dumps(items, ensure_ascii=False), encoding='utf8')

    def alarm(self, i, **fields):
        return dict(id=f'{i:08x}', kind='wake', status='pending', goal='Русский 中文 <b> {raw}',
                    created=(self.now + dt.timedelta(seconds=i)).isoformat(),
                    when=(self.now + dt.timedelta(minutes=i)).isoformat()) | fields

    def dispatch(self, path='/api/agenda', role='owner'):
        return asyncio.run(deskapp._tunnel_dispatch('GET', path, None, role=role))

    def test_whole_snapshot_counts_and_next_wake_outside_old_cut(self):
        for n in (0, 41, 121, 150):
            with self.subTest(n=n):
                rows = [self.alarm(i) for i in range(1, n+1)]
                self.write(rows + [self.alarm(400, status='done')])
                view = self.dispatch()['body']
                self.assertEqual(view['source'], 'ok')
                self.assertTrue(view['complete'])
                self.assertEqual(view['active_count'], n)
                self.assertEqual(view['total'], n+1)
                self.assertEqual([a['id'] for a in view['active']], [a['id'] for a in reversed(rows)])
                self.assertEqual(view['next_wake'], rows[0]['when'] if n else None)
                state = self.dispatch('/api/state')['body']
                self.assertEqual(state['agenda_source'], 'ok')
                self.assertEqual(state['next_wake'], view['next_wake'])
                if n:
                    self.assertNotIn(rows[0]['goal'], json.dumps(state, ensure_ascii=False))
                self.assertIsNotNone(dt.datetime.fromisoformat(view['snapshot_at']).tzinfo)

    def test_missing_invalid_unreadable_empty_disappears_and_recovers(self):
        def unavailable(source):
            view = self.dispatch()['body']
            self.assertEqual(view['source'], source)
            self.assertFalse(view['complete'])
            self.assertEqual(view['active'], [])
            self.assertIsNone(view['active_count'])
            self.assertIsNone(view['total'])
            self.assertIsNone(view['next_wake'])
            self.assertEqual(self.dispatch('/api/state')['body']['agenda_source'], source)

        unavailable('missing')
        for data in (b'{', b'{}', b'\xff', b'[null]', b'[{}]', b'[{"status": []}]',
                     b'[{"id":"a","kind":"wake","status":"pending","claim":NaN}]',
                     b'[{"id":"a","kind":"wake","status":"done","status":"pending"}]',
                     b'[{"id":"a","kind":"wake","status":"pending","goal":"\\ud800"}]'):
            with self.subTest(data=data):
                self.path.write_bytes(data)
                unavailable('error')
        self.path.unlink()
        self.path.mkdir()
        unavailable('error')
        self.path.rmdir()
        self.write([])
        view = self.dispatch()['body']
        self.assertEqual((view['source'], view['active_count'], view['total']), ('ok', 0, 0))
        self.write([self.alarm(1)])
        with patch.object(agenda, '_MAX_BYTES', self.path.stat().st_size - 1):
            unavailable('error')
        self.assertEqual(self.dispatch()['body']['active_count'], 1)
        self.path.unlink()
        unavailable('missing')
        self.write([self.alarm(2)])
        self.assertEqual(self.dispatch()['body']['active'][0]['id'], self.alarm(2)['id'])

    def test_holds_overshadow_time_and_no_implicit_recurrence_or_private_metadata(self):
        dep = ['code-12345678', 'agent-12345678']
        focus = dict(status='focus_pending', work_id='my-work', after_forge=dep, author='praxis')
        receipt = dict(task_id=dep[0], agent_id=dep[1], status='done', result_sha256='a'*64,
                       private='never-project')
        alarms = [self.alarm(1, after_run='run-previous'), self.alarm(2, **focus),
                  self.alarm(3, claim={'at': 'never-project'}), self.alarm(4, **focus, forge_result=receipt),
                  self.alarm(5, **focus, forge_result=receipt | {'agent_id': 'other'}),
                  self.alarm(6, kind='note'), self.alarm(7, when=None, recur='daily 12:00'),
                  self.alarm(8, when=(self.now-dt.timedelta(hours=1)).isoformat()),
                  self.alarm(9, when='bad'), self.alarm(10, status='blocked'),
                  self.alarm(11, when=None), self.alarm(12, work_id='wrong-status'),
                  self.alarm(13, kind='window', _keat_wake_source='never-project',
                             helene_origin={'owner_stamp': 'never-project'}), self.alarm(14)]
        self.write(alarms)
        before = self.path.read_bytes()
        view = self.dispatch()['body']
        rows = list(reversed(view['active']))
        self.assertEqual([a['eligibility'] for a in rows], [
            'waiting_run', 'waiting_forge', 'claimed', 'verify', 'verify', 'scheduled', 'recurring',
            'due', 'verify', 'verify', 'due', 'verify', 'scheduled', 'scheduled'])
        self.assertEqual(view['next_wake'], alarms[12]['when'])
        self.assertEqual(rows[0]['after_run'], 'run-previous')
        self.assertEqual(rows[1]['after_forge'], dep)
        self.assertTrue(rows[2]['claimed'])
        self.assertTrue(rows[3]['forge_ready'])
        self.assertFalse(rows[4]['forge_ready'])
        self.assertNotIn('never-project', json.dumps(view))
        self.assertEqual(rows[0]['goal'], alarms[0]['goal'])
        self.assertEqual(self.dispatch('/api/state')['body']['next_wake'], view['next_wake'])
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        del alarms[0]['after_run']
        self.write(alarms)
        self.assertEqual(self.dispatch()['body']['next_wake'], alarms[0]['when'])

    def test_failed_claim_is_not_a_running_reminder(self):
        self.write([self.alarm(1, status='focus_pending', work_id='my-work',
                               claim={'failed_without_output': True, 'reason':'private'})])
        view = self.dispatch()['body']
        self.assertEqual(view['active'][0]['eligibility'], 'verify')
        self.assertIsNone(view['next_wake'])
        self.assertNotIn('private', json.dumps(view))

    def test_local_clock_offsets_bad_times_and_duplicate_ids(self):
        instant = self.now + dt.timedelta(hours=4)
        local = instant.astimezone().replace(tzinfo=None).isoformat()
        later = (instant + dt.timedelta(hours=1)).astimezone(dt.timezone(dt.timedelta(hours=-9)))
        rows = [self.alarm(1), self.alarm(1), self.alarm(2, when='0001-01-01T00:00+14:00'),
                self.alarm(3, when=local), self.alarm(4, when=later.isoformat())]
        self.write(rows)
        view = self.dispatch()['body']
        self.assertEqual(dt.datetime.fromisoformat(view['next_wake']), instant)
        self.assertEqual(view['active'][1]['when'], local)
        self.assertEqual(dt.datetime.fromisoformat(view['active'][1]['when_at']), instant)
        self.assertEqual([r['eligibility'] for r in view['active'][2:]], ['verify']*3)

    def test_same_owner_boundary_on_http_tunnel_and_direct_handler(self):
        self.write([self.alarm(1)])
        route, _ = deskapp.match_route('GET', '/api/agenda')
        self.assertFalse(deskapp._open_path('/api/agenda'))
        with patch.object(readers, 'agenda', side_effect=AssertionError('must not read')):
            for role in ('device', '', 'computer-controller', 'computer-desktop'):
                self.assertFalse(deskapp._scope_ok(role, '/api/agenda'))
                self.assertEqual(self.dispatch(role=role)['status'], 403)
                with self.assertRaises(web.HTTPForbidden):
                    asyncio.run(route.handler(deskapp.Call({}, {}, None, True, role)))

        async def request(token):
            req = make_mocked_request('GET', '/api/agenda', headers={
                'Authorization': 'Bearer ' + token, 'Host': '127.0.0.1'})
            return await deskapp.auth_middleware(req, deskapp._http_handler(route))

        with patch.object(deskapp, 'TOKEN', 'fixture'), patch.object(deskapp, '_device_ok', return_value=False):
            self.assertEqual(asyncio.run(request('unknown')).status, 403)
            response = asyncio.run(request('fixture'))
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(json.loads(response.body)['active'], self.dispatch()['body']['active'])


if __name__ == '__main__':
    unittest.main()
