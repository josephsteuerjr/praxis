"""A late Telegram delivery cannot turn frozen archive evidence into speech."""
import datetime as dt
import os
import unittest
from unittest.mock import AsyncMock, patch

import _sandbox
import test_forks_delayed as delayed
from test_forks_delayed import ROOM, _LiveEvent, _LiveMessage, _EditedMessage, _DeletedEvent, r
import forks_archive as archive
import forks_service as service


@unittest.skipUnless(os.name == 'posix', 'active service uses flock')
class PreservedDelivery(delayed.DeliveryFixture):
    def setUp(self):
        super().setUp()
        self.edit = _EditedMessage(41, 'HistoricalCaption')
        self.original = _LiveMessage(41, 'DelayedOriginal', mentioned=True)
        self.original.date = self.edit.date
        r.group_context.observe_message(peer_id=ROOM, topic_id=None, message_id=41,
            sender_id=10, sender_name='Alice', reply_to_message_id=77,
            timestamp=self.edit.date, edited_at=self.edit.edit_date, text=self.edit.message,
            media=r._media_tag(self.edit), origin='live')
        service.maintain('migrate-preserving')

    def assert_quiet(self, store):
        with archive.cut_guard(store, ROOM):
            self.assertEqual(store.db.execute('SELECT count(*) FROM ev WHERE peer=? AND mid=41',
                                              (ROOM,)).fetchone()[0], 0)
            self.assertFalse(store.db.execute('SELECT 1 FROM archive_receipt WHERE mid=41 '
                                              'AND (pending OR joined IS NOT NULL)').fetchone())
            self.assertTrue(archive.disputed(store.db, ROOM, 41))
        self.assertFalse(any(r._buf.values()))
        self.assertFalse(r._group_wakes or r._group_wakes_waiting)
        r.telegram_followups.LEDGER.observe_incoming.assert_not_called()
        r.telegram_followups.LEDGER.revise_response.assert_not_called()
        r._arm.assert_not_called()

    async def test_original_replay_and_archive_conflict(self):
        with service.service() as store:
            await r.on_new(_LiveEvent(self.original))
            r._seen_ids.clear()
            await r.on_new(_LiveEvent(self.original))
            r._seen_ids.clear()
            with self.assertRaisesRegex(OSError, 'archive not confirmed'):
                await r.on_new(_LiveEvent(_LiveMessage(41, 'conflict')))
            self.assertNotIn(41, r._seen_ids[ROOM])
            self.assertEqual([row['text'] for row in r.group_context.iter_records(ROOM, max_records=None)],
                             ['HistoricalCaption', 'DelayedOriginal'])
            self.assert_quiet(store)
        service.maintain('rebuild')
        with service.service() as store:
            self.assert_quiet(store)
        service.maintain('rollback')
        self.assertFalse(r.memory_life.hot_records(ROOM))

    async def test_same_edit_across_topic_change_and_catchup_as_new(self):
        with service.service() as store, patch.object(r, '_known_forum', return_value=True), \
                patch.object(r, '_catalog_for_routing', AsyncMock(return_value={77})), \
                patch.object(r, '_refresh_group_wake_context_offloop', AsyncMock()) as refresh:
            await r.on_edited(_LiveEvent(self.edit))
            self.assertEqual(store.db.execute('SELECT count(*) FROM archive_receipt WHERE mid=41').fetchone()[0], 1)
            await r.on_new(_LiveEvent(self.edit))
            self.assertTrue(archive.has_original(store, ROOM, 41, 77, 10, self.edit.message,
                                                 r._media_tag(self.edit)))
            refresh.assert_not_awaited()
            self.assert_quiet(store)

    async def test_new_edit_and_delete_do_not_unpin_old_payload(self):
        fresh = _EditedMessage(41, 'ConfirmedNewCaption')
        fresh.edit_date += dt.timedelta(seconds=1)
        with service.service() as store:
            await r.on_edited(_LiveEvent(fresh))
            self.assertIn('ConfirmedNewCaption', str(r.memory_life.hot_records(ROOM)))
            self.assertEqual(r._moderation_evidence(int(ROOM), 41)['text'], fresh.message)
            await r.on_edited(_LiveEvent(self.edit))
            await r.on_new(_LiveEvent(self.original))
            self.assertEqual(store.db.execute('SELECT count(*) FROM ev WHERE mid=41').fetchone()[0], 1)
            await r.on_deleted(_DeletedEvent([41]))
        with service.service() as store:
            await r.on_edited(_LiveEvent(self.edit))
            self.assertEqual(store.db.execute('SELECT count(*) FROM ev WHERE mid=41').fetchone()[0], 2)
            self.assertEqual([row['source_id'] for row in r.memory_life.hot_records(ROOM)], ['41:delete'])
            self.assertEqual(r._moderation_evidence(int(ROOM), 41)['kind'], 'deletion')
            r._arm.assert_not_called()
        service.maintain('rollback')
        self.assertEqual([row['source_id'] for row in r.memory_life.hot_records(ROOM)], ['41:delete'])

    async def test_unreadable_pin_never_acknowledges_new_or_edit(self):
        with service.service() as store, patch.object(archive, 'was_disputed', side_effect=OSError), \
                patch.object(archive, 'preserved_edit', side_effect=OSError):
            with self.assertRaises(OSError):
                await r.on_new(_LiveEvent(self.original))
            self.assertNotIn(41, r._seen_ids[ROOM])
            with self.assertRaises(OSError):
                await r.on_edited(_LiveEvent(self.edit))
        with service.service() as store:
            self.assert_quiet(store)

    async def test_legacy_storage_rejects_redelivery_and_delayed_original(self):
        service.maintain('rollback')
        with service.service() as store:
            self.assertIsNone(store)
            await r.on_edited(_LiveEvent(self.edit))
            await r.on_new(_LiveEvent(self.original))
            self.assertFalse(r.memory_life.hot_records(ROOM))
            r._arm.assert_not_called()

    async def test_moderation_rejects_old_archive_after_life_only_delete(self):
        with service.runner():
            r.memory_life.record_message(ROOM, 'Telegram [deleted #41]: message removed',
                actor='Telegram',direction='in',source_id='41:delete',ts=200,is_dm=False)
            self.assertIsNone(r._moderation_evidence(int(ROOM),41))

    async def test_queued_moderation_does_not_wake_on_disputed_body(self):
        event = dict(id='review', kind='moderation_review',
                     payload=dict(peer_id=int(ROOM), message_id=41, sender_id=10))
        with service.service(), patch.object(r, '_MODERATION_PRIORITY_PENDING', False), \
                patch.object(r.agent.llm, 'configured', return_value=True), \
                patch('core.events.enabled', return_value=True), \
                patch('core.events.undelivered', return_value=[event]), \
                patch('core.events.bump_attempts', return_value={'review': 1}), \
                patch('core.events.mark_delivered') as delivered, patch('core.events.compact'), \
                patch.object(r.agent, 'wake_turn') as wake:
            await r._run_moderation_event_pass()
            wake.assert_not_called()
            delivered.assert_called_once_with(['review'])
