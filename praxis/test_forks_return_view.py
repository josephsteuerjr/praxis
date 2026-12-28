"""Pinned evidence across the real SQL → file handoff, with synthetic sources only."""
import os
import unittest
from unittest.mock import patch

import archive_repair
import forks_service as svc
import frame_epoch as epoch
import group_context as gc
import memory_life as life
import test_forks_preserve_view as fixture
from test_coverage_vs_current import Base, ROOM


@unittest.skipUnless(os.name == 'posix', 'offline migration uses flock')
class ReturnViews(Base):
    edit = fixture.PreservingViews.edit
    cut = staticmethod(fixture.PreservingViews.cut)

    def setUp(self):
        super().setUp()
        state = life.MEM_DIR / '.state'
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR, _KEY_CACHE={},
            GROUPS_DIR=life.MEM_DIR/'groups', STATE_DIR=state/'group_context'))
        # Use the same epoch directory as maintain(), including its offline transfer.
        self.enterContext(patch.multiple(epoch, STORE=state/'epoch', _RECEIPT_CACHE=None))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))
        self.old = self._msg(41, 'Sharedword EarlierLife')
        self.normal = self._msg(44, 'Sharedword Ordinary')
        self.edit(41, 'Sharedword ArchiveWitness')
        self.edit(44, 'Sharedword Ordinary', stamp=None)
        self.path = gc.archive_path(ROOM)
        self.raw = self.path.read_bytes()

    def check_views(self, status):
        disputed = status == 'disputed'
        deleted = status == 'deleted'
        hits = gc.search(ROOM, 'Sharedword')
        self.assertCountEqual([r['message_id'] for r in hits], [44] if deleted else [41, 44])
        for hit in hits:
            self.assertEqual(bool(hit.get('disputed')), disputed and hit['message_id'] == 41)
            self.assertIn('Ordinary' if hit['message_id'] == 44 else
                          'ArchiveWitness' if disputed else 'NewConfirmed', hit['text'])
        ordinary = gc.message_text(ROOM, message_id=44)
        self.assertIn('Ordinary', ordinary)
        self.assertNotIn(gc.DISPUTED, ordinary)
        card = gc.message_text(ROOM, message_id=41)
        self.assertEqual(gc.DISPUTED in card, disputed)
        self.assertIn('ArchiveWitness' if disputed else 'message deleted' if deleted else 'NewConfirmed', card)

        tape = self.cut()
        self.assertTrue(tape['complete'])
        self.assertEqual(tape['compact_ids']['44'], self.normal['id'])
        expected = ['Ordinary', 'EarlierLife', 'ArchiveWitness'] if disputed else [
            'Ordinary', 'deleted #41' if deleted else 'NewConfirmed']
        self.assertEqual(len(tape['rows']), len(expected))
        for token in expected:
            row, = [r for r in tape['rows'] if token in r['line']]
            warning = disputed and token != 'Ordinary'
            self.assertEqual(bool(row.get('disputed')), warning)
            for field in ('line', 'role_line'):
                self.assertIn(token, row[field])
                self.assertEqual(gc.DISPUTED in row[field], warning and token == 'ArchiveWitness')
                if warning and token == 'EarlierLife':
                    self.assertIn('Запись подтверждена в Life.', row[field])
                    self.assertIn('Не считать действующей договорённостью', row[field])
            if warning:
                self.assertFalse(row['self'])
                if token == 'EarlierLife':
                    self.assertEqual(row['source']['id'], self.old['id'])
                else:
                    self.assertTrue(row['archive_only'])
        if disputed:
            self.assertNotIn('41', tape['compact_ids'])
        else:
            self.assertFalse(gc.search(ROOM, 'ArchiveWitness'))
            # Check the entire wake, including held/residual receipts, not only rendered lines.
            for token in ('EarlierLife', 'ArchiveWitness', gc.DISPUTED):
                self.assertNotIn(token, str((hits, card, tape)))

    def migrate_and_return(self, *, delete=False):
        result = svc.maintain('migrate-preserving')
        self.assertEqual(result['dated']['unconfirmed'], 1)
        with svc.service() as store:
            self.assertIsNotNone(store)
            if delete:
                self._delete(41, ts=150)  # Life only: the archive still ends in the disputed edit for #41.
            self.check_views('deleted' if delete else 'disputed')
        self.assertEqual(svc.maintain('rollback')['mode'], 'legacy')
        with svc.service() as store:
            self.assertIsNone(store)
            for _ in range(2):  # First read and reuse of the file epoch must agree.
                self.check_views('deleted' if delete else 'disputed')
        self.assertEqual(self.path.read_bytes(), self.raw)

    def test_life_only_deletion_before_return(self):
        self.migrate_and_return(delete=True)

    def test_after_return_fts_revalidates_the_same_archive_and_label(self):
        import memory_fts as fts
        self.migrate_and_return()
        opts = dict(base=self.tmp, memory_dir=life.MEM_DIR)
        with svc.service():
            fts.rebuild(**opts)
            hits = fts.search('ArchiveWitness', **opts)
            self.assertTrue(any(gc.DISPUTED in r['text'] and 'ArchiveWitness' in r['text'] for r in hits))
            auto = lambda: fts.search('ArchiveWitness', purpose='automatic', **opts)
            self.assertIn('ArchiveWitness', str(auto()))
            self._delete(41, ts=150)
            self.assertNotIn('ArchiveWitness', str(auto()))
            self.assertNotIn('ArchiveWitness', str(fts.search('ArchiveWitness', **opts)))
            fts.rebuild(**opts)
            self.assertNotIn('ArchiveWitness', str(fts.search('ArchiveWitness', **opts)))
            self.assertTrue(fts.search('Ordinary', **opts))

    def test_both_recall_paths_label_life_and_drop_deleted_in_warm_cache(self):
        import memory_fts as fts
        from forks_file_view import LIFE_NOTICE
        self.migrate_and_return()
        opts = dict(base=self.tmp, memory_dir=life.MEM_DIR, limit=1)
        with svc.service():
            fts.rebuild(base=self.tmp, memory_dir=life.MEM_DIR)
            for purpose in ('explicit','automatic'):
                hit, = fts.search('EarlierLife', purpose=purpose, **opts)
                self.assertIn(LIFE_NOTICE + 'Николай: Sharedword EarlierLife', hit['text'])
                self.assertNotIn(gc.DISPUTED, hit['text'])
                self.assertIn(gc.DISPUTED, fts.search('ArchiveWitness', purpose=purpose, **opts)[0]['text'])
            self._delete(41,ts=150)
            for refresh in (False, True):
                if refresh:
                    fts.rebuild(base=self.tmp, memory_dir=life.MEM_DIR)
                for purpose in ('explicit','automatic'):
                    for query in ('EarlierLife', 'ArchiveWitness'):
                        self.assertFalse(fts.search(query,purpose=purpose,**opts))
                    if refresh:
                        self.assertIn('Ordinary',fts.search('Ordinary',purpose=purpose,**opts)[0]['text'])

    def test_tolerant_day_cannot_certify_absence_of_deletion(self):
        self.migrate_and_return(delete=True)
        path, = [p for p in life.EVENTS_DIR.glob('*.jsonl') if b'41:delete' in p.read_bytes()]
        path.write_bytes(path.read_bytes().replace(b'41:delete',b'\xff1:delete'))
        life._lookup_events(native_id=41)
        with self.assertRaises(UnicodeError):
            gc.search(ROOM,'ArchiveWitness')

    def test_missing_receipt_and_lease_never_look_like_empty_pins(self):
        self.migrate_and_return(delete=True)
        for name in ('forks.service','forks.dated.json'):
            (life.MEM_DIR/'.state'/name).unlink()
        with self.assertRaises(RuntimeError), svc.service():
            self.fail('incomplete file return was admitted')
        with self.assertRaises(RuntimeError):
            gc.search(ROOM,'ArchiveWitness')

    def test_deleted_top_hit_does_not_displace_neighbor(self):
        self.edit(41, 'Sharedword Sharedword ArchiveWitness', stamp=110)
        svc.maintain('migrate-preserving')
        with svc.runner():
            self._delete(41, ts=150)
            self.assertEqual([h['message_id'] for h in gc.search(ROOM,'Sharedword',limit=1)], [44])

    def test_file_summary_and_draft_cannot_treat_pin_as_confirmed(self):
        child = self._compact([self.old], summary='FormerDecl')
        life._write_compact(ROOM, {'summary':'ParentDecl'}, tier=2, depth=2,
            source_events=[], source_compacts=[child['id']], event_count=1, continued=False,
            first_ts=self.old['ts'], last_ts=self.old['ts'])
        svc.maintain('migrate-preserving')
        svc.maintain('rollback')
        with svc.service():
            tape = self.cut()
            self.assertIn('ParentDecl', tape['summary'])
            self.assertIn(gc.DISPUTED.rstrip(), tape['summary'])
            self.assertNotIn('ParentDecl', str(life.group_compact_prepare(ROOM, 44, 44)))
            self._delete(41, ts=150)
            self.assertNotIn('ParentDecl', str(self.cut()))

    def test_card_and_search_disclose_which_half_is_recorded(self):
        self.migrate_and_return()
        with svc.service():
            self.assertEqual(gc.search(ROOM,'ArchiveWitness')[0]['life_relation'], 'other')
            for text in (gc.message_text(ROOM,message_id=41),
                         gc.describe(ROOM,action='search',query='ArchiveWitness')):
                self.assertIn('В Life подтверждена другая версия', text)
            self.assertFalse(life.group_compact_prepare(ROOM,41,44)['ok'])
            self.assertTrue(life.group_compact_prepare(ROOM,44,44)['ok'])

    def test_life_only_deletion_after_return_retires_frozen_dispute(self):
        self.migrate_and_return()
        with svc.service():
            self._delete(41, ts=150)
            self.check_views('deleted')
        self.assertEqual(self.path.read_bytes(), self.raw)

    def test_dispute_after_return_until_newer_confirmed_edit(self):
        self.migrate_and_return()
        with svc.service():
            self.edit(41, 'Sharedword NewConfirmed', stamp=201)
            sid, direction, line = gc.epoch_life_signature(gc.latest_message(ROOM, 41))
            life.record_message(ROOM, line, actor='Николай', direction=direction, source_id=sid,
                                is_dm=False, ts=201, dedupe_key=f'telegram:{ROOM}:{sid}:in')
            self.check_views('confirmed')
        self.assertTrue(self.path.read_bytes().startswith(self.raw))

    def test_off_is_not_a_preserving_return(self):
        hits = gc.search(ROOM, 'Sharedword')
        self.assertCountEqual([r['message_id'] for r in hits], [41, 44])
        self.assertFalse(any(r.get('disputed') for r in hits))
        card = gc.message_text(ROOM, message_id=41)
        self.assertIn('ArchiveWitness', card)
        self.assertNotIn(gc.DISPUTED, card)
        tape = self.cut()
        self.assertIn('EarlierLife', str(tape['rows']))
        self.assertNotIn(gc.DISPUTED, str(tape))
        self.assertEqual(self.path.read_bytes(), self.raw)
