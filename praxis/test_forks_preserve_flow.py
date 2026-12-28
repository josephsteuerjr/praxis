"""Offline cut, live recovery and downgrade on synthetic Telegram histories."""
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import forks_archive as ar
import forks_dated as dated
import forks_service as svc
import group_context as gc
import memory_life as life
import test_coverage_vs_current as fixture

ROOM = fixture.ROOM


@unittest.skipUnless(os.name == 'posix', 'offline service uses flock')
class PreserveFlow(fixture.Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=life.BASE, MEM_DIR=life.MEM_DIR,
            GROUPS_DIR=life.MEM_DIR/'groups', STATE_DIR=life.MEM_DIR/'.state/group_context', _KEY_CACHE={}))
        self.path = gc.archive_path(ROOM)

    def observe(self, mid, stamp, text):
        self.assertTrue(gc.observe_message(peer_id=ROOM, topic_id=None, message_id=mid,
            sender_id=2, sender_name='Николай', reply_to_message_id=None, timestamp=1,
            edited_at=stamp, text=text, origin='live'))

    def seed(self):
        self.original = self._msg(41, 'LifeOriginal', ts=1)
        self.observe(41, 100, 'ArchivePaired')
        # The physical tail need not be the latest Telegram revision.
        self.observe(42, 120, 'ArchiveLater')
        self.observe(42, 110, 'ArchiveEarlier')

    def journal(self):
        return {p.name: p.read_bytes() for p in life.EVENTS_DIR.glob('*.jsonl')}

    def check_cut(self, store, mids):
        with ar.cut_guard(store, ROOM):
            self.assertEqual({mid for mid in (41, 42) if ar.disputed(store.db, ROOM, mid)}, mids)
            batch = ar.batch(store, ROOM, None, None, True, in_scope=lambda _: True)
            expected = [text for mid, text in ((41, 'ArchivePaired'), (42, 'ArchiveLater'),
                                               (42, 'ArchiveEarlier')) if mid in mids]
            self.assertEqual([(o['row']['text'], o['archive_only']) for o in batch['occurrences']],
                             [(text, True) for text in expected])

    def test_exact_cut_survives_restart_rebuild_and_return_without_new_life(self):
        self.seed()
        before, archive = self.journal(), self.path.read_bytes()
        pins, start = [], 0
        for line in archive.splitlines(keepends=True):
            pins.append([ROOM, start, start + len(line), hashlib.sha256(line).hexdigest()])
            start += len(line)
        with patch.object(ar, '_replay', side_effect=AssertionError('historical replay')):
            for action in ('migrate-preserving', 'rebuild', 'enable'):
                result = svc.maintain(action)
                if action == 'migrate-preserving':
                    self.assertEqual(result['dated']['unconfirmed'], 3)
                self.assertEqual(svc.maintain('verify')['mode'], 'active')
                self.assertCountEqual(dated.receipt(life.MEM_DIR)['unconfirmed'], pins)
                with svc.runner() as store:
                    self.check_cut(store, {41, 42})
                    self.assertEqual([r['id'] for r in life.hot_records(ROOM)], [self.original['id']])
                    with store.lock:
                        self.assertEqual([tuple(r) for r in store.db.execute(
                            'SELECT revision,pending,joined FROM archive_receipt')], [(4, 0, None)] * 3)
                if action == 'rebuild':
                    self.assertEqual(svc.maintain('rollback')['mode'], 'legacy')
                    self.assertEqual([r['id'] for r in life.hot_records(ROOM)], [self.original['id']])
                    with self.assertRaises(RuntimeError):
                        svc.maintain('migrate-preserving')
                self.assertEqual(self.journal(), before)
                self.assertEqual(self.path.read_bytes(), archive)

    def test_only_newer_confirmed_edit_or_delete_retires_evidence(self):
        self.seed()
        svc.maintain('migrate-preserving')
        with svc.service() as store:
            self._edit(41, 'SameSecond', ts=100)
            self._edit(42, 'StillEarlier', ts=105)
            self.check_cut(store, {41, 42})
            self._delete(41, ts=150)
            self.check_cut(store, {42})
        svc.maintain('rebuild')
        with svc.runner() as store:
            self.check_cut(store, {42})
        svc.maintain('rollback')
        self.assertNotIn('SameSecond', str(life.hot_records(ROOM)))
        # A legacy writer can confirm a new revision while SQL is offline.
        self.observe(42, 200, 'AfterReturn')
        sid, direction, line = gc.epoch_life_signature(gc.latest_message(ROOM, 42))
        life.record_message(ROOM, line, actor='Николай', direction=direction, source_id=sid,
                            is_dm=False, ts=200, dedupe_key=f'telegram:{ROOM}:{sid}:in')
        svc.maintain('rebuild')
        with svc.runner() as store:
            self.check_cut(store, set())
            self.assertEqual([r['source_id'] for r in life.hot_records(ROOM)], ['41:delete', sid])

    def test_crash_on_same_keys_replays_only_new_physical_suffix_once(self):
        self.seed()
        svc.maintain('migrate-preserving')
        before = self.journal()
        with svc.service():
            # One receipt indexed, one fsynced but not indexed. Neither reached Life.
            self.observe(41, 201, 'ConfirmedEdit')
            with patch.object(ar, '_put', side_effect=OSError('after fsync')), self.assertRaises(OSError):
                gc.observe_deletion(peer_id=ROOM, message_id=42, timestamp=202, origin='live')
        svc.maintain('rebuild')
        with self.assertRaisesRegex(RuntimeError, 'archive revisions'):
            svc.maintain('rollback')
        self.assertEqual(self.journal(), before)
        suffix = [gc.epoch_life_signature(json.loads(raw)) for raw in self.path.read_bytes().splitlines()[3:]]
        self.assertEqual(len(suffix), 2)
        for step in ('restart', 'rebuild'):
            if step == 'rebuild':
                svc.maintain(step)
            with svc.runner() as store:
                # Admission, not a later tape read, must have recovered both.
                self.assertEqual([(r['source_id'], r['direction'], r['line']) for r in life.hot_records(ROOM)], suffix)
                self.check_cut(store, set())
        svc.maintain('rollback')
        self.assertEqual([r['line'] for r in life.hot_records(ROOM)], [s[2] for s in suffix])
        rows = [json.loads(raw) for day in self.journal().values() for raw in day.splitlines()]
        self.assertCountEqual([r['source_id'] for r in rows], ['41', suffix[0][0], '42:delete'])

    def test_legacy_interruption_cannot_extend_the_old_cut(self):
        self.seed()
        svc.maintain('migrate-preserving')
        svc.maintain('rollback')
        before = self.journal()
        self.observe(42, 201, 'NewUnjoined')
        for step in ('enable', 'rebuild'):
            with self.assertRaises(svc.IncompatibleCut) as refusal:
                svc.maintain(step)
            self.assertEqual(refusal.exception.counts['pending_revisions'], 1)
            self.assertEqual(svc._mode(life.MEM_DIR), 'legacy')
            self.assertEqual(self.journal(), before)

    def test_same_length_archive_replacement_refused_even_after_retirement(self):
        self.seed()
        svc.maintain('migrate-preserving')
        with svc.service():
            self._delete(42, ts=150)
        self.path.write_bytes(self.path.read_bytes().replace(b'ArchiveLater', b'ArchiveOther'))
        with self.assertRaises(RuntimeError):
            svc.maintain('rebuild')
        with self.assertRaises(RuntimeError), svc.service():
            self.fail('lost historical evidence was admitted')

    def test_old_winner_bytes_still_required_after_replacement(self):
        self.seed()
        svc.maintain('migrate-preserving')
        with svc.service():
            self._edit(41, 'ConfirmedEdit', ts=150)
        day, = life.EVENTS_DIR.glob('*.jsonl')
        # Without the disposable pre-cut cursor the pinned source itself must
        # still reject an otherwise valid old row with the same id and length.
        life._state_path(ROOM).unlink(missing_ok=True)
        day.write_bytes(day.read_bytes().replace(b'LifeOriginal', b'LifeModified'))
        with self.assertRaisesRegex(RuntimeError, 'Life evidence'):
            svc.maintain('rebuild')

    def test_lost_manifest_is_not_permission_to_replay(self):
        self.seed()
        svc.maintain('migrate-preserving')
        before = self.journal()
        (life.MEM_DIR/'.state'/dated.NAME).unlink()
        with self.assertRaises(SystemExit) as stopped, svc.runner():
            self.fail('archive without a cut receipt was admitted')
        self.assertEqual(stopped.exception.code, 78)
        self.assertEqual(self.journal(), before)
