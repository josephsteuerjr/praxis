"""Synthetic v11 admission: fast service reopen is not offline verification."""
from contextlib import closing
import os
import sqlite3
from unittest.mock import patch

import archive_repair
import forks_history as history
import forks_runtime as runtime
import forks_service as service
import group_context as gc
import memory_life as life
from test_coverage_vs_current import Base, ROOM


class Reopen(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR / 'groups', _KEY_CACHE={}))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))
        self.db = life.MEM_DIR / '.state/forks2.sqlite3'
        self.compact = self.tmp / self._compact([self._msg(1, 'before')])['path']
        self.day, = life.EVENTS_DIR.glob('*.jsonl')
        service.maintain('enable')
        service.maintain('verify')

    def test_service_reuses_proof_through_writes_but_maintenance_rechecks(self):
        with patch.object(history, 'verify', wraps=history.verify) as deep:
            with patch.object(runtime.Store, '_check_graph', side_effect=AssertionError):
                with service.service():
                    self._edit(1, 'after')
                with service.runner() as store:
                    self.assertEqual([r['line'] for r in life.hot_records(ROOM)], ['Николай: after'])
                    self.assertNotIn('старая сводка', life.context_summary(ROOM))
                    self.assertTrue(history.navigate(store, ROOM, action='search', query='after')['results'])
            deep.assert_not_called()
            service.maintain('verify')
            deep.assert_called_once()

    def test_same_size_same_mtime_and_deleted_originals_are_not_a_hit(self):
        with patch.object(history, 'verify', side_effect=AssertionError):
            for path, needle in ((self.day, b'before'), (self.compact, 'старая'.encode())):
                old = path.stat()
                raw = path.read_bytes()
                self.assertIn(needle, raw)
                path.write_bytes(raw.replace(needle, b'X' * len(needle)))
                os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
                with self.assertRaisesRegex(RuntimeError, 'canonical file changed'), service.service():
                    self.fail('edited original admitted')
                path.unlink()
                with self.assertRaisesRegex(RuntimeError, 'missing canonical'), service.service():
                    self.fail('lost original admitted')
                path.write_bytes(raw)

    def test_unmarked_edition_verifies_once(self):
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('DROP TRIGGER forget_check')
            db.execute('UPDATE control SET intent=NULL')
        with patch.object(history, 'verify', wraps=history.verify) as deep:
            for _ in range(2):
                with service.service():
                    pass
            deep.assert_called_once()

    def test_sql_change_invalidates_proof_even_after_a_manual_status_reset(self):
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('DELETE FROM history_term')
        with self.assertRaisesRegex(RuntimeError, 'stale'), service.service():
            self.fail('unguarded change admitted')
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute("UPDATE control SET status='ready'")
        with self.assertRaisesRegex(RuntimeError, 'posting missing'), service.service():
            self.fail('missing postings admitted')

    def test_changed_schema_needs_a_full_check(self):
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('DROP TRIGGER guard_fold_edge_DELETE')
            db.execute('DELETE FROM fold_edge')
        with self.assertRaisesRegex(RuntimeError, 'compact links mismatch'), service.service():
            self.fail('disconnected recap admitted')

    def test_recover_exact_append_before_reusing_proof(self):
        with service.service() as store:
            with patch.object(runtime, '_sync', side_effect=OSError('interrupted')), self.assertRaises(OSError):
                self._msg(2, 'new')
            self.assertEqual(store._control()['status'], 'append')
        with patch.object(history, 'verify', wraps=history.verify) as deep:
            for _ in range(2):
                with service.service():
                    self.assertEqual([r['line'] for r in life.hot_records(ROOM)], ['Николай: new'])
            deep.assert_called_once()

    def test_live_peer_recovery_cannot_resurrect_a_receipt_on_the_next_delta(self):
        with service._opening(life.MEM_DIR), runtime.Store(fast=True) as peer, service.service():
            with patch.object(runtime, '_sync', side_effect=OSError('interrupted')), self.assertRaises(OSError):
                self._msg(2, 'new')
            self.assertEqual(peer.check()['status'], 'ready')
            self._msg(3, 'again')
        with patch.object(history, 'verify', wraps=history.verify) as deep, service.service():
            deep.assert_called_once()
            self.assertEqual([r['line'] for r in life.hot_records(ROOM)], ['Николай: new', 'Николай: again'])

    def test_peer_accepts_new_verification_after_recovery(self):
        with service._opening(life.MEM_DIR), runtime.Store(fast=True) as peer:
            with service.service() as store:
                with patch.object(runtime, '_sync', side_effect=OSError('interrupted')), self.assertRaises(OSError):
                    self._msg(2, 'new')
                self.assertEqual(peer.check()['status'], 'ready')
            with patch.object(history, 'verify', wraps=history.verify) as deep:
                with service.service():
                    pass
                with runtime.activate(peer):
                    self._msg(3, 'again')
                with service.service():
                    # The first message is in the compact; only the two newer
                    # ones belong in the hot tape.
                    self.assertEqual([r['line'] for r in life.hot_records(ROOM)], ['Николай: new', 'Николай: again'])
                    self.assertIn('старая сводка', life.context_summary(ROOM))
                deep.assert_called_once()

    def test_unknown_append_tail_remains_for_reconciliation(self):
        with service.service():
            with patch.object(runtime, '_sync', side_effect=OSError('interrupted')), self.assertRaises(OSError):
                self._msg(2, 'new')
        torn = self.day.read_bytes()[:-1]
        self.day.write_bytes(torn)
        with self.assertRaisesRegex(ValueError, 'unknown tail'), service.service():
            self.fail('unexpected append replay')
        self.assertEqual(self.day.read_bytes(), torn)
