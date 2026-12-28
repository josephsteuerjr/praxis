"""Store, day files, ledger and both projections; no provider or live data."""
from hashlib import sha256
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import forks_runtime as fr
import forks_selection as fs
from forks_recall import Recall
import frame_layout
import memory_life as ml
from test_coverage_vs_current import Base, ROOM, OTHER


def find(store, word, place=ROOM, mode='fts'):
    return fs.navigate(store, place, action='search', query=word, mode=mode)


def visit(store, action, hit, place=ROOM):
    return fs.navigate(store, place, action=action, address=hit['address'], version=hit['version'])


@unittest.skipUnless(os.name == 'posix', 'Store ownership requires POSIX')
class Selection(Base):
    def setUp(self):
        super().setUp()
        import group_context as gc
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=ml.MEM_DIR,
                                         GROUPS_DIR=ml.MEM_DIR/'groups', _KEY_CACHE={}))

    def test_delta_grants_and_revocation_expired_packet_after_restart(self):
        a = self._msg(1, 'Mail')
        b = self._msg(2, 'Согласовано')
        c = self._msg(3, 'трамвай')
        with fr.Store(hint_budget=1800) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(a['id'], []), (b['id'], [('outcome', a['id'])])])
            with patch.object(s.recall, 'replace', side_effect=AssertionError('full rebuild')):
                fs.extend(s, ROOM, [(c['id'], [])], follow_current=True)
            with fr.activate(s):
                edit = self._edit(2, 'Отказались')
            self.assertFalse(find(s, 'Mail'))
            with self.assertRaises(ValueError):
                fs.extend(s, ROOM, [(a['id'], [])])
        with fr.Store(hint_budget=1800) as s:
            self.assertTrue(s.revoke(ROOM, b['id']))
            fs.extend(s, ROOM, [(a['id'], []), (edit['id'], [('revision', a['id'])])])
            with fr.activate(s):
                self._edit(3, 'проезд')
        with fr.Store(hint_budget=1800) as s:
            self.assertIn('Отказались', s.hints(ROOM, 'Mail'))
            self.assertIn('проезд', s.hints(ROOM, 'проезд'))
            self.assertFalse(find(s, 'трамвай'))

    def test_broken_manual_cache_does_not_block_active_edit_or_revoke(self):
        a = self._msg(1, 'Mail')
        with fr.Store(hint_budget=1500) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(a['id'], [])], follow_current=True)
            with fr.activate(s), patch.object(s.recall, 'delete', side_effect=sqlite3.OperationalError('fault')):
                edit = self._edit(1, 'Mail заменили')
            self.assertIn(edit['text'], s.hints(ROOM, 'Mail'))
            with self.assertRaises(RuntimeError):
                find(s, 'Mail')
            self.assertTrue(s.revoke(ROOM, edit['id']))
            self.assertFalse(s.hints(ROOM, 'Mail'))
        with fr.Store(hint_budget=1500) as s:
            self.assertFalse(find(s, 'Mail'))
            self.assertFalse(s.recall.search('Mail', visibility='room:' + ROOM))

    def test_source_already_in_archive_but_not_yet_in_life(self):
        a = self._msg(1, 'Mail проект')
        b = self._msg(2, 'Ложное подтверждение')
        tram = self._msg(3, 'другой проект про трамвай')
        with fr.Store(hint_budget=1500) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(a['id'], []), (b['id'], [('outcome', a['id'])]), (tram['id'], [])])
            self.assertIn(a['id'], s.hints(ROOM, 'Mail'))
            import group_context as gc
            with fr.activate(s):
                self.assertTrue(gc.observe_message(peer_id=ROOM, message_id=2, topic_id=None,
                    timestamp=2, sender_id=42, sender_name='Николай', reply_to_message_id=None,
                    text='Нет, ошибка', edited_at=9999., revision_order=3, origin='live'))
            self.assertNotIn(a['id'], s.hints(ROOM, 'Mail'))
            self.assertFalse(find(s, 'Mail'))
            hit, = fs.navigate(s, ROOM, action='search', query='проект', mode='fts', limit=1)
            self.assertEqual(hit['address'], 'life:' + tram['id'])
            self.assertIn(tram['id'], s.hints(ROOM, 'трамвай'))

    def test_both_manual_index_holes_do_not_hide_chain_or_original(self):
        a = self._msg(1, 'Mail отправлен')
        b = self._msg(2, 'Нет, только подготовлен')
        c = self._msg(3, 'Отложили до вечера')
        self._compact([a,b,c])
        with fr.Store(hint_budget=2400) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(a['id'], []), (b['id'], [('objection', a['id'])]),
                            (c['id'], [('outcome', b['id'])])])
            hit, = find(s, 'Mail')
            self.assertEqual(hit['address'], 'life:' + a['id'])
            raw = next(ml.EVENTS_DIR.glob('*.jsonl')).read_bytes().splitlines(keepends=True)[0]
            self.assertEqual(hit['version'], sha256(raw).hexdigest())
            initial = s.hints(ROOM, 'Mail')
            for record in (a, b, c):
                self.assertIn(record['id'], initial)
                self.assertIn(record['text'], initial)
            for record in (a, b):
                self.assertTrue(s.recall.delete('life:' + record['id'], visibility='room:' + ROOM))
            self.assertFalse(find(s, 'Mail'))
            self.assertEqual(visit(s, 'open', hit)[0]['text'], a['text'])
            correction, = visit(s, 'follow', hit)
            self.assertEqual(correction['relation'], 'objection')
            self.assertEqual(correction['text'], b['text'])
            self.assertEqual(visit(s, 'follow', correction)[0]['text'], c['text'])
            self.assertEqual(initial, s.hints(ROOM, 'Mail'))
        with fr.Store(hint_budget=2400) as s:
            self.assertEqual(initial, s.hints(ROOM, 'Mail'))
            self.assertEqual(hit, find(s, 'Mail')[0])
        fr.Store.rebuild(ROOM)
        with fr.Store(hint_budget=2400) as s:
            self.assertEqual(initial, s.hints(ROOM, 'Mail'))
            self.assertEqual(hit, find(s, 'Mail')[0])

    def test_packet_loss_does_not_hide_independent_or_identical_other_place(self):
        a = self._msg(1, 'Mail')
        b = self._msg(2, 'уточнение')
        tram = self._msg(3, 'трамвай')
        other = self._msg(4, 'трамвай', chat=OTHER)
        with fr.Store(hint_budget=2400) as s:
            s.import_room(ROOM)
            s.select(OTHER, [(other['id'], [])])
            s.select(ROOM, [(a['id'], []), (b['id'], [('revision', a['id'])]), (tram['id'], [])])
            with self.assertRaises(ValueError):
                s.select(ROOM, [(other['id'], [])])
            with self.assertRaises(ValueError):
                s.select(ROOM, [(a['id'], [('reply', other['id'])])])
            hit, = find(s, 'трамвай')
            self.assertFalse(visit(s, 'open', hit, OTHER))
            self.assertNotIn(other['id'], s.hints(ROOM, 'трамвай'))
            with fr.activate(s):
                self._edit(2, 'новая редакция')
                self.assertFalse(s.hints(ROOM, 'Mail'))
                self.assertFalse(find(s, 'Mail'))
                self.assertIn(tram['id'], s.hints(ROOM, 'Mail трамвай'))
            self.assertFalse(s.revoke(ROOM, other['id']))
            self.assertTrue(s.revoke(ROOM, tram['id']))
            self.assertFalse(visit(s, 'open', hit))
        with fr.Store(hint_budget=2400) as s:
            self.assertFalse(s.hints(ROOM, 'трамвай Mail'))
            self.assertFalse(find(s, 'трамвай'))
            self.assertIn(other['id'], s.hints(OTHER, 'трамвай'))
            self.assertEqual(find(s, 'трамвай', OTHER)[0]['text'], tram['text'])

    def test_auto_counts_escaped_frame_and_only_complete_related_packets(self):
        a = self._msg(1, 'трамвай')
        b = self._msg(2, 'тюльпаны')
        c = self._msg(3, 'совсем иначе ' * 250)
        with fr.Store(hint_budget=0) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(a['id'], []), (b['id'], []), (c['id'], [('reply', b['id'])])])
            self.assertFalse(s.hints(ROOM, 'трамвай'))
            self.assertTrue(find(s, 'трамвай'))
            s.hint_count = lambda text: len(text.encode())
            s.hint_budget = 1000
            only = s.hints(ROOM, 'трамвай')
            self.assertIn(a['id'], only)
            s.hint_budget = s.hint_count(fs.FRAME_HEAD + frame_layout.quote(only))
            actual = s.hints(ROOM, 'трамвай тюльпаны')
            self.assertIn('пропуски', actual)
            self.assertEqual([json.loads(line)['text'] for line in actual.split('\n')[1:]], [a['text']])
            self.assertLessEqual(s.hint_count(fs.FRAME_HEAD + frame_layout.quote(actual)), s.hint_budget)
            s.hint_budget -= 1
            self.assertNotIn(a['id'], s.hints(ROOM, 'трамвай'))
            s.hint_budget = 1
            self.assertFalse(s.hints(ROOM, 'трамвай'))

    def test_lexical_and_vector_follow_current_without_reencoding_the_room(self):
        a = self._msg(1, 'Mail отложили')
        b = self._msg(2, 'трамвай')
        calls = []
        def encode(inputs):
            calls.extend(inputs)
            return [[1,0] if 'Mail' in t or t == 'letter' else [0,1] for t in inputs]
        path = self.tmp / 'manual.sqlite'
        with Recall(path, encode=encode, model='synthetic.v1') as r, fr.Store(recall=r, hint_budget=1500) as s:
            s.import_room(ROOM)
            with self.assertRaises(ValueError):
                s.select(ROOM, [(a['id'], []), (b['id'], [('reply', a['id'])])], follow_current=True)
            s.select(ROOM, [(a['id'], []), (b['id'], [])], follow_current=True)
            old, = find(s, 'Mail')
            self.assertEqual(find(s, 'letter', mode='vector')[0]['address'], old['address'])
            self.assertEqual(visit(s, 'similar', old)[0]['text'], b['text'])
            calls.clear()
            with patch.object(r, 'encode', side_effect=LookupError('untrusted text')) as failed:
                with fr.activate(s):
                    edit = self._edit(1, 'Mail отправили')
                failed.assert_not_called()
                with self.assertRaisesRegex(RuntimeError, '^LookupError$'):
                    find(s, 'letter', mode='vector')
                failed.assert_called_once_with([edit['text']])
                self.assertEqual(s.check()['status'], 'ready')
            now, = find(s, 'Mail')
            self.assertFalse(visit(s, 'open', old))
            self.assertEqual(now['text'], edit['text'])
            self.assertIn(edit['text'], s.hints(ROOM, 'Mail'))
            self.assertNotIn(a['text'], s.hints(ROOM, 'Mail'))
            self.assertFalse(calls, 'edit, FTS, open and hints must not run inference')
            self.assertEqual(visit(s, 'similar', now)[0]['text'], b['text'])
            self.assertEqual(calls, [edit['text']])
        with Recall(path, encode=encode, model='synthetic.v1') as r, fr.Store(recall=r, hint_budget=1500) as s:
            self.assertEqual(calls, [edit['text']])
            self.assertEqual(find(s, 'letter', mode='hybrid')[0]['version'], now['version'])
            self.assertEqual(calls, [edit['text'], 'letter'])
            with fr.activate(s):
                self._delete(1, ts=13000.)
            self.assertFalse(s.hints(ROOM, 'Mail'))
            self.assertFalse(find(s, 'Mail'))
            self.assertTrue(s.revoke(ROOM, a['id']))
            self.assertFalse(s.revoke(ROOM, a['id']))

    def test_unavailable_model_cannot_strand_tracked_edit_or_recovery(self):
        import forks_history as history
        import forks_recall as recall
        a = self._msg(1, 'старое')
        b = self._msg(2, 'исходное')
        self.enterContext(patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR='/synthetic'))
        load = self.enterContext(patch.object(recall, 'LocalMiniLM', side_effect=LookupError('private path')))
        with fr.Store(hint_budget=1500) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(a['id'], [])], follow_current=True)
            s.extend(ROOM, [(b['id'], [])], follow_current=True)
            with fr.activate(s):
                edit = self._edit(1, 'свежее')
                self.assertEqual(s.check()['status'], 'ready')
                self.assertEqual(find(s, 'свежее')[0]['text'], edit['text'])
                self.assertFalse(find(s, 'старое'))
                self.assertIn(edit['id'], s.hints(ROOM, 'свежее'))
                load.assert_not_called()
                with self.assertRaisesRegex(RuntimeError, '^LookupError$'):
                    find(s, 'свежее', mode='vector')
                self.assertEqual(load.call_count, 1)
                self.assertTrue(find(s, 'свежее'))
                self.assertEqual(history.navigate(s, ROOM, action='search', query='свежее')['results'][0]['text'],
                                 edit['text'])
                self._msg(3, 'после')
                with patch.object(s, '_finish_append', side_effect=OSError('after fsync')), self.assertRaises(OSError):
                    self._edit(2, 'восстановлено')
                self.assertEqual(s._control()['status'], 'append')
        with fr.Store() as s, fr.activate(s):
            self.assertEqual(s.check()['status'], 'ready')
            recovered, = find(s, 'восстановлено')
            self.assertFalse(find(s, 'исходное'))
            self.assertTrue(history.navigate(s, ROOM, action='search', query='после')['results'])
            self.assertEqual(load.call_count, 1)
            calls = []
            def encode(texts):
                calls.extend(texts)
                return [[1, 0] if text == 'letter' or 'свежее' in text else [0, 1] for text in texts]
            load.side_effect = None
            load.return_value = encode
            self.assertEqual(find(s, 'letter', mode='vector')[0]['text'], edit['text'])
            self.assertCountEqual(calls, [edit['text'], recovered['text'], 'letter'])
            self.assertEqual(load.call_count, 2)

    def test_blocked_room_encoder_allows_edit_and_cannot_publish_to_reused_id(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from types import SimpleNamespace
        import forks_navigation
        a = self._msg(1, 'старое')
        b = self._msg(2, 'постороннее', chat=OTHER)
        started, release = Event(), Event()
        calls = []
        def encode(texts):
            self.assertFalse(s.lock.depth or s.db.in_transaction or r.db.in_transaction)
            calls.extend(texts)
            if a['text'] in texts:
                started.set()
                if not release.wait(5):
                    raise RuntimeError('encoder timed out')
            return [[1, 0] if text == a['text'] else [0, 1] for text in texts]
        ctx = SimpleNamespace(chat_id=ROOM, unattended_mail=False)
        with Recall(encode=encode, model='synthetic') as r, fr.Store(recall=r) as s:
            s.import_room(ROOM)
            s.select(OTHER, [(b['id'], [])])
            s.select(ROOM, [(a['id'], [])], follow_current=True)
            before = r.db.execute('SELECT id FROM recall_episode WHERE visibility=?', ('room:' + ROOM,)).fetchone()[0]
            with fr.activate(s), ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(forks_navigation.navigate, ctx, None, ordinary_group=True, owner='',
                                      corpus='room', action='search', mode='vector', query='current',
                                      address='', version='', limit=1, offset=0)
                try:
                    self.assertTrue(started.wait(3))
                    edit = self._edit(1, 'свежее')
                    self.assertEqual(find(s, 'свежее')[0]['text'], edit['text'])
                    self.assertEqual(before, r.db.execute('SELECT id FROM recall_episode WHERE address=?',
                                                          ('life:' + edit['id'],)).fetchone()[0])
                finally:
                    release.set()
                page = pending.result(timeout=5)
                self.assertTrue(page['ok'], page)
                self.assertFalse(page['results'])
                self.assertEqual(calls, [a['text'], 'current'])
                hit, = find(s, 'current', mode='vector')
                self.assertEqual((hit['text'], hit['cosine']), (edit['text'], 1.))
                self.assertEqual(calls, [a['text'], 'current', edit['text'], 'current'])

    def test_one_change_and_first_hints_only_read_touched_sources(self):
        items = [self._msg(mid, f'другая общая {mid}') for mid in range(1, 121)]
        with fr.Store(hint_budget=1500) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(row['id'], []) for row in items], follow_current=True)
            with patch.object(fs, '_original', wraps=fs._original) as reopen, fr.activate(s):
                edit = self._edit(1, 'новая договорённость')
                self.assertIn(edit['id'], s.hints(ROOM, 'договорённость'))
                self.assertEqual(find(s, 'договорённость')[0]['text'], edit['text'])
                self.assertTrue(s.revoke(ROOM, items[1]['id']))
                self.assertEqual({call.args[2] for call in reopen.call_args_list}, {edit['id']})
                self.assertIn('общая', s.hints(ROOM, 'общая'))
                self.assertLessEqual(reopen.call_count, 19)
            self.assertEqual(s.db.execute('SELECT count(*) FROM selection_item').fetchone()[0], 119)

    def test_oversized_connected_component_cannot_force_unbounded_frame_reads(self):
        records = [self._msg(i, 'тюльпаны') for i in range(1, 33)]
        tram = self._msg(35, 'тюльпаны в трамвае')
        with fr.Store(hint_budget=1200) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(record['id'], [('reply', records[index-1]['id'])])
                            for index, record in enumerate(records)] + [(tram['id'], [])])
            with patch.object(fs, '_original', wraps=fs._original) as reopen:
                result = s.hints(ROOM, 'тюльпаны')
            self.assertIn(tram['id'], result)
            self.assertNotIn(records[0]['id'], result)
            self.assertEqual([c.args[2] for c in reopen.call_args_list], [tram['id']])

    def test_canonical_publication_survives_sql_rollback_and_torn_tail_refused(self):
        a = self._msg(1, 'условие')
        with fr.Store(hint_budget=1500) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(a['id'], [])])
            generation = s.generation(ROOM)
            with patch.object(s, '_bump', side_effect=OSError('synthetic')):
                with self.assertRaises(OSError):
                    s.revoke(ROOM, a['id'])
            with self.assertRaises(RuntimeError):
                s.hints(ROOM, 'условие')
        with fr.Store(hint_budget=1500) as s:
            self.assertGreater(s.generation(ROOM), generation)
            self.assertFalse(s.hints(ROOM, 'условие'))
            self.assertFalse(find(s, 'условие'))
            with fs._ledger(s).open('ab') as out:
                out.write(b'[')
        with self.assertRaises(ValueError), fr.Store():
            self.fail('torn ledger accepted')

    def test_source_changed_under_same_locator_does_not_open(self):
        item = self._msg(1, 'coffee')
        day, = ml.EVENTS_DIR.glob('*.jsonl')
        with fr.Store(hint_budget=1500) as s:
            s.import_room(ROOM)
            s.select(ROOM, [(item['id'], [])])
            hit, = find(s, 'coffee')
            day.write_bytes(day.read_bytes().replace(b'coffee', b'change'))
            with self.assertRaises(RuntimeError):
                visit(s, 'open', hit)
            with self.assertRaises(RuntimeError):
                s.hints(ROOM, 'coffee')


if __name__ == '__main__':
    unittest.main()
