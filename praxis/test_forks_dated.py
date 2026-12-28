"""Fresh staging only: never apply a historical choice to later traffic."""
import json
import os
import unittest
from unittest.mock import patch

import forks_archive as ar
import forks_dated as dated
import forks_service as svc
import group_context as gc
import memory_life as life
from test_coverage_vs_current import Base, ROOM
from test_forks_events import event, GROUP


@unittest.skipUnless(os.name == 'posix', 'offline migration')
class Dated(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=life.BASE, MEM_DIR=life.MEM_DIR,
            GROUPS_DIR=life.MEM_DIR/'groups', STATE_DIR=life.MEM_DIR/'.state/group_context', _KEY_CACHE={}))

    def archive(self, mid, stamp=100, topic=None):
        gc.observe_message(peer_id=ROOM, topic_id=topic, message_id=mid, sender_id=2,
            sender_name='Ann', reply_to_message_id=None, timestamp=1, edited_at=stamp,
            text='Sunday', origin='live')

    def seed(self):
        self._msg(1, 'previous')
        self.archive(1)
        self._msg(2, 'before')
        self.archive(2)
        self._delete(3, ts=102)
        gc.observe_deletion(peer_id=ROOM, message_id=3, timestamp=100,
                            sender_name='Ann', origin='live')
        self._delete(4, ts=103)
        self._delete(4, chat=ROOM+'__topic__17', ts=104)
        path = life.EVENTS_DIR/'2026-12-26.jsonl'
        with path.open('ab') as f:
            for row in [event(2,'81:edit:a'),event(1,'81:edit:b')]:
                f.write((json.dumps(row)+'\n').encode())
        return {p:p.read_bytes() for p in life.EVENTS_DIR.glob('*.jsonl')}

    def test_dated_round_trip(self):
        original = self.seed()
        with patch.object(ar,'_replay',side_effect=AssertionError):
            result = svc.maintain('migrate-dated')
            self.assertEqual(result['dated'],dict(tie=1,archive=2,deleted=1,mirrors=1))
            self.assertTrue(all(p.read_bytes().startswith(raw) for p,raw in original.items()))
            with svc.service() as store, ar.cut_guard(store, ROOM):
                self.assertEqual([r['line'] for r in life.hot_records(GROUP)], ['A: 2'])
                self.assertIn('Sunday', ar._winner(store.db,(ROOM,2))[0]['text'])
                self.assertIn('Sunday',ar._winner(store.db,(ROOM,1))[0]['text'])
                rows = ar.batch(store,ROOM,None,None,True,in_scope=lambda _:True)['occurrences']
                self.assertFalse(rows)
                self._edit(2,'later',ts=201)
                self._delete(1, ts=202)
            svc.maintain('rebuild')
            with svc.service() as store, ar.cut_guard(store,ROOM):
                self.assertEqual([r['line'] for r in life.hot_records(GROUP)], ['A: 2'])
                self.assertFalse(ar.batch(store,ROOM,None,None,True,in_scope=lambda _:True)['occurrences'])
                self.assertIn('later',ar._winner(store.db,(ROOM,2))[0]['text'])
            svc.maintain('rollback')
            self.assertEqual([r['line'] for r in life.hot_records(GROUP)], ['A: 2'])
            self.assertTrue(any('later' in r['line'] for r in life.hot_records(ROOM)))
            self.assertTrue(any('deleted #4' in r['line'] for r in life.hot_records(ROOM)))
            self.assertFalse(any('Sunday' in r['line'] for r in life.hot_records(ROOM)))
            svc.maintain('rebuild')
            with self.assertRaises(RuntimeError):
                svc.maintain('migrate-dated')

    def test_later_failure_still_requires_recovery(self):
        self.seed()
        svc.maintain('migrate-dated')
        with svc.service():
            self.archive(7)
        svc.maintain('rebuild')
        with self.assertRaisesRegex(RuntimeError,'archive revisions'):
            svc.maintain('rollback')
        with svc.service() as store, ar.cut_guard(store,ROOM):
            self.assertIn('Sunday', ar._winner(store.db,(ROOM,7))[0]['text'])
            self.assertIn('Sunday',ar._winner(store.db,(ROOM,1))[0]['text'])

    def test_real_archive_dates_beat_arrival_and_do_not_prevent_newer_edits(self):
        self._edit(42,'earlier edit',ts=50)  # the original has not arrived yet
        self._msg(43,'previous')
        self.archive(42)
        self.archive(43)
        svc.maintain('migrate-dated')
        with svc.service() as store:
            for mid,stamp in [(42,90),(43,110)]:
                gc.observe_message(peer_id=ROOM, topic_id=None, message_id=mid, sender_id=2,
                    sender_name='Ann', reply_to_message_id=None, timestamp=1, edited_at=stamp,
                    text='NewlyReceived', origin='live')
        # Restart before the interrupted archive writes are repaired.
        with svc.service() as store, ar.cut_guard(store,ROOM):
            self.assertIn('Sunday',ar._winner(store.db,(ROOM,42))[0]['text'])
            self.assertIn('NewlyReceived',ar._winner(store.db,(ROOM,43))[0]['text'])
            self._msg(42,'late original',ts=1)
            self.assertNotIn('late original',str(life.hot_records(ROOM)))
        svc.maintain('rebuild')
        svc.maintain('rollback')
        self.assertEqual([r['line'].split()[-1] for r in life.hot_records(ROOM)],['Sunday','NewlyReceived'])

    def test_different_bytes_same_id_do_not_recover(self):
        self._msg(1,'previous')
        self.archive(1)
        svc.maintain('migrate-dated')
        day, = life.EVENTS_DIR.glob('*.jsonl')
        self.assertIn(b'Sunday',day.read_bytes())
        day.write_bytes(day.read_bytes().replace(b'Sunday',b'Monday'))
        with self.assertRaisesRegex(RuntimeError,'Life evidence'):
            svc.maintain('rebuild')

    def test_proof_not_optional(self):
        self.seed()
        svc.maintain('migrate-dated')
        path = life.MEM_DIR/'.state'/dated.NAME
        path.write_bytes(path.read_bytes()+b' ')
        with self.assertRaisesRegex(RuntimeError,'receipt'):
            with svc.service():
                self.fail('changed receipt')

    def test_rebuild_after_loss_of_conversion_refuses(self):
        original = self.seed()
        svc.maintain('migrate-dated')
        for path, raw in original.items():
            path.write_bytes(raw)
        with self.assertRaisesRegex(RuntimeError, 'Life evidence'):
            svc.maintain('rebuild')
        with self.assertRaises(RuntimeError), svc.service():
            self.fail('missing dated row was ignored')

    def test_no_cross_topic_or_tampered_edit(self):
        self._msg(2, 'old')
        self.archive(2, topic=17)
        with self.assertRaisesRegex(RuntimeError,'foreign place'):
            svc.maintain('migrate-dated')
        self.assertEqual(svc._mode(life.MEM_DIR),'off')

    def test_only_identical_tombstones(self):
        self._msg(3,'old')
        self._delete(3, chat=ROOM+'__topic__17', ts=104)
        with self.assertRaisesRegex(RuntimeError,'topic winners'):
            svc.maintain('migrate-dated')

    def test_legacy_deletion_even_without_origin_prevents_promotion(self):
        self.archive(42)
        gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110)
        with self.assertRaisesRegex(RuntimeError,'archive deletion'):
            svc.maintain('migrate-dated')
        self.assertEqual(svc._mode(life.MEM_DIR),'off')
        self.assertFalse(life.iter_events())

    def test_alias_keeps_actual_topic_after_narrowing(self):
        import telegram_routes as routes
        from test_forks_history import search
        alias = ROOM+'__topic__49'
        self._msg(60,'old')
        life.bind_place(ROOM,[alias])
        self.archive(60,topic=49)
        svc.maintain('migrate-dated')
        with svc.service() as store:
            routes.observe(ROOM,kind='get_forum_topics_ok',message_id=1)
            self.assertEqual(search(store,'Sunday',ROOM)['results'],[])
            self.assertEqual(len(search(store,'Sunday',alias)['results']),1)
        svc.maintain('rollback')
        self.assertEqual(life.epoch_snapshot(alias)['hot'][0]['chat'],alias)

    def test_proof_pair_loss_is_not_a_clean_legacy_cut(self):
        self.seed()
        svc.maintain('migrate-dated')
        state = life.MEM_DIR/'.state'
        (state/dated.NAME).unlink()
        (state/'forks.service').unlink()
        for action in ('verify','rebuild'):
            with self.assertRaisesRegex(RuntimeError,'archive-only'):
                svc.maintain(action)

    def test_ambiguous_unstamped_deletion_blocks_existing_speech(self):
        self._msg(42,'withdrawn',ts=200)
        gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110)
        with self.assertRaisesRegex(RuntimeError,'archive deletion'):
            svc.maintain('migrate-dated')
        self.assertEqual(svc._mode(life.MEM_DIR),'off')

    def test_old_deletion_retires_only_at_life_address(self):
        self._msg(42,'withdrawn',ts=100)
        self._msg(43,'keep',ts=101)
        gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110,topic_id=17,
                            sender_name='not for here',reply_to_message_id=222)
        self.assertEqual(svc.maintain('migrate-dated')['dated']['withdrawal'],1)
        svc.maintain('rebuild')
        with svc.runner() as store:
            current=ar._winner(store.db,(ROOM,42))[0]
            self.assertEqual(current['chat_id'],ROOM)
            self.assertEqual(current['text'],'Telegram [deleted #42]: message removed')
            self.assertEqual(life._epoch(current['ts']),110)
            self.assertFalse(life.hot_records(ROOM+'__topic__17'))
            gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=120,origin='live')
            with ar.cut_guard(store,ROOM):
                self.assertEqual(ar._winner(store.db,(ROOM,42))[0],current)
                self.assertEqual(store.db.execute('SELECT count(*) FROM archive_receipt WHERE mid=42 AND (pending OR joined IS NOT NULL)').fetchone()[0],0)
        svc.maintain('rebuild')
        with svc.runner():
            self.assertNotIn('not for here',str(life.hot_records(ROOM)))
        svc.maintain('rollback')
        self.assertNotIn('withdrawn',str(life.hot_records(ROOM)))
        self.assertIn('keep',str(life.hot_records(ROOM)))

    def test_dated_withdrawal_invalidates_old_recap(self):
        old = self._msg(42,'withdrawn',ts=100)
        self._compact([old],summary='OldRecap42')
        self.assertIn('OldRecap42',life.context_summary(ROOM))
        gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110)
        svc.maintain('migrate-dated')
        with svc.runner():
            self.assertNotIn('OldRecap42',life.context_summary(ROOM))
            self.assertIn('deleted #42',str(life.hot_records(ROOM)))
        svc.maintain('rollback')
        self.assertNotIn('OldRecap42',life.context_summary(ROOM))
        self.assertNotIn('withdrawn',str(life.hot_records(ROOM)))

    def test_deletion_mismatch_blocks_return(self):
        self._msg(42,'withdrawn')
        svc.maintain('migrate-dated')
        with svc.service():
            gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110,origin='backfill')
        for action in ('verify', 'rollback'):
            with self.assertRaisesRegex(RuntimeError,'archive deletion'):
                svc.maintain(action)
        self.assertEqual(svc._mode(life.MEM_DIR),'active')

    def test_live_deletion_survives_active_rebuild_before_first_read(self):
        self._msg(42,'withdrawn')
        svc.maintain('migrate-dated')
        with svc.service():
            gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110,origin='live')
        with patch.object(ar,'_replay',side_effect=AssertionError):
            svc.maintain('rebuild')
        with self.assertRaisesRegex(RuntimeError,'archive revisions'):
            svc.maintain('rollback')
        with svc.runner():
            self.assertNotIn('withdrawn',str(life.hot_records(ROOM)))
            self.assertIn('deleted #42',str(life.hot_records(ROOM)))
        svc.maintain('rollback')
        self.assertNotIn('withdrawn',str(life.hot_records(ROOM)))

    def test_late_edit_after_joined_deletion_remains_recoverable(self):
        self._msg(42,'withdrawn')
        svc.maintain('migrate-dated')
        with svc.service() as store:
            gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110,origin='live')
            with ar.cut_guard(store, ROOM):
                self.assertIn('deleted #42',str(life.hot_records(ROOM)))
            self.archive(42,stamp=100)
            self.assertEqual(store.db.execute('SELECT count(*) FROM archive_receipt WHERE pending=1 AND revision=1').fetchone()[0],1)
        svc.maintain('rebuild')
        with svc.runner():
            self.assertIn('deleted #42',str(life.hot_records(ROOM)))
            self.assertNotIn('Sunday',str(life.hot_records(ROOM)))
        svc.maintain('rollback')
        self.assertNotIn('Sunday',str(life.hot_records(ROOM)))

    def test_orphan_deletion_is_not_a_replay_grant(self):
        gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110)
        svc.maintain('migrate-dated')
        with svc.service():
            self.archive(42,stamp=100)
        with self.assertRaises(SystemExit) as stopped, svc.runner():
            self.fail('runner exposed edit over unjoined deletion')
        self.assertEqual(stopped.exception.code,78)
        with svc.service() as store:
            with self.assertRaisesRegex(RuntimeError,'archive deletion'), ar.cut_guard(store,ROOM):
                self.fail('late edit reached tape')
            with self.assertRaisesRegex(RuntimeError,'archive deletion'):
                self._msg(42,'delayed original')
            self.assertIsNone(ar._winner(store.db,(ROOM,42))[0])
        with self.assertRaisesRegex(RuntimeError,'archive deletion'):
            svc.maintain('rebuild')
        self.assertFalse(any(b'Sunday' in day.read_bytes() for day in life.EVENTS_DIR.glob('*.jsonl')))

    def test_no_archived_original_left_current_after_deletion(self):
        gc.observe_message(peer_id=ROOM,topic_id=None,message_id=42,sender_id=2,
            sender_name='Ann',reply_to_message_id=None,timestamp=1,text='withdrawn',origin='live')
        gc.observe_deletion(peer_id=ROOM,message_id=42,timestamp=110)
        with self.assertRaisesRegex(RuntimeError,'archive deletion'):
            svc.maintain('migrate-dated')
        self.assertEqual(svc._mode(life.MEM_DIR),'off')

    def test_multiple_edits_before_import(self):
        self._msg(42,'previous')
        for stamp in (110,100):
            gc.observe_message(peer_id=ROOM,topic_id=None,message_id=42,sender_id=2,
                sender_name='Ann',reply_to_message_id=None,timestamp=1,edited_at=stamp,
                text='Version'+str(stamp),origin='live')
        self.assertEqual(svc.maintain('migrate-dated')['dated']['archive'],2)
        svc.maintain('rollback')
        self.assertEqual([r['line'].split()[-1] for r in life.hot_records(ROOM)],['Version110'])

    def test_missing_marker_pair_does_not_authorize_legacy(self):
        import bootguard
        self.seed()
        svc.maintain('migrate-dated')
        for name in ('forks.mode','forks.service'):
            (life.MEM_DIR/'.state'/name).unlink()
        with self.assertRaisesRegex(RuntimeError,'missing forks.mode'), svc.service():
            self.fail('unproved legacy')
        with patch.object(bootguard,'BASE',life.BASE), patch.object(bootguard,'_git') as git:
            self.assertFalse(bootguard.rollback('old'))
            git.assert_not_called()

    def test_verify_legacy_checks_receipt(self):
        self.seed()
        svc.maintain('migrate-dated')
        svc.maintain('rollback')
        (life.MEM_DIR/'.state/forks.archive-only.json').unlink()
        with self.assertRaisesRegex(RuntimeError,'archive-only'):
            svc.maintain('verify')

    def test_code_only_return_checks_reader_format(self):
        import bootguard
        import forks_runtime
        from pathlib import Path
        from types import SimpleNamespace
        self.seed()
        svc.maintain('migrate-dated')
        current = Path(forks_runtime.__file__).read_bytes()
        (self.tmp/'forks_runtime.py').write_bytes(b'not valid syntax !!!')
        with patch.object(bootguard,'BASE',self.tmp), patch.object(bootguard,'_git') as git:
            git.return_value=SimpleNamespace(returncode=0,stdout='VERSION = 8\n')
            self.assertFalse(bootguard.rollback('old'))
            self.assertEqual([c.args[0] for c in git.call_args_list], ['cat-file','show'])
            git.return_value.stdout=current.decode()
            self.assertTrue(bootguard.rollback('new'))
            git.assert_called_with('reset','--hard','new')
