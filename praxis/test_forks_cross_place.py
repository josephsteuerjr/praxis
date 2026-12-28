"""Scope proof is not a fold grant. Synthetic WSL / local Linux only."""
import os
import sys
import unittest
from unittest.mock import patch

import archive_repair
import forks_archive as ledger
import forks_runtime as runtime
import frame_epoch as epoch
import group_context as gc
import memory_life as life
import telegram_routes as routes
from test_coverage_vs_current import Base, ROOM

A, B = ROOM + '__topic__13', ROOM + '__topic__17'


@unittest.skipUnless(sys.platform == 'linux', 'Store requires POSIX flock')
class CrossPlace(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(epoch, STORE=self.tmp/'epochs', _RECEIPT_CACHE=None))
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                          GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))
        self.enterContext(patch.dict(os.environ, {epoch.ARCHIVE_GRACE_ENV: '0'}))
        routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)

    @staticmethod
    def add(mid, text, topic=17, *, origin='live', reply=None, **kw):
        return gc.observe_message(peer_id=ROOM, message_id=mid, topic_id=topic, text=text,
                                  timestamp=mid, sender_name='Николай', sender_id=42,
                                  reply_to_message_id=reply, origin=origin, **kw)

    @staticmethod
    def cut(whole=False, chat=A):
        return epoch.prepare_tape(chat, peer_id=ROOM, topic_id=routes.topic_of(chat),
                                  whole_room=whole, for_wake=True)

    def test_both_orders_scoped_opener_reply_and_restart(self):
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                self.add(23, 'sibling')
                self.assertIn('sibling', str(self.cut(True)['rows']))
                self._msg(23, 'sibling', chat=B)
                self._msg(13, 'opener')
                self.add(13, 'opener', None)
                self._msg(21, 'answer', chat=B)
                self.add(21, 'answer', reply=13, life_source=dict(
                    source_id='21', direction='in', line='Николай: answer'))
                self._msg(22, 'private', chat=B)  # no live receipt
                self._msg(24, 'local', chat=A)
                narrow = self.cut()
                self.assertEqual([r['source']['source_id'] for r in narrow['rows']], ['13','21','24'])
                self.assertEqual(set(narrow['compact_ids']), {'24'})
                self.assertIn('scope_join', narrow['rows'][0])
                wide = self.cut(True)
                self.assertEqual([r['source']['source_id'] for r in wide['rows']], ['13','21','23','24'])
                self.assertEqual(set(wide['compact_ids']), {'24'})
                self.assertNotIn('private', str(wide))
                self.assertFalse(wide['residuals'])
                self.assertEqual(self.cut()['rows'], narrow['rows'])
        with runtime.Store() as store, runtime.activate(store):
            self.assertEqual(self.cut(True)['rows'], wide['rows'])
            self._edit(23, 'unstamped edit', chat=B)
            self.assertNotEqual(wide['store_cut'], ledger.store_cut(store, A, ROOM))
            after = self.cut(True)
            self.assertNotIn('sibling', str(after))
            self.assertNotIn('unstamped edit', str(after))
            self._delete(13)
            self.assertNotIn('opener', str(self.cut()))
        with runtime.Store() as store, runtime.activate(store):
            self.assertNotIn('opener', str(self.cut()))
            self.assertNotIn('sibling', str(self.cut(True)))

    def test_no_display_of_covered_or_different_bytes(self):
        event = self._msg(23, 'covered', chat=B)
        self._compact([event], chat=B)
        self.add(23, 'covered')
        self._msg(24, 'wrong bytes', chat=B)
        self.add(24, 'actual')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                tape = self.cut(True)
                item, = tape['rows']
                self.assertTrue(item['archive_residual'])
                self.assertIn('actual', item['line'])
                self.assertNotIn('wrong bytes', str(tape))
                self.assertFalse(tape['compact_ids'])

    def test_fold_retires_cross_place_proof_without_an_archive_append(self):
        self._msg(27, 'first', chat=B)
        self._msg(28, 'second', chat=B)
        self.add(27, 'first')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                before = self.cut(True)
                self.assertIn('first', str(before['rows']))
                draft = life.group_compact_prepare(B, 27, 28)
                receipt = life.group_compact_write(B, draft['snapshot'], 'Combined.')
                self.assertTrue(receipt['ok'], receipt)
                self.assertNotEqual(before['store_cut'], ledger.store_cut(store, A, ROOM))
                self.assertFalse(self.cut(True)['rows'])

    def test_delayed_new_message_is_not_a_revision_and_outgoing_edit_is_evidence(self):
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                self.add(25, 'delayed', edited_at=96,
                         life_source=dict(source_id='25', direction='in', line='Николай: delayed'))
                self.assertIn('delayed', str(self.cut(True)['rows']))
                self.assertEqual(store.db.execute('SELECT count(*) FROM ev').fetchone()[0], 0)
                self._msg(25, 'delayed', chat=B)
                self.assertTrue(self.add(25, 'delayed', edited_at=96))
                self.add(26, 'mine', outgoing=True, edited_at=97,
                         life_source=dict(source_id='26:edit:97', direction='out', line='Praxis: mine '))
                first, second = self.cut(True)['rows']
                self.assertIn('edited #25', first['line'])
                self.assertFalse(second['self'])
                self.assertTrue(second['other_topic'])
                self.assertEqual(second['line'], 'Praxis: mine ')
                self.assertEqual(self.cut(chat=B)['rows'][1]['role_line'], 'Praxis: mine ')

    def test_newer_backfill_only_for_existing_same_place_and_both_orders(self):
        self._msg(31, 'old', chat=B)
        self.add(31, 'update', origin='backfill', edited_at=90)
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                self.add(32, 'no original', origin='backfill', edited_at=100)
                self.add(33, 'elsewhere', origin='backfill', edited_at=100, topic=13)
                self._msg(33, 'stay', chat=B)
                self.add(34, 'late', origin='backfill', edited_at=100)
                self._msg(34, 'before', chat=B)
                self.assertEqual(store.db.execute('SELECT count(*) FROM archive_receipt WHERE pending=1 AND revision=1').fetchone()[0], 2)
        with runtime.Store() as store, runtime.activate(store):
            tape = self.cut(chat=B)
            lines = [row['line'] for row in tape['rows']]
            self.assertEqual(len(lines), 3)
            self.assertIn('stay', lines[0])
            self.assertIn('update', lines[1])
            self.assertIn('late', lines[2])
            self.assertFalse(self.cut(True)['rows'])
            self.add(31, 'older', origin='backfill', edited_at=85)
            self.add(31, 'tie', origin='backfill', edited_at=90)
            self.add(31, 'out', origin='backfill', edited_at=110, outgoing=True)
            self.assertEqual(self.cut(chat=B)['rows'], tape['rows'])
            self._delete(31, chat=B)
            self.add(31, 'revive', origin='backfill', edited_at=20_000)
            self.assertNotIn('revive', str(self.cut(chat=B)))
            self.assertEqual(store.db.execute('SELECT count(*) FROM ev').fetchone()[0], 6)
