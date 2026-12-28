"""Synthetic local semantic queue and the real POSIX Life/worker seam."""
import os
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

import forks_history as history
import forks_runtime as runtime
import forks_semantic as semantic
import memory_life as life
from test_coverage_vs_current import Base, ROOM, OTHER


class Fake:
    model = 'offline.test.v1'

    def __init__(self):
        self.inputs = []

    def __call__(self, texts):
        self.inputs.extend(texts)
        return [[1., 0.] if 'tram' in t or 'трамвай' in t else [0., 1.] for t in texts]


class Queue(unittest.TestCase):
    def test_trigger_rollback_repair_and_indexed_one_row_delta(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        history.init(db)
        semantic.init(db)
        put = 'INSERT INTO history_item(eid,place,chat,version) VALUES(?,?,?,?)'
        db.execute(put, ('abort', 'r', 'r', 'v'))
        db.rollback()
        self.assertFalse(db.execute('SELECT 1 FROM semantic_item').fetchall())
        db.executemany(put, ((str(i), 'r', 'r', str(i)) for i in range(2048)))
        db.execute('INSERT INTO semantic_space VALUES(1,?,2)', (Fake.model,))
        db.execute('UPDATE semantic_item SET vector=?', (semantic._unit([1, 0]),))
        db.execute('ANALYZE')
        steps = []
        db.set_progress_handler(lambda: steps.append(1), 1)
        db.execute('DELETE FROM history_item WHERE seq=1')
        db.execute(put, ('new', 'r', 'r', 'v'))
        self.assertEqual(db.execute('SELECT seq FROM semantic_item INDEXED BY semantic_queue '
                                    'WHERE vector IS NULL ORDER BY seq LIMIT 1').fetchone(), (2049,))
        db.set_progress_handler(None, 0)
        self.assertLess(len(steps), 1000)
        db.execute('DELETE FROM semantic_item WHERE seq=2')
        self.assertEqual(db.execute('SELECT ready FROM semantic_count').fetchone(), (2046,))
        db.execute('DELETE FROM semantic_count')
        db.execute('UPDATE semantic_item SET vector=? WHERE seq=3', (b'damaged',))
        semantic.restore(db)
        self.assertEqual(db.execute('SELECT ready FROM semantic_count').fetchone(), (2045,))
        self.assertEqual(db.execute('SELECT count(*) FROM semantic_item WHERE vector IS NULL').fetchone(), (3,))

    def test_cosine_pages(self):
        values = [semantic._unit(x).tobytes() for x in [[3, 4], [0, 1], [-2, 0]]]
        a, b, c = semantic._scores([(1, 'v', v) for v in values], semantic._unit([1, 0]))
        self.assertAlmostEqual(a, .6)
        self.assertEqual((b, c), (0., -1.))


@unittest.skipUnless(os.name == 'posix', 'Store ownership requires POSIX')
class Search(Base):
    def setUp(self):
        super().setUp()
        import group_context as gc
        import archive_repair
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))
        self.enterContext(patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR=''))
        self.enc = Fake()

    def test_full_cold_history_delta_restart_and_disabled(self):
        cold = self._msg(1, 'трамвай')
        self._compact([cold])
        other = self._msg(2, 'трамвай', chat=OTHER)
        hot = self._msg(3, 'цветы')
        with runtime.Store() as s:
            s.import_room(ROOM)
            self.assertFalse(semantic.status(s, ROOM)['configured'])
            semantic.start(s)
            self.assertIsNone(getattr(s, '_semantic_worker', None))
            with self.assertRaises(RuntimeError):
                semantic.search(s, ROOM, query='tram')
            with (patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR='/synthetic'),
                  patch.object(semantic, 'LocalMiniLM', side_effect=ImportError('private path')),
                  self.assertRaisesRegex(RuntimeError, '^ImportError$')):
                semantic.search(s, ROOM, query='tram')
            s._semantic_encoder = self.enc
            info = semantic.drain(s, ROOM, batch=1)
            self.assertEqual((info['total'], info['ready'], info['pending']), (2, 1, 1))
            self.assertTrue(semantic.search(s, ROOM, query='tram')['partial'])
            self.assertEqual(semantic.drain(s, ROOM)['encoded'], 1)
            self.assertEqual(semantic.status(s, OTHER)['pending'], 1)
            self.assertEqual(semantic.drain(s, OTHER)['encoded'], 1)
            result = semantic.search(s, ROOM, query='tram')
            self.assertFalse(result['partial'])
            self.assertNotIn(other['id'], str(result))
            first, second = result['rows']
            self.assertEqual(first['text'], cold['text'])
            self.assertTrue(first['covered'])
            self.assertEqual(second['text'], hot['text'])
            self.assertGreater(first['cosine'], second['cosine'])
            seed = dict(address=first['address'], version=first['version'])
            self.assertEqual(semantic.search(s, ROOM, **seed)['rows'], [second])
            self.assertFalse(semantic.search(s, OTHER, **seed)['rows'])
            self.enc.inputs.clear()
            with runtime.activate(s):
                edited = self._edit(1, 'пересадка')
            self.assertFalse(self.enc.inputs)
            self.assertTrue(semantic.search(s, ROOM, **seed)['seed_unavailable'])
            self.assertEqual(semantic.drain(s, ROOM)['encoded'], 1)
            self.assertEqual(self.enc.inputs, [edited['text']])
            with runtime.activate(s):
                self._delete(3)
            self.assertEqual(semantic.status(s, ROOM)['ready'], 1)
        with runtime.Store() as s:
            s._semantic_encoder = self.enc
            self.assertEqual(semantic.drain(s, ROOM)['encoded'], 0)
            self.assertEqual(semantic.search(s, ROOM, query='tram')['rows'][0]['text'], edited['text'])
            self.assertEqual(semantic.status(s, OTHER)['ready'], 1)

    def test_narrowed_wake_counts_and_ranks_only_its_own_origin(self):
        import telegram_routes as routes
        alias = ROOM + '__topic__49'
        sibling = self._msg(60, 'трамвай', chat=alias)
        root = self._msg(61, 'прочее')
        life.bind_place(ROOM, [alias])
        with runtime.Store() as s:
            s.import_room(ROOM)
            s._semantic_encoder = self.enc
            self.assertEqual(semantic.drain(s, ROOM)['published'], 2)
            seed = semantic.search(s, ROOM, query='tram')['rows'][0]
            self.assertEqual(seed['text'], sibling['text'])
            routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
            cut = semantic.search(s, ROOM, query='tram', limit=1)
            self.assertEqual((cut['total'], cut['ready']), (1, 1))
            self.assertEqual(cut['rows'][0]['text'], root['text'])
            self.assertEqual(semantic.search(s, alias, query='tram')['rows'], [seed])
            self.assertFalse(semantic.search(s, ROOM, address=seed['address'], version=seed['version'])['rows'])

    def test_archive_ahead_of_life_retires_the_vector_before_display(self):
        import group_context as gc
        self._msg(11, 'прошлое')
        with runtime.Store() as s:
            s.import_room(ROOM)
            s._semantic_encoder = self.enc
            semantic.drain(s, ROOM)
            with runtime.activate(s):
                self.assertTrue(gc.observe_message(peer_id=ROOM, message_id=11, topic_id=None,
                    timestamp=11, sender_id=42, sender_name='Николай', reply_to_message_id=None,
                    text='пересмотрено', edited_at=9999., revision_order=3, origin='live'))
                cut = semantic.search(s, ROOM, query='old')
                self.assertFalse(cut['rows'])
                self.assertTrue(cut['partial'])
                self.assertEqual(semantic.drain(s, ROOM)['published'], 1)
                hit, = semantic.search(s, ROOM, query='new')['rows']
                self.assertIn('пересмотрено', hit['text'])

    def test_encoding_rollback_and_stale_publication(self):
        self._msg(1, 'первая')
        with runtime.Store() as s:
            s.import_room(ROOM)
            with runtime.activate(s):
                def unavailable(texts):
                    raise LookupError(texts[0])
                unavailable.model = Fake.model
                with self.assertRaisesRegex(RuntimeError, '^LookupError$'):
                    semantic.drain(s, ROOM, encode=unavailable)

                def bad(texts):
                    return [[float('nan'), 1.]]
                bad.model = Fake.model
                with self.assertRaises(ValueError):
                    semantic.drain(s, ROOM, encode=bad)
                self.assertEqual(semantic.status(s, ROOM)['pending'], 1)

                def racing(texts):
                    self.assertEqual(s.lock.depth, 0)
                    self.assertFalse(s.db.in_transaction)
                    self._edit(1, 'нынешняя')
                    return self.enc(texts)
                racing.model = Fake.model
                progress = semantic.drain(s, ROOM, encode=racing)
                self.assertEqual((progress['encoded'], progress['published'], progress['pending']), (1, 0, 1))
                semantic.drain(s, ROOM, encode=self.enc)
                alt = Fake()
                alt.model = 'wrong.model'
                with self.assertRaises(ValueError):
                    semantic.search(s, ROOM, query='tram', encode=alt)
                hit, = semantic.search(s, ROOM, query='tram', encode=self.enc)['rows']
                self.assertIn('нынешняя', hit['text'])

    def test_reopen_seed_and_hits_after_ranking(self):
        self._msg(1, 'трамвай')
        self._msg(2, 'цветы')
        with runtime.Store() as s:
            s.import_room(ROOM)
            s._semantic_encoder = self.enc
            semantic.drain(s, ROOM)
            seed = semantic.search(s, ROOM, query='tram')['rows'][0]
            score = semantic._scores

            def withdraw(rows, query):
                self.assertEqual(s.lock.depth, 0)
                self._delete(1)
                return score(rows, query)
            with runtime.activate(s), patch.object(semantic, '_scores', withdraw):
                result = semantic.search(s, ROOM, address=seed['address'], version=seed['version'])
            self.assertTrue(result['gaps'])
            self.assertFalse(result['rows'])
            day, = life.EVENTS_DIR.glob('*.jsonl')
            day.write_bytes(day.read_bytes().replace('цветы'.encode(), 'цвета'.encode()))
            with self.assertRaises(RuntimeError):
                semantic.search(s, ROOM, query='tram')

    def test_worker_allows_edit_while_encoding_and_joins_on_close(self):
        import forks_service as service
        import forks_recall as recall
        self._msg(1, 'прошлое')
        blocked, release = threading.Event(), threading.Event()

        def paused(texts):
            if not blocked.is_set():
                blocked.set()
                if not release.wait(5):
                    raise RuntimeError('test encoder timed out')
            return self.enc(texts)
        paused.model = Fake.model
        service.maintain('enable')
        with (patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR='/synthetic'),
              patch.object(recall, 'LocalMiniLM', return_value=paused),
              patch.object(semantic, 'LocalMiniLM', return_value=paused), service.runner() as s):
            worker = s._semantic_worker
            try:
                self.assertTrue(blocked.wait(3))
                current = self._edit(1, 'настоящее')
                self.assertTrue(semantic.status(s, ROOM)['running'])
            finally:
                release.set()
            until = time.monotonic() + 4
            while semantic.status(s, ROOM)['pending'] and time.monotonic() < until:
                time.sleep(.01)
            self.assertFalse(semantic.status(s, ROOM)['partial'])
            hit, = semantic.search(s, ROOM, query='present')['rows']
            self.assertEqual(hit['text'], current['text'])
        self.assertFalse(worker.is_alive())
