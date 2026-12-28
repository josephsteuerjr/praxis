"""Synthetic group ledger tests: no live runner or Telegram credentials."""
import json
import os
import sys
import time
from unittest import mock, skipUnless

import archive_repair
import forks_archive
import forks_runtime as runtime
import frame_epoch as epoch
import group_context as archive
import memory_life as life
from test_coverage_vs_current import Base, ROOM


@skipUnless(sys.platform == 'linux', 'Store uses flock and directory fsync')
class ForksTape(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(epoch, STORE=self.tmp/'epochs', _RECEIPT_CACHE=None))
        self.enterContext(mock.patch.multiple(archive, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                               GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}))
        self.enterContext(mock.patch.object(archive_repair, 'BASE', self.tmp))
        self.enterContext(mock.patch.dict(os.environ, {epoch.ARCHIVE_GRACE_ENV: '0',
                                                       epoch.MAX_CHARS_ENV: '0'}))

    @staticmethod
    def add(mid, topic=None, *, text=None, **kwargs):
        return archive.observe_message(peer_id=ROOM, message_id=mid, topic_id=topic,
                                       timestamp=mid, sender_id=42, sender_name='Николай',
                                       reply_to_message_id=None, text=text or f'слово {mid}',
                                       origin='live', **kwargs)

    @staticmethod
    def cut(**kwargs):
        return epoch.prepare_tape(ROOM, peer_id=ROOM, for_wake=True, **kwargs)

    def test_delta_scope_both_orders_restart_and_legacy_separation(self):
        self.add(1)
        for i in range(10, 25):
            self.add(i, 7)
        self.cut()
        legacy = epoch.path_for(ROOM).read_bytes()
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), mock.patch.object(archive, 'archive_occurrences',
                    side_effect=AssertionError('history')), mock.patch.object(archive, 'iter_records',
                    side_effect=AssertionError('history')):
                self.assertEqual(len(self.cut()['rows']), 1)
                self.assertEqual(len(epoch.load(ROOM)['tape']['residuals']), 1)
                with mock.patch.object(epoch, '_write_atomic', side_effect=AssertionError('rewrite')):
                    self.cut()
                self._msg(1, 'слово 1')
                self._msg(2, 'слово 2')
                self.assertTrue(self.add(2))
                self.assertFalse(self.add(2))
                result = self.cut()
                self.assertEqual(len(result['rows']), 2)
                self.assertFalse(result['residuals'])
                self.assertEqual(len(self.cut(whole_room=True)['rows']), 17)
                self.assertEqual(len(self.cut()['rows']), 2)
                self.assertEqual(archive.latest_message(ROOM, 2)['text'], 'слово 2')
        self.assertEqual(epoch.path_for(ROOM).read_bytes(), legacy)
        with runtime.Store() as store, runtime.activate(store):
            self.assertEqual(len(self.cut(whole_room=True)['rows']), 17)
            self.assertEqual(store.db.execute('SELECT count(*) FROM archive_receipt').fetchone()[0], 17)

    def test_replay_edit_and_tombstone_no_late_speech(self):
        self._msg(1, 'OLD')
        self.add(1, text='OLD')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), mock.patch.object(epoch, 'archive_grace_sec', return_value=120):
                before = self.cut()
                self.assertIn('OLD', before['rows'][0]['line'])
                self.add(1, text='NEW', edited_at=time.time(), revision_order=3)
                self.assertNotEqual(before['store_cut'], forks_archive.store_cut(store, ROOM, ROOM))
                after = self.cut()
                self.assertEqual(len(after['rows']), 1)
                self.assertIn('NEW', after['rows'][0]['line'])
                self.assertNotIn('OLD', json.dumps(after))
                self.assertTrue(archive.observe_deletion(peer_id=ROOM, message_id=1,
                                                         timestamp=time.time(), origin='live'))
                deleted = self.cut()
                self.assertEqual(len(deleted['rows']), 1)
                self.assertIn('deleted #1', deleted['rows'][0]['line'])
                self.assertFalse(deleted['held'])
                self.assertNotIn('NEW', json.dumps(deleted))
                self.assertEqual(self.cut(), deleted)
                self.assertEqual(store.db.execute('SELECT count(*) FROM ev').fetchone()[0], 3)

    def test_unjoined_original_is_retired_even_after_grace(self):
        self.add(1, text='ORPHAN')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                before = self.cut()
                self.assertIn('ORPHAN', before['rows'][0]['line'])
                self.add(20, 7)
                self.assertEqual(before['store_cut'], forks_archive.store_cut(store, ROOM, ROOM))
                self.add(1, text='REPLACED', edited_at=time.time()-600, revision_order=5)
                self.assertNotEqual(before['store_cut'], forks_archive.store_cut(store, ROOM, ROOM))
                after = self.cut()
                self.assertNotIn('ORPHAN', json.dumps(after))
                self.assertIn('REPLACED', after['rows'][0]['line'])
                self.assertEqual(len(after['rows']), 1)
                self.assertFalse(after['residuals'])
                self.assertEqual(store.db.execute('SELECT count(*) FROM ev').fetchone()[0], 1)

    def test_general_pending_at_startup_replays_once_into_root(self):
        self._msg(1, 'OLD')
        self.add(1, 1, text='NEW', edited_at=time.time()-300, revision_order=2)
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                row, = self.cut()['rows']
                self.assertIn('NEW', row['line'])
                self.assertEqual(store.db.execute('SELECT chat FROM ev WHERE current=1').fetchone()[0], ROOM)
        with runtime.Store() as store, runtime.activate(store):
            self.assertIn('NEW', self.cut()['rows'][0]['line'])
            self.assertEqual(store.db.execute('SELECT count(*) FROM ev').fetchone()[0], 2)

    def test_guard_does_not_launder_external_sql_writes(self):
        self.add(1)
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                for table in ('archive_head', 'archive_receipt'):
                    with self.subTest(table=table), self.assertRaisesRegex(RuntimeError, 'stale'):
                        with store.transaction():
                            store.db.execute('DELETE FROM ' + table)
                            self.cut()
                    self.assertEqual(len(self.cut()['rows']), 1)

    def test_exact_proof_reselected_only_from_current_ledger(self):
        self.add(1)
        self._msg(1, 'слово 1')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), mock.patch.object(epoch, 'hot_scope_proven', return_value=True), \
                    mock.patch.object(epoch, '_hot_place', return_value='out'):
                self.assertIn('scope_join', self.cut()['rows'][0])
                self.assertEqual(self.cut(topic_id=7)['rows'], [])
                self.assertIn('scope_join', self.cut()['rows'][0])

    def test_raw_orphan_after_grace_and_failed_append_catchup(self):
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                self.add(1)
                with mock.patch.object(epoch, 'archive_grace_sec', return_value=120), \
                     mock.patch.object(epoch, '_occurrence_age', return_value=1):
                    self.assertEqual(len(self.cut()['held']), 1)
                self.assertEqual(len(self.cut()['rows']), 1)
                with mock.patch.object(forks_archive, '_put', side_effect=OSError('failure')):
                    with self.assertRaises(OSError):
                        self.add(2)
                with self.assertRaisesRegex(RuntimeError, 'outside writer'):
                    self.cut()
        with runtime.Store() as store, runtime.activate(store):
            self.assertEqual(len(self.cut()['rows']), 2)
            self.assertFalse(self.add(2))

    def test_swapped_prefix_never_uses_old_topic_proof(self):
        self.add(1)
        self.add(2, 7)
        self.add(3, 7, text='z' * 5000)
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                self.assertEqual(self.cut()['residuals'][0]['row']['message_id'], 1)
        path = archive.archive_path(ROOM)
        stamp = path.stat()
        a,b,c = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(a.replace(b'"topic_id":null', b'"topic_id":7') +
                         b.replace(b'"topic_id":7', b'"topic_id":null') + c)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(path.stat().st_size, stamp.st_size)
        with self.assertRaisesRegex(RuntimeError, 'prefix changed'), runtime.Store():
            pass
        runtime.Store.rebuild(ROOM)
        with runtime.Store() as store, runtime.activate(store):
            self.assertEqual(self.cut()['residuals'][0]['row']['message_id'], 2)
