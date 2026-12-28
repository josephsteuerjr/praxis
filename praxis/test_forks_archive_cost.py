"""Cold archive admission vs the incremental writer. Synthetic, single process."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import forks_archive as archive
import forks_archive_map as maps
import forks_events as events
import group_context as gc
from bench_forks import _archive


PEER = '-100889'


def message(mid, topic=7, **changes):
    row = json.loads(_archive(gc, PEER, mid, 1700000000 + mid, f'слово {mid}', topic=topic))
    row.pop('life_source')
    return dict(row, **changes)


class ArchiveCost(unittest.TestCase):
    def test_deletion_checks_do_not_rescan_peer_for_each_key(self):
        import forks_dated
        def measure(n):
            db, _ = self.ingest([], False)
            db.executemany('INSERT INTO archive_receipt(peer,offset,mid,body,revision,pending) '
                           'VALUES(?,?,?,?,1,0)',
                           ((PEER,i,i,'{"kind":"deletion"}') for i in range(1,n+1)))
            ticks = 0
            def tick():
                nonlocal ticks
                ticks += 1
                return 0
            db.set_progress_handler(tick,100)
            try:
                forks_dated.check_deletions(db, recovering=True)
            finally:
                db.set_progress_handler(None,0)
            return ticks
        small, large = measure(200), measure(2000)
        print('Deletion check ticks (200, 2000):', small, large)
        self.assertLess(large,20*small,(small,large))

    def ingest(self, rows, initial):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        events.init(db)
        archive.init(db)
        offset = 0
        for row in rows:
            raw = (json.dumps(row, ensure_ascii=False) + '\n').encode()
            archive._put(db, PEER, offset, raw, row, initial=initial)
            offset += len(raw)
        if initial:
            maps.seed(db, PEER)
        return db, offset

    def check_equal(self, a, b):
        for table in ('archive_receipt', 'gc_proof', 'gc_slot', 'gc_room', 'gc_topic', 'gc_person',
                      'gc_pair', 'gc_preview', 'gc_multi', 'gc_count', 'gc_deleted'):
            self.assertCountEqual([tuple(r) for r in a.execute('SELECT * FROM ' + table)],
                                  [tuple(r) for r in b.execute('SELECT * FROM ' + table)], table)
        # gc_state.id is local to its own index. Compare consumer-visible values.
        for query in ('SELECT peer,mid,topic,stamp,pos,live,safe,body FROM gc_state',
                      'SELECT t.peer,t.tag,t.mid,t.stamp,s.body FROM gc_tail t JOIN gc_state s ON s.id=t.id'):
            self.assertCountEqual([tuple(r) for r in a.execute(query)], [tuple(r) for r in b.execute(query)])
        def views(db):
            return (maps.search(db, PEER, 'слов', ['слов'], None, 50, (), False),
                    maps.previews(db, PEER, set(), set(), ()),
                    maps.context(db, PEER, 7, {7, 8}, False, 8))
        self.assertEqual(views(a), views(b))

    @patch.object(gc, 'MAX_READ_RECORDS', 12)
    def test_cold_final_window_then_hot_eviction(self):
        gone = dict(message(9), kind='deletion', schema=gc.SCHEMA_DELETION,
                    deleted_at=gc._iso(12), original_known=True)
        rows = [gone, message(1, edited_at=gc._iso(91)), message(2, 8),
                *(message(i) for i in range(20, 60)),
                message(9), message(1), message(2), message(3, sender_id=None),
                message(3, sender_id=5, edited_at=gc._iso(30)), message(4, 8),
                message(4, 7), message(5, None), message(7), message(8, 8),
                dict(gone, message_id=8, topic_id=8),
                dict(peer_id=PEER, topic_id=13, schema=gc.SCHEMA_TOPIC, kind='topic',
                     title='Тема', timestamp=gc._iso(33))]
        reference, end = self.ingest(rows, False)
        with patch.object(maps, '_evict', side_effect=AssertionError('intermediate eviction')), \
             patch.object(maps, '_elect', wraps=maps._elect) as elect:
            seeded, offset = self.ingest(rows, True)
            self.assertEqual(elect.call_count, 8)
        self.assertEqual(offset, end)
        self.check_equal(reference, seeded)
        for row in (message(5, None, edited_at=gc._iso(55)), message(15), message(4, 9), message(3)):
            raw = (json.dumps(row) + '\n').encode()
            for db in (reference, seeded):
                archive._put(db, PEER, offset, raw, row)
            self.check_equal(reference, seeded)
            offset += len(raw)

    @patch.object(gc, 'MAX_READ_RECORDS', 3)
    def test_startup_seeds_once_and_rolls_back_failure(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(gc, 'GROUPS_DIR', root))
        path = gc.archive_path(PEER)
        path.parent.mkdir(parents=True)
        rows = [message(i) for i in range(1, 8)]
        path.write_bytes(b''.join((json.dumps(r, ensure_ascii=False) + '\n').encode() for r in rows[:-1]))
        db, _ = self.ingest([], False)
        db.execute('CREATE TABLE control(status)')
        store = Mock(db=db, root=root)
        store.transaction.return_value = db
        with patch.object(maps, '_elect', side_effect=ValueError('interrupted')):
            with self.assertRaisesRegex(ValueError, 'interrupted'):
                archive.startup(store)
        for table in ('archive_receipt', 'gc_slot', 'gc_proof', 'gc_room', 'archive_head'):
            self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)
        with patch.object(maps, 'seed', wraps=maps.seed) as seed:
            archive.startup(store)
            archive.startup(store)
            with path.open('ab') as f:
                f.write((json.dumps(rows[-1], ensure_ascii=False) + '\n').encode())
            archive.startup(store)
            seed.assert_called_once_with(db, PEER)
        self.check_equal(db, self.ingest(rows, False)[0])
