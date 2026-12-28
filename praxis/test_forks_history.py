"""History without any selection journal, model, delivery or external service."""
from hashlib import sha256
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import forks_events as events
import forks_history as history
import forks_runtime as runtime
import group_context as gc
import memory_life as life
import telegram_routes as routes
from test_coverage_vs_current import Base, ROOM, OTHER
from test_forks_events import GROUP, TOPIC, at


class PostingTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        events.init(self.db)
        self.db.execute('CREATE TABLE locator(id TEXT PRIMARY KEY,digest TEXT) WITHOUT ROWID')
        history.init(self.db)

    def put(self, event):
        chat = event['chat_id']
        lost = events.put(self.db, chat, event)
        version = sha256(json.dumps(event).encode()).hexdigest()
        self.db.execute('INSERT INTO locator VALUES(?,?)', (event['id'], version))
        history.put(self.db, chat, event, lost)

    def test_edit_oldest_and_deep_common_word_page_do_not_scan(self):
        for i in range(1, 2001):
            self.put(at(GROUP, i, i, text=f'частое слово {i}'))
        self.db.execute('UPDATE ev SET covered=1')
        self.db.execute('ANALYZE')
        history.verify(self.db)
        steps = []
        self.db.set_progress_handler(lambda: steps.append(1), 50)
        try:
            self.put(at(GROUP, 2001, '1:edit:1', 2, text='исправили'))
            self.assertEqual(history._seek(self.db, [1], {'частое', 'слово'}, 7, 6), [6,5,4,3,2])
            self.assertEqual(history._seek(self.db, [1], {'исправили'}, 5000, 6), [2001])
        finally:
            self.db.set_progress_handler(None, 0)
        self.assertLess(len(steps) * 50, 3000)
        history.verify(self.db)

    def test_losing_edit_and_peer_wide_delete_never_revive_withdrawn_text(self):
        self.put(at(GROUP, 1, 10, text='old'))
        self.put(at(TOPIC, 2, '10:edit:1', 9, text='winning'))
        self.put(at(GROUP, 3, '10:edit:late', 2, text='losing'))
        self.assertEqual([tuple(r) for r in self.db.execute('SELECT place,chat FROM history_item')],
                         [(TOPIC, TOPIC)])
        history.verify(self.db)
        self.put(at(GROUP, 4, '10:delete', 1, text='deleted'))
        self.put(at(TOPIC, 5, '10:edit:later', 10, text='too late'))
        self.assertFalse(self.db.execute('SELECT 1 FROM history_term').fetchone())
        self.assertFalse(self.db.execute('SELECT 1 FROM history_item').fetchone())
        history.verify(self.db)

    def test_reject_wrong_posting_even_with_same_count(self):
        self.put(at(GROUP, 1, 10, text='alpha'))
        self.db.execute("UPDATE history_term SET word='beta'")
        with self.assertRaisesRegex(RuntimeError, 'posting'):
            history.verify(self.db)

    def test_credential_floor_and_tokenless_index_coverage(self):
        fake = 'ghp_' + 'X' * 32
        for n, key in enumerate(['actor', 'text', 'source_id'], 1):
            self.put(at(GROUP, n, n, **{key: fake}) if key != 'source_id'
                     else at(GROUP, n, fake))
        self.put(at(GROUP, 4, 4, text='never\0print'))
        self.put(at(GROUP, 5, 5, text='✈️'))
        self.put(at(GROUP, 6, 6, text='X' * 20001))
        self.assertEqual(tuple(self.db.execute('SELECT events,current,indexed,searchable '
                                               'FROM history_stats').fetchone()), (6,6,1,0))
        history.verify(self.db)


def search(store, query, chat=ROOM, **kwargs):
    return history.navigate(store, chat, action='search', query=query, **kwargs)


def read(store, hit, chat=ROOM):
    return history.navigate(store, chat, action='open', address=hit['address'],
                            version=hit['version'])['results']


@unittest.skipUnless(os.name == 'posix', 'Store uses POSIX locks')
class History(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}))

    def test_import_fold_edit_delete_restart_and_rebuild(self):
        a = self._msg(11, 'Почта отправлена')
        b = self._msg(12, 'Почта готова')
        self._compact([a, b])
        self._msg(12, 'Почта готова', chat=OTHER)
        life.append_event('mail_received', text='Почта подтверждена', chat_id=ROOM, ts=13.)
        day, = life.EVENTS_DIR.glob('*.jsonl')
        with runtime.Store() as store:
            store.import_room(ROOM)
            page = search(store, 'ПОЧТА')
            self.assertEqual(page['coverage']['indexed'], 2)
            second, first = page['results']
            self.assertTrue(first['covered'])
            self.assertEqual(first['actor'], a['actor'])
            self.assertEqual(first['address'], 'life:' + a['id'])
            self.assertEqual(first['version'], sha256(day.read_bytes().splitlines(True)[0]).hexdigest())
            self.assertEqual(read(store, first), [first])
            self.assertFalse(read(store, first, OTHER))
            self.assertFalse(read(store, dict(first, version='c'*64)))
            with runtime.activate(store):
                edit = self._edit(11, 'Отложена')
                self.assertFalse(read(store, first))
                self.assertEqual(search(store, 'Почта')['results'], [second])
                self.assertEqual(search(store, 'отложена')['results'][0]['text'], edit['text'])
                self._delete(11)
                self.assertFalse(search(store, 'отложена')['results'])
                self.assertEqual(read(store, second), [second])
        for rebuild in [False, True]:
            if rebuild:
                runtime.Store.rebuild(ROOM)
            with runtime.Store() as store:
                self.assertEqual(search(store, 'Почта')['results'], [second])
                self.assertEqual(search(store, 'deleted')['coverage']['indexed'], 1)
                self.assertFalse(read(store, first))

    def test_scope_narrower_than_historical_binding(self):
        alias = ROOM + '__topic__49'
        self._msg(60, 'Север', chat=alias)
        self._msg(61, 'Юг')
        life.bind_place(ROOM, [alias])
        with runtime.Store() as store:
            store.import_room(ROOM)
            hit, = search(store, 'север')['results']
            routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
            self.assertFalse(read(store, hit))
            self.assertEqual(read(store, hit, alias), [hit])
            self.assertEqual(search(store, 'юг', alias)['results'], [])
            self.assertEqual(search(store, 'север')['coverage']['events'], 1)
            self.assertEqual(search(store, 'север', alias)['coverage']['events'], 1)
            routes.observe_branches(ROOM, {49: None})
            self.assertEqual(read(store, hit), [hit])

    def test_paging_is_scoped_and_checks_both_query_and_generation(self):
        with runtime.Store() as store:
            store.import_room('42')
            with runtime.activate(store):
                originals = [self._msg(n, 'ёж ёж трамвай', chat='42') for n in range(1, 6)]
                first = search(store, 'ЁЖ _трамвай', '42', limit=2)
                self._msg(1, 'Ёж', chat='43')  # irrelevant commit, same terms
                def after(page):
                    return dict(offset=page['next_offset'], link_version=page['link_version'], limit=2)
                second = search(store, 'ёж трамвай', '42', **after(first))
                last = search(store, 'ёж трамвай', '42', **after(second))
                self.assertIsNone(last['next_offset'])
                self.assertEqual([h['address'] for p in [first,second,last] for h in p['results']],
                                 ['life:' + a['id'] for a in reversed(originals)])
                with self.assertRaises(ValueError):
                    search(store, 'ёж', '42', **after(first))
                self._edit(1, 'Автобус', chat='42')
                with self.assertRaises(ValueError):
                    search(store, 'ёж трамвай', '42', **after(first))

    def test_archive_ahead_of_life_is_resolved_before_search(self):
        self._msg(11, 'active')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                old, = search(store, 'active')['results']
                self.assertTrue(gc.observe_message(peer_id=ROOM, message_id=11, topic_id=None,
                    timestamp=11, sender_id=42, sender_name='Николай', reply_to_message_id=None,
                    text='revoked', edited_at=9999., revision_order=3, origin='live'))
                self.assertFalse(read(store, old))
                self.assertFalse(search(store, 'active')['results'])
                self.assertIn('revoked', search(store, 'revoked')['results'][0]['text'])

    def test_points_read_original_even_after_index_loss_and_fail_on_byte_change(self):
        self._msg(11, 'alpha')
        with runtime.Store() as store:
            store.import_room(ROOM)
            hit, = search(store, 'alpha')['results']
            store.db.execute("UPDATE control SET status='loading'")
            store.db.execute("DELETE FROM history_term WHERE word='alpha'")
            store._ready()
            self.assertEqual(read(store, hit), [hit])
            day, = life.EVENTS_DIR.glob('*.jsonl')
            day.write_bytes(day.read_bytes().replace(b'alpha', b'omega'))
            with self.assertRaises(RuntimeError):
                read(store, hit)
            day.write_bytes(day.read_bytes().replace(b'omega', b'alpha'))
        with self.assertRaisesRegex(RuntimeError, 'history'), runtime.Store():
            self.fail('incomplete history admitted')
