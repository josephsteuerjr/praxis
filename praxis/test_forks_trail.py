"""Physical replies require both ledgers; no selection, replay or hot grant."""
import os
import unittest
from unittest.mock import patch

import archive_repair
import forks_archive as archive
import forks_history as history
import forks_runtime as runtime
import forks_trail as trail
import group_context as gc
import memory_life as life
from test_coverage_vs_current import Base, ROOM, OTHER


@unittest.skipUnless(os.name == 'posix', 'Store uses POSIX locks')
class Trail(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))
        self.enterContext(patch.dict(os.environ, PRAXIS_KEAT_CAPTURE='off', PRAXIS_FORKS_MINILM_DIR=''))
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
            GROUPS_DIR=life.MEM_DIR/'groups', STATE_DIR=life.MEM_DIR/'.state/group_context', _KEY_CACHE={}))

    def pair(self, mid, text, reply=None, *, peer=ROOM, topic=None, own=False, quote='', **changes):
        chat = peer if topic is None else f'{peer}__topic__{topic}'
        name, direction = ('Praxis', 'out') if own else ('Ann', 'in')
        line = f'{name}{quote}: {text}'
        event = life.record_message(chat, line, actor=name, source_id=mid, direction=direction,
                                    is_dm=False, ts=float(mid))
        self.observe(mid, text, reply, peer=peer, topic=topic, own=own, **changes,
                     life_source=dict(source_id=str(mid), direction=direction, line=line))
        return event

    def observe(self, mid, text, reply, *, peer=ROOM, topic=None, own=False, origin='live',
                life_source=None, edited=None, payload=None, reply_scope='local'):
        self.assertTrue(gc.observe_message(peer_id=peer, topic_id=topic, message_id=mid,
            sender_id=3 if own else 2, sender_name='Praxis' if own else 'Ann', outgoing=own,
            text=payload if payload is not None else text, reply_to_message_id=reply,
            timestamp=mid, edited_at=edited, origin=origin, life_source=life_source, reply_scope=reply_scope))

    def start(self):
        self.store = self.enterContext(runtime.Store())
        self.store.import_room(ROOM)
        self.enterContext(runtime.activate(self.store))
        self.enterContext(patch.object(archive, '_replay', side_effect=AssertionError))
        hits = history.navigate(self.store, ROOM, action='search', query='Orion')['results']
        self.seed, = [hit for hit in hits if hit['source_id'] == '11']

    def page(self, seed=None, before=2**63 - 1, take=10):
        with self.store.lock:
            changes = self.store.db.total_changes
            rows = trail.replies(self.store, seed or self.seed, before=before, take=take)
            self.assertEqual(self.store.db.total_changes, changes)
            return rows

    def test_folded_edges_to_same_chat_only_in_index_order(self):
        seed = self.pair(11, 'Orion', own=True)
        child = self.pair(12, 'Sunday', 11, quote=' (в ответ Praxis (@friend): «Orion»)')
        self._compact([seed, child])
        self.pair(13, 'my reply', 11, own=True)
        self.pair(14, 'other topic', 11, topic=7)
        self.pair(15, 'other peer', 11, peer=OTHER)
        self.pair(16, 'nested', 12)
        self.pair(17, 'Sunday #11')
        self.observe(12, 'Sunday', 11, origin='backfill')
        self.start()
        self.assertTrue(self.seed['covered'])
        (seq, own), = self.page(take=1)
        self.assertEqual((own['source_id'], own['message_direction'], own['relation'], own['direction']),
                         ('13', 'out', 'telegram_reply', 'incoming'))
        (older, hit), = self.page(before=seq)
        self.assertLess(older, seq)
        self.assertTrue(hit['covered'])
        self.assertEqual(hit['text'], child['text'])
        self.assertEqual(self.page(before=older), [])
        self.assertEqual(self.page(hit)[0][1]['source_id'], '16')

    def test_same_number_is_not_proof_of_a_local_target(self):
        from types import SimpleNamespace
        header = SimpleNamespace(reply_to_msg_id=11)
        msg = SimpleNamespace(reply_to_msg_id=11, reply_to=header)
        self.assertEqual(gc.reply_scope(msg), 'local')
        header.reply_to_peer_id = OTHER
        self.assertEqual(gc.reply_scope(msg), 'peer_override')
        self.pair(11, 'Orion')
        self.pair(12, 'historical', 11, reply_scope=None)
        self.pair(13, 'foreign', 11, reply_scope=gc.reply_scope(msg))
        self.pair(14, 'attachment', 11, own=True, reply_scope='topic_attachment')
        self.start()
        (_, row), = self.page()
        self.assertEqual((row['source_id'], row['relation']), ('12', 'reply_id_match'))

    def test_only_current_matching_edit_survives_then_withdrawal(self):
        self.pair(11, 'Orion')
        self.pair(12, 'old', 11)
        self.start()
        self.observe(12, 'new', 11, edited=101)
        self.assertEqual(self.page(), [])  # never replay a revision on this read
        sid, direction, line = gc.epoch_life_signature(gc.latest_message(ROOM, 12))
        life.record_message(ROOM, line, actor='Ann', source_id=sid, direction=direction, ts=101.)
        (_, hit), = self.page()
        self.assertEqual(hit['source_id'], sid)
        self.assertEqual(hit['text'], line)
        gc.observe_deletion(peer_id=ROOM, message_id=12, timestamp=102, origin='live')
        self.assertEqual(self.page(), [])
        self._delete(12)
        self.assertEqual(self.page(), [])
        self._edit(11, 'replacement')
        self.assertIsNone(self.page())

    def test_no_projection_only_pairs_or_ambiguous_edges(self):
        self.pair(11, 'Orion')
        self.pair(12, 'wrong payload', 11, payload='different')
        self.pair(13, 'copied', 11)
        self.observe(13, 'copied', 11, topic=7, origin='backfill')
        self.pair(14, 'changed destination', 11)
        self.observe(14, 'changed destination', 10, origin='backfill')
        self.pair(15, 'bare backfill', 11, origin='backfill')
        self.observe(16, 'archive only', 11)
        self._msg(17, 'Life only')
        self.pair(18, 'ambiguous', 11)
        self.observe(18, 'different', 11, origin='backfill')
        self.start()
        self.assertEqual(self.page(), [])
        bare, = history.navigate(self.store, ROOM, action='search', query='Life')['results']
        self.assertIsNone(self.page(bare))
        self.observe(11, 'Orion', None, topic=7, origin='backfill')
        self.assertIsNone(self.page())

    def test_re_read_archive_and_life_bytes_not_only_receipts(self):
        self.pair(11, 'Orion')
        self.pair(12, 'Sunday', 11)
        self.start()
        self.assertEqual(len(self.page()), 1)
        day, = life.EVENTS_DIR.glob('*.jsonl')
        original = day.read_bytes()
        day.write_bytes(original.replace(b'Sunday', b'Friday'))
        with self.assertRaisesRegex(RuntimeError, 'Life source bytes'):
            self.page()
        day.write_bytes(original)
        path = gc.archive_path(ROOM)
        stamp = gc._archive_signature(ROOM)
        path.write_bytes(path.read_bytes().replace(b'Sunday', b'Friday'))
        with patch.object(gc, '_archive_signature', return_value=stamp), \
                self.assertRaisesRegex(RuntimeError, 'archive source bytes'):
            self.page()
