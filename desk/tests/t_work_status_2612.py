"""Offline owner read model. No runner, network or actual settings."""
import asyncio
import hashlib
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
from deskd import readers, rooms, work_status


URL = '/api/work-status'
NOW = '2026-12-26T00:00:00Z'
RID = 'run-20261201T010000000000Z-0123abcd'
SECRET = 'private-sentinel'
ROOM = 'window-1234cdef'
NOTE = 'note:20261201T010000000000Z__to__' + ROOM


class WorkStatus(unittest.TestCase):
    def setUp(self):
        self.tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.tree / 'memory').mkdir()
        self.enterContext(patch.object(readers, 'tree', return_value=self.tree))
        self.config = self.put('helene.json', {'owner': {'name': 'Маша'}, 'agent': {'frame_language': 'ru'}})
        self.enterContext(patch.object(readers, 'config_path', return_value=self.config))

    def put(self, rel, data):
        p = self.tree / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        return p

    def dispatch(self, query='', role='owner'):
        return asyncio.run(deskapp._tunnel_dispatch('GET', URL + query, None, role=role))

    def view(self, query=''):
        response = self.dispatch(query)
        self.assertEqual(response['status'], 200, response)
        self.assertNotIn(SECRET, json.dumps(response))
        return response['body']

    def state(self):
        return {p.relative_to(self.tree): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.tree.rglob('*')}

    def card(self, key, **change):
        row = dict(schema='praxis.work.card.v1', id=key, goal='Price <b>中文</b>', origin='praxis:self',
                   revision=1, status='waiting', updated_at=NOW, wake={'wake_on': 'Second opinion'},
                   blocker='stale ' + SECRET, evidence=[SECRET], run_ids=[]) | change
        return self.task('tasks/' + key, row)

    def task(self, folder, row):
        raw = '\n'.join(k + ': ' + json.dumps(v, ensure_ascii=False) for k, v in row.items())
        return self.put('memory/work/' + folder + '/TASK.md', f'---\n{raw}\n---\n{SECRET}'.encode())

    def case_id(self, slot='смета'):
        data = json.dumps([rooms.owner_stamp(self.config), ROOM, NOTE, slot], separators=(',', ':'))
        return 'case-' + hashlib.sha256(data.encode()).hexdigest()[:32]

    def case(self, slot='смета', status='waiting', goal='Сверить смету <b>中文</b>', src=None, **change):
        source = dict(scope='owner', kind='chat_turn', principal_id='unknown', chat_id=ROOM, run_id=RID,
                      owner_stamp=rooms.owner_stamp(self.config), message_ids=[], ingress_id=NOTE,
                      call_id=SECRET) | (src or {})
        case = dict(source=source, next_move='Проверить даты', wait_for='document', event={}, slot=slot, cursor=NOTE,
                    report_required=True, report={}, claim={}, reason=SECRET) | change
        return self.card(self.case_id(slot), kind='continuity', goal=goal, status=status, continuity=case, run_ids=[RID])

    def linked(self, scope='owner'):
        root = 'code-12345678'
        row = dict(schema='praxis.work.linked.pilot.v2', id='linked-' + root, root_id=root,
                   phase='blocked', revision=1, history=[{'note': SECRET}], goal='G', next_move='Проверить',
                   reason='Need confirmation', updated_at=NOW, address={'scope': scope, 'chat': 'window'},
                   source_run=RID, waits={'hash': {'wait_goal': 'Wait for Ж'}}, delivery_state='settled')
        data = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
        row.update(state_sha256=hashlib.sha256(data).hexdigest())
        return self.task('linked/' + root, row)

    def run_record(self, rid=RID, status='in_doubt', events=b'', **context):
        path = f'memory/runs/{rid[4:8]}-{rid[8:10]}/{rid}/'
        self.put(path + 'events.jsonl', events)
        ctx = dict(run_id=rid, scope='owner', principal_id='unknown', origin_chat_id='window', goal=SECRET) | context
        return self.put(path + 'manifest.json', dict(schema='praxis.run.v1', status=status,
                        updated_at=NOW, context=ctx, event_seq=0))

    def file(self, key, state='pending', scope='owner', chat='window', **fields):
        row = dict(schema='praxis.media.outbox.v1', queue_id=key, state=state, updated_at=1760000000,
                   item=dict(queue_id=key, scope=scope, target_chat_id=chat, run_id=RID, kind='document',
                             path=SECRET, caption=SECRET), result={'status': state, 'reason': SECRET})
        return self.put(f'workspace/media/outbox-ledger/{key}.json', row | fields)

    def test_owner_http_tunnel_mini_app_and_direct_handler(self):
        self.card('next')
        route, _ = deskapp.match_route('GET', URL)
        self.assertFalse(deskapp._open_path(URL))
        self.assertIsNone(deskapp.match_route('POST', URL)[0])
        with patch.object(work_status, 'snapshot', side_effect=AssertionError('must not read')):
            for role in ('device', '', 'computer-desktop', 'computer-controller'):
                self.assertEqual(self.dispatch(role=role)['status'], 403)
                with self.assertRaises(web.HTTPForbidden):
                    asyncio.run(route.handler(deskapp.Call({}, {}, None, True, role)))

        async def http(scope):
            req = make_mocked_request('GET', URL, headers={'Authorization': 'Bearer synthetic', 'Host':'localhost'})
            device = {'scope': scope, 'hash': deskapp._key_hash('synthetic'), 'pair':'tg:12'}
            with patch.object(deskapp, 'TOKEN', ''), patch.object(deskapp, '_device_ok', return_value=True), \
                    patch.object(deskapp, '_devices', return_value=[device]), patch.object(deskapp, '_tg_owner_id', return_value='12'):
                return await deskapp.auth_middleware(req, deskapp._http_handler(route))

        self.assertEqual(asyncio.run(http('device')).status, 403)
        response = asyncio.run(http('program'))
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(json.loads(response.body), self.view())
        self.assertEqual(self.dispatch('?section=bad')['status'], 400)
        self.assertEqual(self.dispatch('?limit=NaN')['status'], 400)

    def test_new_profile_empty_and_read_only(self):
        before = self.state()
        for page in self.view().values():
            self.assertFalse(page['incomplete'])
            self.assertEqual(page['total'], 0)
        self.assertEqual(before, self.state())

    def test_cards_blockers_and_source_without_drafts_or_visitor_text(self):
        self.run_record()
        self.card('goal', origin='unknown', run_ids=[RID])
        self.card('closed', goal=SECRET, status='done')
        self.card(SECRET, origin='123', goal=SECRET, wake={'wake_on': SECRET})
        self.case(status='verifying', report={'state':'unknown', 'text': SECRET})
        linked = self.linked()
        before = self.state()
        page = self.view()['cards']
        self.assertFalse(page['incomplete'], page)
        self.assertEqual(page['total'], 4)
        self.assertEqual(before, self.state())
        rows = {r['id']: r for r in page['items']}
        hidden = next(r for r in rows.values() if r['redacted'])
        self.assertTrue(hidden['id'].startswith('ref-'))
        self.assertEqual(rows['goal']['chat_id'], 'window')
        self.assertEqual(rows['goal']['goal'], 'Price <b>中文</b>')
        self.assertEqual(rows['goal']['waiting_for'], ['Second opinion'])
        self.assertEqual(rows[self.case_id()]['report'], 'unknown')
        self.assertTrue(rows[self.case_id()]['attention'])
        item = rows['linked-code-12345678']
        self.assertEqual(item['next_move'], 'Проверить')
        self.assertEqual(item['blocker'], 'Need confirmation')
        self.assertEqual(item['report'], '')  # delivery_state is not an owner report
        self.assertEqual(item['source_run'], RID)
        self.assertEqual(item['waiting_for'], ['Wait for Ж'])
        linked.write_bytes(linked.read_bytes().replace(b'Need confirmation', b'Something else'))
        page = self.view()['cards']
        self.assertTrue(page['incomplete'])
        self.assertEqual(page['total'], 3)
        self.linked(scope='group')
        other = next(r for r in self.view()['cards']['items'] if r['kind'] == 'linked')
        self.assertEqual((other['chat_id'], other['goal'], other['root_id']), ('', '', ''))

    def test_two_promises_one_chat_and_timed_input(self):
        second = 'звонок'
        self.case(time_rule='both', when=1893456000)
        self.case(second, goal='Позвонить', wait_for='message', time_rule='either', when=1893456000,
                  report_required=False)
        before = self.state()
        one, two = self.view()['cards']['items']
        self.assertEqual(before, self.state())
        self.assertEqual(one['goal'], 'Сверить смету <b>中文</b>')
        self.assertEqual((one['id'], one['waiting_for'], one['time_rule'], one['received'], one['report'],
                          one['attention'], one['when_at']),
                         (self.case_id(), ['document'], 'both', False, 'owed', True, '2030-01-01T00:00:00+00:00'))
        self.assertEqual((two['id'], two['waiting_for'], two['time_rule'], two['attention'], two['report']),
                         (self.case_id(second), ['message'], 'either', False, ''))
        self.assertEqual(one['chat_id'], two['chat_id'])
        self.assertNotIn(RID, json.dumps(one))
        event = dict(ingress_id=NOTE.replace('T01', 'T02'), chat_id=ROOM, text=SECRET,
                     documents=[dict(path=SECRET, sha256='0'*64, size=1)])
        self.case(time_rule='both', when=1893456000, event=event)
        one = next(r for r in self.view()['cards']['items'] if r['id'] == self.case_id())
        self.assertTrue(one['received'])
        self.assertFalse(one['attention'])
        self.case(status='verifying', wait_for='manual', report=dict(state='ready', notice_revision=3, text=SECRET))
        one = self.view()['cards']['items'][0]
        self.assertEqual((one['notice'], one['report'], one['waiting_for']), (True, 'ready', ['manual']))
        self.case(status='blocked')
        one = self.view()['cards']['items'][0]
        self.assertTrue(one['attention'])
        self.assertNotIn('blocker', one)

    def test_case_and_its_return_disappear_on_owner_change(self):
        self.case()
        self.run_record(kind='task_window', work_id=self.case_id(), principal_id='praxis:self')
        current = self.view()
        self.assertEqual(current['runs']['items'][0]['chat_id'], ROOM)
        self.assertNotIn(RID, json.dumps(current))
        self.assertNotIn(self.case_id(), json.dumps(readers.board()))
        for config in ({'owner': {'name': 'new'}}, b'{'):
            self.put('helene.json', config)
            result = self.view()
            for name in ('cards', 'runs'):
                self.assertEqual(result[name]['items'], [])
                self.assertTrue(result[name]['incomplete'])
            self.assertNotIn(ROOM, json.dumps(result))
        self.put('helene.json', {'owner': {'name': 'Маша'}})
        stamp = rooms.owner_stamp(self.config)
        with patch.object(rooms, 'owner_stamp', side_effect=[stamp, 'changed']):
            self.assertEqual(self.view('?section=cards')['cards']['items'], [])

    def test_malformed_case_never_falls_back_to_legacy_owner(self):
        self.card('legacy')
        for changes in ({'scope': 'known'}, {'principal_id':'123'}, {'chat_id':'123'},
                        {'ingress_id':NOTE.split('__to__')[0]}, {'owner_stamp':''}, {'kind':'task_window'}):
            self.case(src=changes, goal=SECRET)
            result = self.view()['cards']
            self.assertTrue(result['incomplete'])
            self.assertEqual([r['id'] for r in result['items']], ['legacy'])
        self.card(self.case_id(), goal=SECRET)
        self.assertEqual(self.view()['cards']['total'], 1)

    def test_named_desire_uses_current_next_move_and_no_repair(self):
        self.card('own', origin='work_engine', desire_id='desire-1', goal='stale', fingerprint=[SECRET])
        raw = ''.join(json.dumps(dict(schema='praxis.desire.event.v1', desire_id='desire-1',
                      state=dict(statement='Current', next_move=move, why_it_matters=SECRET))) + '\n'
                      for move in (SECRET, 'new'))
        self.put('memory/desires/events.jsonl', raw.encode())
        before = self.state()
        row = self.view()['cards']['items'][0]
        self.assertEqual((row['goal'], row['next_move']), ('Current', 'new'))
        self.assertEqual(before, self.state())

    def test_old_run_after_201_newer_ones_and_strict_wal_tail(self):
        self.run_record()
        for i in range(201):
            self.run_record(f'run-20261202T010000000000Z-{i:08x}', 'done')
        self.assertNotIn(RID, {r['id'] for r in readers.list_runs(limit=200, with_titles=False)})
        rid = RID[:-8] + '12345678'
        event = dict(schema='praxis.run.event.v1', run_id=rid, seq=1, kind='status_changed',
                     from_status='running', to_status='in_doubt', reason=SECRET, at=NOW)
        tail = json.dumps(event).encode() + b'\n'
        self.run_record(rid, 'running', tail, scope='known', origin_chat_id='123')
        before = self.state()
        page = self.view()['runs']
        self.assertFalse(page['incomplete'], page)
        self.assertEqual(page['total'], 2)
        self.assertEqual(before, self.state())
        wal = next(r for r in page['items'] if r['id'] == rid)
        self.assertEqual((wal['status_source'], wal['chat_id']), ('wal_tail', ''))
        self.assertTrue(wal['redacted'])
        self.run_record(rid, 'running', tail + b'{')
        self.assertTrue(self.view()['runs']['incomplete'])
        self.run_record(rid, 'running', tail.replace(b'"seq": 1', b'"seq": 3'))
        page = self.view()['runs']
        self.assertTrue(page['incomplete'])
        self.assertEqual(page['total'], 1)
        self.run_record(RID, events=b'{bad}\n')
        self.assertTrue(self.view()['runs']['items'][0]['partial'])

    def test_spool_receipts_not_sentiment_or_delivered_tombstones(self):
        self.file('ok', 'delivered', result={'status':'delivered', 'message_id':'helene-' + 'a'*24})
        self.file('ok2', 'delivered', chat='1234', result={'status':'delivered', 'message_id':'55'})
        self.file('legacy', 'delivered', result={'status':'delivered', 'policy':'drop'})
        self.file('wrong-transport', 'delivered', result={'status':'delivered', 'message_id':'55'})
        self.file('text', 'delivered', result={'status':'delivered', 'message_id':SECRET})
        self.file('pending')
        self.file('rate', media_reason='cooldown')
        self.file('sending', media_reason='sending')
        self.file('closed', 'failed')
        self.file(SECRET, 'expired', scope='known', chat='123')
        self.put('media/outbox-ledger/ignored.json', {})
        before = self.state()
        page = self.view()['files']
        self.assertFalse(page['incomplete'], page)
        self.assertEqual(before, self.state())
        self.assertCountEqual([r['status'] for r in page['items']],
                              ['unconfirmed', 'unconfirmed', 'unconfirmed', 'sending', 'failed', 'expired'])
        row = next(r for r in page['items'] if r['status'] == 'sending')
        self.assertEqual((row['target_chat_id'], row['run_id']), ('window', RID))
        row = next(r for r in page['items'] if r['status'] == 'expired')
        self.assertEqual((row['target_chat_id'], row['run_id']), ('', ''))

    def test_read_failures_and_bounded_pages_are_independent(self):
        self.run_record()
        self.file('bad', 'expired').write_bytes(b'{')
        self.file('good', 'failed')
        self.card('bad').write_bytes(b'---\nnot a card\n---\n')
        for i in range(51):
            self.card(f'good-{i:02}', goal='Z' * 2000)
        view = self.view('?limit=5000')
        self.assertTrue(view['files']['incomplete'])
        self.assertEqual(view['files']['total'], 1)
        self.assertFalse(view['runs']['incomplete'])
        self.assertEqual(view['runs']['total'], 1)
        page = view['cards']
        self.assertTrue(page['incomplete'])
        self.assertEqual((page['total'], len(page['items']), page['next_offset']), (51, 50, 50))
        self.assertTrue(page['items'][0]['truncated'])
        query = '?section=cards&cards_offset=50&cards_revision=' + page['revision']
        with patch.dict(work_status.SECTIONS, {'runs':lambda _: self.fail('no run scan')}):
            view = self.view(query)
        self.assertEqual(list(view), ['cards'])
        self.assertEqual(view['cards']['items'][0]['id'], 'good-50')
        self.assertIsNone(view['cards']['next_offset'])
        self.card('good-00', status='done')
        page = self.view(query)['cards']
        self.assertTrue(page['stale'])
        self.assertEqual((page['offset'], page['items'][0]['id']), (0, 'good-01'))

    def test_old_room_and_pending_text(self):
        from deskd.rooms import ROOM_DEFAULT, ROOM_LEGACY
        self.run_record(origin_chat_id=ROOM_LEGACY)
        self.file('before', media_reason='waiting_text')
        view = self.view()
        self.assertEqual(view['runs']['items'][0]['chat_id'], ROOM_DEFAULT)
        self.assertEqual(view['files']['items'][0]['status'], 'waiting_text')
        self.assertFalse(view['files']['incomplete'])

    def test_redirected_storage_refused(self):
        file = self.file('outside', 'failed')
        outside = self.tree / 'secret.json'
        file.replace(outside)
        file.hardlink_to(outside)
        page = self.view()['files']
        self.assertTrue(page['incomplete'])
        self.assertEqual(page['items'], [])

    def test_bad_inputs_do_not_erase_other_groups(self):
        self.put('memory/work/tasks/broken/TASK.md',
            b'---\nschema: "praxis.work.card.v1"\nid: "broken"\nrevision: 1\nstatus: "ready"\n'
            b'origin: "praxis:self"\ngoal: "\\ud800"\n---\n')
        self.put('memory/runs/2026-12/imported/manifest.json', {'status': 'in_doubt'})
        self.file('ok', 'expired')
        response = self.view()
        self.assertTrue(response['cards']['incomplete'])
        self.assertTrue(response['runs']['incomplete'])
        self.assertEqual(response['files']['total'], 1)


if __name__ == '__main__':
    unittest.main()
