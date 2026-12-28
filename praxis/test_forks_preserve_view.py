"""Synthetic views of pinned archive revisions, without Telegram or a model."""
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import archive_repair
import forks_service as svc
import frame_epoch as epoch
import group_context as gc
import memory_life as life
from test_coverage_vs_current import Base, ROOM


@unittest.skipUnless(os.name == 'posix', 'offline migration uses flock')
class PreservingViews(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR, _KEY_CACHE={},
            GROUPS_DIR=life.MEM_DIR/'groups', STATE_DIR=life.MEM_DIR/'.state/group_context'))
        self.enterContext(patch.multiple(epoch, STORE=self.tmp/'epochs', _RECEIPT_CACHE=None))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))

    def edit(self, mid, text, stamp=100, topic=None):
        self.assertTrue(gc.observe_message(peer_id=ROOM, topic_id=topic, message_id=mid,
            sender_id=2, sender_name='Николай', reply_to_message_id=None, timestamp=1,
            edited_at=stamp, text=text, origin='live'))

    @staticmethod
    def cut(**kwargs):
        return epoch.prepare_tape(ROOM, peer_id=ROOM, for_wake=True, **kwargs)

    def test_both_versions_marked_in_dialogue_and_manual_views_until_newer_edit(self):
        old = self._msg(41, 'OldLife')
        normal = self._msg(44, 'Ordinary')
        self.edit(41, 'ArchiveWitness')
        self.edit(42, 'UnpairedNext', stamp=120)
        self.edit(42, 'UnpairedFirst', stamp=110)
        self.edit(43, 'NeighborWitness', topic=7)
        raw = gc.archive_path(ROOM).read_bytes()
        svc.maintain('migrate-preserving')
        with svc.service(), patch.object(epoch, '_occurrence_age', return_value=1), \
                patch.object(epoch, 'archive_grace_sec', return_value=120), \
                patch.object(epoch, 'hot_scope_proven', return_value=True):
            cut = self.cut()
            self.assertEqual(cut['compact_ids'], {'44': normal['id']})
            self.assertEqual(cut['hot_scope']['shown_rows'], 2)
            self.assertEqual(len(cut['rows']), 5)
            self.assertNotIn('NeighborWitness', json.dumps(cut))
            self.assertFalse(cut['held'])
            self.assertEqual([o['row']['text'] for o in cut['residuals']],
                             ['ArchiveWitness', 'UnpairedNext', 'UnpairedFirst'])
            for row in cut['rows']:
                if row.get('source', {}).get('id') == normal['id']:
                    self.assertNotIn(gc.DISPUTED, row['line'])
                    continue
                self.assertFalse(row['self'])
                self.assertTrue(row['disputed'])
                self.assertEqual(row['line'], row['role_line'])
                if row.get('source'):
                    self.assertNotIn(gc.DISPUTED, row['line'])
                    self.assertIn('Запись подтверждена в Life.', row['line'])
                    self.assertIn('Не считать действующей договорённостью', row['line'])
                    self.assertEqual(row['source']['id'], old['id'])
                    self.assertIn('OldLife', row['line'])
                else:
                    self.assertIn(gc.DISPUTED, row['line'])
                    self.assertTrue(row['archive_only'])
            self.assertEqual(self.cut(), cut)
            with epoch.bind(ROOM, cut['anchor'], tape=cut):
                _, receipt = epoch.serve(ROOM, cut['anchor'], [])
                self.assertIn('не действующие договорённости', epoch.live_note(receipt))
            self.assertIn('NeighborWitness', json.dumps(self.cut(whole_room=True)))
            self.assertNotIn('NeighborWitness', json.dumps(self.cut()))
            self.assertTrue(gc.search(ROOM, 'ArchiveWitness')[0]['disputed'])
            self.assertFalse(gc.search(ROOM, 'ArchiveWitness', topic_id=7))
            for view in (gc.describe(ROOM, action='context'), gc.describe(ROOM, action='message', limit=41),
                         gc.describe(ROOM, action='search', query='ArchiveWitness')):
                self.assertIn(gc.DISPUTED, view)
                self.assertIn('ArchiveWitness', view)
            for query in ('', 'NeighborWitness'):
                view = gc.orientation_bundle(ROOM, current_topic=None, current_members={None},
                                             confirmed_forum=True, cross_topics='map', query=query)
                self.assertIn(gc.DISPUTED, view)
                self.assertIn('NeighborWitness', view)
            self.assertEqual(gc.archive_path(ROOM).read_bytes(), raw)
            self.assertEqual(life.hot_records(ROOM)[0]['line'], old['text'])
            self.edit(41, 'NewConfirmed', stamp=201)
            gc.observe_deletion(peer_id=ROOM, message_id=42, timestamp=202, origin='live')
            current = self.cut()
            self.assertNotIn(gc.DISPUTED, str(current))
            self.assertNotIn('OldLife', str(current))
            self.assertNotIn('ArchiveWitness', str(current))
            self.assertNotIn('Unpaired', str(current))
            self.assertIn('NewConfirmed', str(current))
            self.assertNotIn(gc.DISPUTED, gc.describe(ROOM, action='message', limit=41))
            self.assertFalse(gc.search(ROOM, 'Unpaired'))

    def test_life_only_deletion_hides_disputed_archive_in_manual_reads(self):
        self._msg(41, 'Earlier')
        self.edit(41, 'ArchiveWitness')
        svc.maintain('migrate-preserving')
        with svc.runner():
            self._delete(41, ts=150)
            self.assertFalse(gc.search(ROOM,'ArchiveWitness'))
            self.assertNotIn('ArchiveWitness',gc.message_text(ROOM,message_id=41))
            self.assertNotIn('ArchiveWitness',gc.describe(ROOM,action='context'))

    def test_covered_life_is_warned_through_parent_and_unrelated_recap_is_not(self):
        one = self._msg(41, 'StandingBefore')
        child = self._compact([one], summary='ChildRecap')
        parent = life._write_compact(ROOM, {'summary': 'ParentRecap'}, tier=2, depth=2,
            source_events=[], source_compacts=[child['id']], event_count=1, continued=False,
            first_ts=one['ts'], last_ts=one['ts'])
        self._compact([self._msg(44, 'Other')], summary='OtherRecap')
        self.edit(41, 'VersionInArchive')
        path = life.BASE / parent['path']
        before = path.read_bytes()
        svc.maintain('migrate-preserving')
        with svc.service() as store:
            first = self.cut()
            self.assertIn('ParentRecap', first['summary'])
            self.assertIn('#41: ' + gc.DISPUTED.rstrip(), first['summary'])
            self.assertIn('CURRENT RECAP]\nOtherRecap', first['summary'])
            self.assertEqual(len(first['rows']), 1)
            self.assertIn('VersionInArchive', first['rows'][0]['line'])
            with store.lock:
                self.assertEqual(epoch._disputed_folds(store.db, ROOM),
                                 {child['id']: {41}, parent['id']: {41}})
            self.edit(41, 'Resolved', stamp=300)
            second = self.cut()
            self.assertNotIn('ParentRecap', second['summary'])
            self.assertNotIn(gc.DISPUTED, str(second))
            self.assertEqual(path.read_bytes(), before)

    def test_archive_repair_inherits_dispute_without_changing_receipt(self):
        self.edit(41, 'ArchivedDispute' * 100)
        self.edit(42, 'Later')
        draft = archive_repair.prepare(self.cut())
        text = 'TechnicalRecap'
        archive_repair.commit(draft, dict(selection=draft['selection'], text=text, model='fixture',
            stop_reason='stop', prompt_sha256='a'*64, output_sha256=hashlib.sha256(text.encode()).hexdigest()))
        svc.maintain('migrate-preserving')
        with svc.service():
            cut = self.cut()
            recap, = [r for r in cut['rows'] if r.get('archive_maintenance_compact')]
            self.assertIn(gc.DISPUTED, recap['role_line'])
            self.assertIn(text, recap['line'])
            self.assertNotIn('ArchivedDispute', str(cut))
            self.assertNotIn(gc.DISPUTED, archive_repair.receipts(ROOM)[0]['body'])
            import dialogue_projection as dialogue
            import forks_freshness as freshness
            from types import SimpleNamespace
            ctx = SimpleNamespace(chat_id=ROOM, origin_message_id=None, address_message_id=None)
            with patch.object(freshness, '_route', return_value=cut['scope']), \
                    patch.object(epoch, 'room_enabled', return_value=True):
                with freshness.bind(ctx):
                    freshness.rendered(cut, None)
                    saved = freshness.evidence()
                with freshness.bind(ctx, saved=saved):
                    refreshed, _, _ = freshness.reselect(ROOM, 7000)
            archive = dialogue.archive_text(refreshed['rows'])
            self.assertIn(text, archive)
            self.assertIn(gc.DISPUTED, archive)
