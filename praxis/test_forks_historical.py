"""Old handler spelling is evidence of one edit, not permission to merge conflicts."""
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import forks_archive as archive
import forks_dated as dated
import forks_rehearse as probe
import forks_service as service
import group_context as gc
import memory_life as life
from test_coverage_vs_current import Base, ROOM


@unittest.skipUnless(os.name == 'posix', 'offline service uses flock')
class EarlyEdits(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=life.BASE, MEM_DIR=life.MEM_DIR,
            GROUPS_DIR=life.MEM_DIR/'groups', STATE_DIR=life.MEM_DIR/'.state/group_context', _KEY_CACHE={}))

    def old(self, mid, **override):
        gc.observe_message(peer_id=ROOM, topic_id=None, message_id=mid, sender_id=2,
            sender_name='Ann', reply_to_message_id=81, timestamp=1, edited_at=100,
            text='Sunday', revision_order=3, origin='live')
        row = gc.latest_message(ROOM, mid)
        sid, _, _ = gc.epoch_life_signature(row)
        short = f"Ann [edited #{mid} at {row['edited_at']}]: Sunday"
        data = dict(chat_id=ROOM, line=short, actor='Ann', direction='in', source_id=sid,
                    ts=100, is_dm=False, revision_order=3, dedupe_key=f'telegram:{ROOM}:{sid}:in')
        return life.record_message(**{**data, **override}), row

    def test_exact_old_rendering_never_replayed_or_lent_to_another_topic(self):
        old, _ = self.old(42)
        self.old(43)
        self._edit(43, 'Later', ts=101)
        before = probe._manifest(life.MEM_DIR)
        for step in ('enable', 'rebuild'):
            service.maintain(step)
            with service.service() as store, patch.object(life, 'record_message', side_effect=AssertionError):
                with archive.cut_guard(store, ROOM):
                    self.assertEqual([tuple(x) for x in store.db.execute(
                        'SELECT pending,joined FROM archive_receipt')], [(0, None)] * 2)
                    self.assertEqual([e['line'] for e in life.hot_records(ROOM)], [old['text'], 'Николай: Later'])
        service.maintain('rollback')
        self.assertEqual(probe._manifest(life.MEM_DIR), before)
        self.assertEqual(life.hot_records(ROOM)[0]['line'], old['text'])

    def test_different_payload_author_route_stamp_or_order_still_blocks(self):
        variants = [dict(line='Ann: Saturday'), dict(actor='Not Ann'),
                    dict(chat_id=ROOM+'__topic__7'), dict(ts=101), dict(revision_order=4),
                    dict(dedupe_key='other'), dict(direction='out')]
        for mid, change in enumerate(variants, 1):
            self.old(mid, **change)
        self.old(99)
        path = gc.archive_path(ROOM)
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        rows[-1]['text'] = 'Saturday'  # stamped life_source still names Sunday
        path.write_bytes(b''.join((json.dumps(row)+'\n').encode() for row in rows))
        with self.assertRaises(service.IncompatibleCut) as exc:
            service.maintain('enable')
        self.assertEqual(exc.exception.counts['pending_revisions'], len(variants) + 1)
        self.assertEqual(service._mode(life.MEM_DIR), 'off')

    def test_ambiguous_same_id_never_replayed_on_refusal(self):
        old, _ = self.old(17)
        life.record_message(ROOM, 'different', actor='Ann', direction='in', source_id=old['source_id'],
                            ts=100, revision_order=3, is_dm=False)
        before = probe._manifest(life.MEM_DIR)
        with self.assertRaises(service.IncompatibleCut):
            service.maintain('enable')
        self.assertEqual(probe._manifest(life.MEM_DIR), before)

    def _mixed_cut(self):
        # Reconstruct classes, not anybody's history. No claim that the
        # overlaps between these independent counts match a real corpus.
        from test_forks_events import event
        for mid in range(1, 25):
            self.old(mid)
        self._edit(24, 'still later', ts=101)
        # Six paired edits first. Thirteen further receipts concern only
        # twelve keys; the two versions of #36 require separate decisions.
        for mid in [*range(38, 44), *range(25, 37)]:
            if mid >= 38:
                self._msg(mid, 'older original')
            gc.observe_message(peer_id=ROOM, topic_id=None, message_id=mid, sender_id=2,
                sender_name='Ann', reply_to_message_id=None, timestamp=1, edited_at=100,
                text='Unconfirmed', origin='live')
        gc.observe_message(peer_id=ROOM, topic_id=None, message_id=36, sender_id=2,
            sender_name='Ann', reply_to_message_id=None, timestamp=1, edited_at=101,
            text='Another version', origin='live')
        for mid in range(44, 47):
            gc.observe_deletion(peer_id=ROOM, message_id=mid, timestamp=100,
                                sender_name='Ann', origin='live')
            self._delete(mid, ts=102)
        for mid in range(47, 51):
            self._delete(mid, ts=103)
            self._delete(mid, chat=ROOM+'__topic__17', ts=104)
        # Equal revision ranks, opposing immutable journal and ID order.
        path = life.EVENTS_DIR/'2026-12-26.jsonl'
        with path.open('ab') as f:
            for row in [event(2,'81:edit:a'),event(1,'81:edit:b')]:
                f.write((json.dumps(row)+'\n').encode())

    def test_preserve_entire_mixed_cut_without_any_promotion_from_archive(self):
        self._mixed_cut()
        original = gc.archive_path(ROOM).read_bytes()
        for step in ('migrate-preserving','rebuild','rollback','enable'):
            result = service.maintain(step)
            if step == 'migrate-preserving':
                self.assertEqual(result['dated'], dict(unconfirmed=19, mirrors=4, deleted=3, tie=1))
            self.assertEqual(gc.archive_path(ROOM).read_bytes(), original)
            if step != 'rollback':
                with service.runner() as store, store.lock:
                    import forks_compact
                    rows, *_ = forks_compact.view(store, ROOM, store.resolve(ROOM))
                    self.assertFalse(set(rows).intersection(range(25,44)))
                    self.assertEqual(len(archive.batch(store, ROOM, None, None, True,
                        in_scope=lambda _:True)['occurrences']), 19)
                    self.assertEqual(store.db.execute('SELECT count(*) FROM ev WHERE peer=? AND mid '
                        'BETWEEN 25 AND 43', (ROOM,)).fetchone()[0],6)

    def test_mixed_cut_preserves_unknowns_and_rejects_before_any_replay(self):
        self._mixed_cut()
        before = probe._manifest(life.MEM_DIR)
        with patch.object(archive, '_replay', side_effect=AssertionError('historical replay')), \
                self.assertRaises(service.IncompatibleCut) as refusal:
            service.maintain('enable')
        counts = refusal.exception.counts
        self.assertEqual((counts['legacy_only_ids'], counts['canonical_only_ids']), (5, 1))
        self.assertEqual((counts['pending_revisions'], counts['pending_without_winner'],
                          counts['pending_newer'], counts['pending_older']), (22, 13, 6, 3))
        self.assertEqual(probe._manifest(life.MEM_DIR), before)
        self.assertEqual(service._mode(life.MEM_DIR), 'off')

    def test_dated_refusal_precedes_even_paired_writes(self):
        self._mixed_cut()
        before = probe._manifest(life.MEM_DIR)
        with (patch.object(archive, '_replay', side_effect=AssertionError('replay')),
              patch.object(life, 'append_event', side_effect=AssertionError('append')),
              patch.object(life, 'record_message', side_effect=AssertionError('record')),
              self.assertRaises(dated.UnpairedEdits) as refusal):
            service.maintain('migrate-dated')
        self.assertEqual(refusal.exception.count, 13)
        self.assertEqual(str(refusal.exception), 'dated migration: unpaired live edits require review: 13')
        self.assertEqual(probe._manifest(life.MEM_DIR), before)
        state = life.MEM_DIR / '.state'
        self.assertFalse((state / dated.NAME).exists())
        self.assertFalse((state / 'forks.mode').exists())
        self.assertEqual(service._mode(life.MEM_DIR), 'off')
        db = sqlite3.connect((state / 'forks2.sqlite3').as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        self.assertEqual([r['mid'] for r in dated.review_unpaired(db)], [*range(25, 37), 36])
        db.close()
        with self.assertRaises(service.IncompatibleCut):
            service.maintain('verify')

    def test_archive_enumeration_error_does_not_become_new_traffic(self):
        from pathlib import Path
        self._mixed_cut()
        before = probe._manifest(life.MEM_DIR)
        original = Path.iterdir
        def denied(path):
            if path == gc.GROUPS_DIR:
                raise PermissionError('archive listing')
            return original(path)
        with patch.object(Path, 'iterdir', denied), self.assertRaises(PermissionError):
            service.maintain('migrate-dated')
        self.assertEqual(service._mode(life.MEM_DIR), 'off')
        self.assertEqual(probe._manifest(life.MEM_DIR), before)
        with self.assertRaises(service.IncompatibleCut):
            service.maintain('rebuild')
        self.assertEqual(probe._manifest(life.MEM_DIR), before)

    def test_dated_cut_pins_short_edits_and_never_grandfathers_future_pairs(self):
        self.old(42)
        service.maintain('migrate-dated')
        with service.service():
            self.old(43)
        service.maintain('rebuild')
        with service.service() as store:
            self.assertEqual([tuple(r) for r in store.db.execute(
                'SELECT mid,revision,pending FROM archive_receipt ORDER BY mid')],[(42,3,0),(43,1,1)])

    def test_tie_duplicate_of_early_edit_does_not_break_rebuild(self):
        rec,_=self.old(42)
        path=life._event_file(100)
        other=dict(rec,source_id='42:edit:other',text='Different',dedupe_key='other')
        rec['id']=rec['id'][:-8]+'ffffffff'
        other['id']=rec['id'][:-8]+'00000000'
        path.write_bytes(b''.join((json.dumps(r)+'\n').encode() for r in (rec,other)))
        life._state_path(ROOM).unlink()
        self.assertEqual(service.maintain('migrate-dated')['dated']['tie'],1)
        service.maintain('rebuild')
        with service.service() as store, archive.cut_guard(store,ROOM):
            self.assertEqual([x['line'] for x in life.hot_records(ROOM)],[rec['text']])
        service.maintain('rollback')
