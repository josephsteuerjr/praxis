"""Regression probes for partial restores, ancillary indexes and post-intent recovery."""
import os
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading
import unittest
from unittest.mock import patch

import forks_runtime as fr
import memory_life as ml
from test_coverage_vs_current import Base, ROOM
from test_forks_runtime import view


@unittest.skipUnless(os.name == 'posix', 'POSIX gate')
class Admission(Base):
    def test_unicode_separator_is_not_a_second_jsonl_record(self):
        import json
        import memory_provenance as proof
        old = self._msg(1, 'one\u2028two\u0085three\u2029four')
        day, = ml.EVENTS_DIR.glob('*.jsonl')
        raw = (json.dumps(old, ensure_ascii=False) + '\n').encode()
        day.write_bytes(raw)
        prev = proof._event_file_index(day)
        self.assertEqual(prev[1][old['id']],old)
        new = self._msg(2,'five')
        self.assertEqual(set(proof._event_file_index(day,previous=prev)[1]),{old['id'],new['id']})
        with fr.Store() as store:
            store.import_room(ROOM)
            self.assertEqual(view(store)['hot'][0]['line'],old['text'])
        with fr.Store() as store:
            self.assertEqual(len(view(store)['hot']),2)

    def test_incomplete_dump_without_event_table(self):
        self._msg(1, 'original')
        with fr.Store() as store:
            store.import_room(ROOM)
            store.db.execute('DROP TABLE ev')
        with self.assertRaises((RuntimeError, sqlite3.Error)), fr.Store():
            self.fail('partial dump admitted')

    def test_incomplete_dump_without_locator_row(self):
        self._msg(1, 'original')
        with fr.Store() as store:
            store.import_room(ROOM)
            store.db.execute("UPDATE control SET status='loading'")
            store.db.execute('DELETE FROM locator')
            store._ready()
        with self.assertRaisesRegex(RuntimeError, 'locator'), fr.Store():
            self.fail('incomplete restore admitted')

    def test_unrepresented_room_with_cursor_only(self):
        self._msg(1, 'sole copy')
        for day in ml.EVENTS_DIR.glob('*.jsonl'):
            day.unlink()
        with fr.Store() as store, self.assertRaisesRegex(ValueError, 'unreconciled'):
            store.import_room('-1')

    def test_absorbed_cursor_is_not_a_rebuild_request(self):
        alias = ROOM + '__topic__42'
        self._msg(1, 'old', chat=alias)
        ml.bind_place(ROOM, [alias])
        with fr.Store() as store:
            store.import_room('-1')
            with fr.activate(store), patch.object(ml, '_rebuild_state_locked', side_effect=AssertionError):
                row = self._edit(1, 'new', chat=alias)
                self.assertEqual([r['id'] for r in ml.hot_records(ROOM, 1)], [row['id']])

    def test_empty_created_day_and_full_write_lost_ack(self):
        def touch(path, raw):
            path.touch()
            raise OSError('failed after create')
        original = ml._write_day
        def written(path, raw):
            original(path, raw)
            raise OSError('lost acknowledgement')
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store):
                with patch.object(ml, '_write_day', touch), self.assertRaises(OSError):
                    self._msg(1, 'absent')
                self.assertFalse(view(store)['hot'])
                self._msg(2, 'unrelated', chat='-100000001', ts=90000.)
                with patch.object(ml, '_write_day', written), self.assertRaises(OSError):
                    self._msg(3, 'present', ts=90001.)
                self.assertEqual(len(view(store)['hot']), 1)
                self._msg(3, 'present', ts=90001.)
        with fr.Store() as store:
            self.assertEqual(len(view(store)['hot']), 1)

    def test_concurrent_legacy_after_rollback(self):
        import forks_service
        forks_service.maintain('enable')
        forks_service.maintain('rollback')
        started = threading.Event()
        def write():
            started.set()
            return ml.append_event('mail_received', text='receipt')
        with ThreadPoolExecutor(1) as pool:
            with fr.legacy_write(ml.MEM_DIR):
                future = pool.submit(write)
                self.assertTrue(started.wait(3))
                with self.assertRaises(TimeoutError):
                    future.result(timeout=.1)
            self.assertTrue(future.result(timeout=5)['id'])

    def test_rewrite_changes_only_current_recap(self):
        self._compact([self._msg(1, 'source')], summary='old title')
        with fr.Store() as store:
            store.import_room(ROOM)
            cid, = store.db.execute('SELECT id FROM fold').fetchone()
            with fr.activate(store), patch.object(ml, '_compact_candidates', side_effect=AssertionError):
                self.assertTrue(ml.rewrite_compact_text(cid, 'new title', chat_id=ROOM)['ok'])
                self.assertIn('new title', view(store)['summary'])
        with fr.Store() as store:
            self.assertIn('new title', view(store)['summary'])
            self.assertNotIn('old title', view(store)['summary'])

    def test_two_connections_recover_interrupted_writer(self):
        with fr.Store() as writer:
            writer.import_room(ROOM)
            with fr.Store() as reader:
                with fr.activate(writer), patch.object(writer, '_project', side_effect=OSError), self.assertRaises(OSError):
                    self._msg(1, 'read me')
                self.assertIn('read me', view(reader)['hot'][0]['line'])
                self.assertEqual(view(writer), view(reader))

    def test_writer_processes_share_day_and_projection(self):
        import subprocess
        import sys
        script = '''
import sys, praxis_test, forks_service, memory_life as ml
from pathlib import Path
assert ml.MEM_DIR.resolve() == Path(sys.argv[1]) / 'memory'
with forks_service.service() as db:
    print('opened', flush=True)
    assert input() == 'go'
    for i in range(10):
        ml.append_event('mail_received',text='mail'+str(i),ts=42.)
    db.check()
'''
        import forks_service
        forks_service.maintain('enable')
        with forks_service.service() as store, subprocess.Popen(
                [sys.executable, '-B', '-c', script, str(self.tmp.resolve())],
                env=dict(os.environ, PRAXIS_TEST_BASE=str(self.tmp.resolve())),
                text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as other:
            try:
                self.assertEqual(other.stdout.readline().strip(), 'opened')
                other.stdin.write('go\n')
                other.stdin.flush()
                for i in range(10):
                    self._msg(i+1, 'telegram', ts=42.)
                self.assertEqual(other.wait(timeout=30), 0)
                self.assertEqual(store.db.execute('SELECT count(*) FROM ev').fetchone()[0], 20)
            finally:
                if other.poll() is None:
                    other.kill()
        forks_service.maintain('verify')
        self.assertEqual(len(ml.iter_events()), 20)

    def test_partial_tail_never_silently_discarded(self):
        def torn(path, raw):
            path.write_bytes(raw[:9])
            raise OSError('torn')
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store), patch.object(ml, '_write_day', torn), self.assertRaises(OSError):
                self._msg(1, 'partial')
            with self.assertRaises(RuntimeError):
                view(store)
        with self.assertRaisesRegex(ValueError, 'unknown tail'), fr.Store():
            self.fail('torn record admitted')
        self.assertEqual(next(ml.EVENTS_DIR.glob('*.jsonl')).stat().st_size, 9)
