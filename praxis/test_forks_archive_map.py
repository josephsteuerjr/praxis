"""Synthetic parity and hot-path tests of the incremental group map."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import forks_archive as archive
import forks_archive_map as maps
import forks_runtime as runtime
import group_context as gc


PEER = '-100888'


def say(mid, topic, text, *, ts=None, sender=11, **kwargs):
    return gc.observe_message(peer_id=PEER, topic_id=topic, message_id=mid, timestamp=ts or mid,
                              sender_id=sender, sender_name='Кит ' + str(sender), text=text,
                              reply_to_message_id=kwargs.pop('reply', None), **kwargs)


def bundle(query='', members=frozenset({None, 3})):
    return gc.orientation_bundle(PEER, current_topic=None, current_members=members,
                                 cross_topics='map', confirmed_forum=True, query=query, artifacts={3})


class Map(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        mem = base / 'memory'
        self.enterContext(patch.multiple(gc, BASE=base, MEM_DIR=mem, GROUPS_DIR=mem / 'groups',
                                         STATE_DIR=mem / '.state' / 'group_context', _KEY_CACHE={},
                                         _MAP_SIGNATURES={}))
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE ev(peer TEXT,mid INTEGER,body TEXT)')
        archive.init(self.db)
        self.offset = 0

    def ingest(self):
        with gc.archive_path(PEER).open('rb') as f:
            f.seek(self.offset)
            for raw in f:
                archive._put(self.db, PEER, self.offset, raw, json.loads(raw))
                self.offset += len(raw)

    def test_election_expiry_and_rendering_parity(self):
        self.enterContext(patch.object(gc, 'MAX_READ_RECORDS', 11))
        operations = [
            lambda: say(3, None, 'General'),
            lambda: say(5, 3, 'reply', reply=3),
            lambda: gc.record_topic(PEER, 7, 'Реальное имя', timestamp=2),
            lambda: say(8, 7, 'Ёлка в окне', topic_title='topic #7'),
            lambda: say(6, 7, 'раньше', sender=None),
            lambda: say(8, 7, 'Ёлка новая', edited_at=13, revision_order=9, sender=2),
            lambda: say(8, 7, 'старшая', edited_at=13, revision_order=8),
            lambda: say(10, 7, 'потом'),
            lambda: gc.observe_deletion(peer_id=PEER, message_id=10, timestamp=14),
            lambda: gc.observe_deletion(peer_id=PEER, message_id=99, timestamp=15),
            lambda: say(99, 3, 'поздняя вставка'),
            lambda: say(12, 12, 'Грибы для кота', reply=7),
            lambda: say(12, None, 'другой маршрут'),
            lambda: say(13, 3, 'Слова', reply=7),
            lambda: say(14, 7, 'грибы', media='[photo]'),
            lambda: say(15, 3, 'Грибы и хлеб', reply=7),
            lambda: say(8, 7, 'запоздалый оригинал', origin='backfill'),
            lambda: say(16, 12, 'дом'),
            lambda: say(17, 7, 'ёлка'),
            lambda: say(10, 7, 'потом из архива', origin='backfill'),
            lambda: say(18, 7, 'финиш'),
        ]
        for i, write in enumerate(operations):
            with self.subTest(step=i):
                self.assertTrue(write())
                self.ingest()
                # Legacy iter_records binds its default at import time; force
                # the same small window also for the branch-only reader.
                records = gc.iter_records
                def window(peer, **kw):
                    kw.setdefault('max_records', gc.MAX_READ_RECORDS)
                    return records(peer, **kw)
                def views():
                    return [gc.projection(PEER), gc.topics(PEER), gc.topic_title(PEER, 7),
                            gc.archived_message_count(PEER), gc.branch_containers(PEER),
                            gc.search(PEER, 'ри елка КИТ'), gc.search(PEER, 'окне', topic_id=7),
                            bundle(), bundle('ри елка'), bundle('вставка', frozenset({None})),
                            gc.context_rows(PEER, topic_id=7, limit=3),
                            gc.context_rows(PEER, topic_id=7, whole_room=True, limit=4),
                            gc.context_rows(PEER, topic_id=None, members={None, 3, 12}, limit=3)]
                with patch.object(gc, 'iter_records', window):
                    expected = views()
                from contextlib import nullcontext
                with patch.object(gc, '_map_reader', lambda _: nullcontext(self.db)), \
                     patch.object(gc, '_iter_lines', side_effect=AssertionError('archive replay')):
                    for view, (actual, reference) in enumerate(zip(views(), expected)):
                        self.assertEqual(actual, reference, (i, view))

    def test_delta_cost_not_proportional_to_receipts(self):
        self.enterContext(patch.object(gc, 'MAX_READ_RECORDS', 800))
        say(1, 7, 'old')
        row = next(gc.iter_records(PEER))
        def append(mid, topic, text, **kwargs):
            record = dict(row, message_id=mid, topic_id=topic, text=text, **kwargs)
            raw = (json.dumps(record) + '\n').encode()
            archive._put(self.db, PEER, self.offset, raw, record)
            self.offset += len(raw)
        def measure(order):
            steps = []
            self.db.set_progress_handler(lambda: steps.append(1), 10)
            try:
                append(1, 7, 'придумка', edited_at=gc._iso(order))
                self.assertEqual(maps.count(self.db, PEER, 'edits'), order)
                self.assertEqual(len(maps.search(self.db, PEER, 'думк', ('думк',), 7, 2, (), True)), 1)
                self.assertEqual(len(maps.previews(self.db, PEER, {None}, set(), ())[0]), 2)
                self.assertEqual(set(maps.context(self.db, PEER, 7, None, False, 3)[0]), {1, 7})
                maps.topics(self.db, PEER, 2)
                maps.title(self.db, PEER, '7')
            finally:
                self.db.set_progress_handler(None, 0)
            return len(steps)
        self.ingest()
        for i in range(2, 12):
            append(i, 9, 'other')
        baseline = measure(1)
        for i in range(12, 750):
            append(i, 9, 'other')
        self.assertLess(measure(2), baseline*2)

    def test_deleted_suffix_order_statistics(self):
        tree = maps._Deleted(self.db, PEER, '7')
        stamps = {i: str((37*i) % 257).zfill(3) for i in range(1, 513)}
        for mid, stamp in stamps.items():
            tree.change(stamp, mid, 513-mid)
        for i in range(1, 514, 13):
            if i in stamps:
                tree.change(stamps.pop(i), i, None)
            query = str((i*99) % 257).zfill(3)
            expected = sorted([513-mid, mid, 0] for mid, s in stamps.items() if (s, mid) > (query, i))
            self.assertEqual(tree.newer(query, i), (len(expected), expected[:3]))
        for mid, stamp in stamps.items():
            tree.change(stamp, mid, None)
        self.assertEqual(tree.newer('', 0), (0, []))
        self.assertEqual(self.db.execute('SELECT count(*) FROM gc_deleted').fetchone()[0], 0)

    @unittest.skipUnless(sys.platform == 'linux', 'Store ownership requires Linux')
    def test_real_gate_restart_export_and_stale_file(self):
        import memory_life as life
        root = gc.MEM_DIR / 'life'
        self.enterContext(patch.multiple(life, BASE=gc.BASE, MEM_DIR=gc.MEM_DIR, LIFE_DIR=root,
                                         EVENTS_DIR=root / 'events', COMPACTS_DIR=root / 'compacts',
                                         STATE_DIR=gc.MEM_DIR / '.state' / 'life'))
        import telegram_routes
        self.enterContext(patch.object(telegram_routes, 'DIR', gc.STATE_DIR))
        say(1, None, 'основа')
        say(2, 7, 'первый приказ', topic_title='Новости')
        with runtime.Store() as store:
            store.import_room(PEER)
            with runtime.activate(store), patch.object(gc, '_iter_lines', side_effect=AssertionError('scan')):
                self.assertEqual(gc.topic_title(PEER, 7), 'Новости')
                self.assertIn('первый приказ', bundle())
                self.assertTrue(say(2, 7, 'второй приказ', edited_at=9))
                self.assertEqual(gc.search(PEER, 'первый'), [])
                self.assertIn('второй приказ', bundle('приказ'))
                self.assertFalse(gc.projection_path(PEER).exists())
                expected = gc.rebuild_projection(PEER)
                self.assertEqual(expected['revision_count'], 1)
                self.assertEqual(json.loads(gc.projection_path(PEER).read_text(encoding='utf-8')), expected)
        with runtime.Store() as store, runtime.activate(store):
            self.assertEqual(gc.projection(PEER), expected)
            self.assertTrue(gc.observe_deletion(peer_id=PEER, message_id=2, timestamp=15))
            self.assertNotIn('приказ', bundle())
            with gc.archive_path(PEER).open('ab') as f:
                f.write(b'{')
            with self.assertRaises(RuntimeError):
                gc.topic_title(PEER, 7)
