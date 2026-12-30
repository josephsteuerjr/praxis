"""Two Telegram handlers competing for the same Life dedupe key; no network."""
import asyncio
from collections import defaultdict, deque
import unittest
from unittest.mock import AsyncMock, Mock, patch

import _sandbox
from test_deep_group_context import (TempGroupMemory, _LiveEvent, _LiveMessage,
                                     _EditedMessage, _DeletedEvent, runner as r)

ROOM = '-1001'


class DeliveryFixture(TempGroupMemory, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict('os.environ', PRAXIS_KEAT_CAPTURE='off'))
        self.enterContext(patch.multiple(
            r, _under_tests=lambda: False, _known_forum=lambda *a: False,
            _group_archive_enabled=lambda: True,
            _keat_group_user_principal=lambda *a: None,
            _chat_descriptor=AsyncMock(return_value={'title': 'room'}),
            _capture_typed_media=AsyncMock(return_value=(None, '')),
            _arm=Mock(), _INFLIGHT_NEW_MESSAGES={},
            _revision_reception_counter=0, _revision_reception_orders={},
            _revision_order_by_chat_source={}, _LIFE_RECORD_LOCKS={}, _meta={},
            _group_wakes={},
            _pending_media=defaultdict(deque), _recent_msgs=defaultdict(deque),
            _entity_cache={}, _seen_ids=defaultdict(deque)))
        self.enterContext(patch.object(r.rooms, 'is_allowed', return_value=True))
        self.enterContext(patch.object(r.rooms, 'effective_mode', return_value='normal'))
        self.enterContext(patch.object(r.social, 'category', return_value='known'))
        self.enterContext(patch.object(r.bufstore, 'meta_update'))
        self.enterContext(patch.object(r.telegram_contacts, 'observe'))
        self.enterContext(patch.object(r.moderation_shadow, 'observe_message'))
        self.enterContext(patch.object(r.telegram_followups, 'LEDGER', Mock(
            observe_incoming=Mock(return_value=None), revise_response=Mock(return_value=None),
            delete_response=Mock(return_value=None))))


class DelayedOriginal(DeliveryFixture):
    async def test_authoritative_empty_buffer_and_revalidation_at_dispatch(self):
        import forks_service as svc
        self.enterContext(patch.dict('os.environ', PRAXIS_FRAME_EPOCH='1',
            PRAXIS_FRAME_EPOCH_ROOMS='*', PRAXIS_FRAME_EPOCH_MAX_CHARS='0'))
        self.enterContext(patch.object(r.frame_epoch, 'STORE', self.memory / '.state/epochs'))
        self.enterContext(patch.object(r.agent, '_build_prompt_parts', return_value=()))
        self.enterContext(patch.object(r, '_should_wake', return_value=False))
        svc.maintain('enable')
        with svc.service():
            r._buf[ROOM].append('stale mirror')
            r._buffer_message_ids[ROOM].append('1')
            self.assertTrue(r._sync_buffer_from_hot(ROOM, authoritative=True))
            self.assertFalse(r._buf[ROOM])
            self.assertFalse(r._buffer_message_ids[ROOM])
            with patch.object(r.memory_life, 'hot_records', side_effect=OSError('unreadable')):
                with self.assertRaises(OSError):
                    r._sync_buffer_from_hot(ROOM, authoritative=True)
            msg = _LiveMessage(44, 'old question')
            edit = _EditedMessage(44, 'new question')
            msg.date = edit.date
            await r.on_new(_LiveEvent(msg))
            wake = r._group_trigger_snapshot(ROOM, mid=44, message_ts=msg.date.timestamp(),
                kind='mention', addressed=True, query=msg.message, name='Alice', sender_id=10,
                is_owner=False, known=True, family=False)
            self.assertTrue(r._store_wake_current(ROOM, wake.epoch_snapshot))
            await r.on_edited(_LiveEvent(edit))
            with r.frame_epoch.bind(ROOM, wake.epoch_snapshot['anchor'], tape=wake.epoch_snapshot):
                with self.assertRaisesRegex(RuntimeError, 'group memory changed'):
                    r._FirstGroupRequest(ROOM).presented()
            fresh, removed = r._reselect_store_wake(ROOM, wake)
            self.assertFalse(removed)
            self.assertIn('new question', fresh.inbound_text)
            self.assertNotIn('old question', fresh.inbound_text)
            self.assertNotEqual(fresh.revision_source_id, wake.revision_source_id)
            await r.on_deleted(_DeletedEvent([44]))
            self.assertEqual(r._reselect_store_wake(ROOM, fresh), (None, {44}))

    async def test_archive_recap_index_is_not_proof_of_original_bytes(self):
        import archive_repair as repair
        import hashlib
        import forks_service as svc
        self.enterContext(patch.object(repair, 'BASE', self.base))
        for mid in (11, 12, 13):
            self.add(ROOM, None, mid, 'long original ' * 60)
        occurrences = r.group_context.archive_occurrences(ROOM)['occurrences']
        rows = [dict(archive_occurrence=entry, disputed=True) for entry in occurrences]
        selection = repair.prepare(dict(scope={'peer_id': ROOM}, chat=ROOM, rows=rows,
            complete=True, residuals=occurrences))
        self.assertTrue(selection['ok'])
        recap = dict(selection=selection['selection'], model='test', text='Заметка',
                     stop_reason='stop', prompt_sha256='a'*64,
                     output_sha256=hashlib.sha256('Заметка'.encode()).hexdigest())
        svc.maintain('enable')
        with svc.service() as store:
            repair.commit(selection, recap)
            self.assertFalse(repair.selected_receipts(store, ROOM, occurrences[-1:]))
            self.assertEqual(len(repair.selected_receipts(store, ROOM, occurrences)), 1)
        with svc.service() as store:
            tape = dict(rows=rows)
            repair.project(tape, repair.selected_receipts(store, ROOM, occurrences))
            self.assertTrue(tape['rows'][0]['disputed'])
            self.assertIn('Заметка', tape['rows'][0]['line'])
            path = r.group_context.archive_path(ROOM)
            path.write_bytes(path.read_bytes().replace(b'long original', b'fake original', 1))
            self.assertFalse(repair.selected_receipts(store, ROOM, occurrences))

    async def compete(self, mid, *, deleted=False, delayed_wins=False, empty=False):
        # Stop after the revision has been archived but before its Life write.
        # Unlike a sequential duplicate, the delayed original can now win the key.
        entered, release = asyncio.Event(), asyncio.Event()
        writer = r._record_life_message_offloop

        async def gate(*args, **kwargs):
            if asyncio.current_task() is revision:
                entered.set()
                await release.wait()
            return await writer(*args, **kwargs)

        original = _LiveMessage(mid, 'old text')
        edit = _EditedMessage(mid, '  ' if empty else 'corrected caption\xa0')
        if empty:
            edit.photo = None
        original.date = edit.date
        if deleted:
            # The archive knows the original sender and reply, not just the id.
            self.add(ROOM, None, mid, original.message, reply=77)
        with patch.object(r, '_record_life_message_offloop', gate):
            revision = asyncio.create_task(r.on_deleted(_DeletedEvent([mid])) if deleted
                                           else r.on_edited(_LiveEvent(edit)))
            try:
                if delayed_wins:
                    await asyncio.wait_for(entered.wait(), 5)
                else:
                    release.set()
                    await revision
                await r.on_new(_LiveEvent(original))
            finally:
                release.set()
                await revision
        row = r.group_context.latest_message(ROOM, mid)
        sid, direction, line = r.group_context.epoch_life_signature(row)
        events = r.memory_life.iter_events(chat_id=ROOM, kinds={'conversation_message'}, strict=True)
        selected = [e for e in events if str(e['source_id']).split(':')[0] == str(mid)]
        self.assertCountEqual([e['source_id'] for e in selected], [str(mid), sid])
        saved, = [e for e in selected if e['source_id'] == sid]
        self.assertEqual((saved['direction'], saved['text']), (direction, line))
        self.assertEqual(saved['dedupe_key'], f'telegram:{ROOM}:{sid}:in')
        self.assertIn(line, r._buf[ROOM])
        self.assertNotIn('old text', '\n'.join(r._buf[ROOM]))
        if deleted:
            self.assertEqual(line, f'Telegram [deleted #{mid}, reply to #77]: message removed (former sender: Alice)')
        else:
            body = '[empty message after edit]' if empty else '[Изображение] corrected caption'
            self.assertEqual(line, f'Alice [edited #{mid} at {sid.split(":edit:")[1]}, reply to #77]: {body}')
            self.assertEqual(saved['meta']['revision_order'], row['revision_order'])
        r._arm.assert_not_called()

    async def test_edit_wins(self):
        await self.compete(41)

    async def test_historical_live_edit_then_original_and_delete(self):
        import forks_service as svc
        import forks_archive as archive
        msg = _LiveMessage(71, 'NeverResurrect')
        # A prior Life revision pairs the historical edit, but the original
        # itself is still delayed until after the cut.
        r.memory_life.record_message(ROOM, 'Alice: previous', actor='Alice', direction='in',
            source_id='71:edit:previous', is_dm=False, ts=msg.date.timestamp()-1)
        r.group_context.observe_message(peer_id=ROOM, topic_id=None, message_id=71,
            sender_id=10, sender_name='Alice', reply_to_message_id=None,
            timestamp=msg.date, edited_at=msg.date.timestamp()+1, text='DatedEdit', origin='live')
        svc.maintain('migrate-dated')
        with svc.service() as store:
            await r.on_new(_LiveEvent(msg))
            self.assertEqual(store.db.execute("SELECT count(*) FROM ev WHERE mid=71 AND json_extract(body,'$.source_id') LIKE '71:edit:%'").fetchone()[0],2)
            self.assertEqual(store.db.execute("SELECT count(*) FROM ev WHERE mid=71 AND json_extract(body,'$.source_id')='71'").fetchone()[0],1)
            self.assertIn('DatedEdit',str(r.memory_life.hot_records(ROOM)))
            await r.on_deleted(_DeletedEvent([71]))
            await r.on_deleted(_DeletedEvent([71]))
            self.assertNotIn('DatedEdit',str(r.memory_life.hot_records(ROOM)))
            r._arm.assert_not_called()
        with svc.service() as store, archive.cut_guard(store,ROOM):
            self.assertEqual([x['source_id'] for x in r.memory_life.hot_records(ROOM)],['71:delete'])
        svc.maintain('rollback')
        self.assertNotIn('NeverResurrect',str(r.memory_life.hot_records(ROOM)))

    async def test_original_wins_edit_key(self):
        await self.compete(42, delayed_wins=True)

    async def test_empty_edit(self):
        await self.compete(43, delayed_wins=True, empty=True)

    async def test_delete_wins(self):
        await self.compete(44, deleted=True)

    async def test_original_wins_delete_key(self):
        await self.compete(45, deleted=True, delayed_wins=True)

    async def test_sql_writes_restart_and_return(self):
        import forks_service as svc
        import forks_archive
        svc.maintain('enable')
        with svc.service():
            await self.compete(46, delayed_wins=True)
            await self.compete(47, delayed_wins=True, deleted=True)
        with svc.service() as reopened:
            with patch.object(forks_archive, '_replay', side_effect=AssertionError('not joined')), \
                    forks_archive.cut_guard(reopened, ROOM):
                self.assertEqual(reopened.db.execute(
                    'SELECT count(*) FROM archive_receipt WHERE revision AND pending').fetchone()[0], 0)
                rows = r.memory_life.hot_records(ROOM)
                self.assertEqual(len(rows), 2)
                self.assertNotIn('old text', str(rows))
        svc.maintain('rollback')
        self.assertEqual(r.memory_life.hot_records(ROOM), rows)

    async def test_true_topic_deletion_rollback(self):
        import forks_service as svc
        topic = ROOM+'__topic__77'
        r.telegram_routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
        with patch.object(r.telegram_routes, 'place_of', side_effect=lambda c: c):
            self.add(ROOM, 77, 41, 'removed', reply=77)
            r.memory_life.record_message(topic, 'Alice: removed', actor='Alice', direction='in',
                                         source_id='41', is_dm=False, ts=10)
            svc.maintain('enable')
            with svc.service():
                await r.on_deleted(_DeletedEvent([41]))
                await r.on_deleted(_DeletedEvent([41]))
                await r._flush_buffers()
                self.assertTrue(r.bufstore.path_for(topic).exists())
            with svc.service() as store:
                self.assertEqual([tuple(row) for row in store.db.execute(
                    'SELECT chat FROM ev WHERE mid=41 AND current=1')], [(topic,)])
                self.assertEqual(store.db.execute('SELECT count(*) FROM ev WHERE mid=41').fetchone()[0], 2)
            svc.maintain('rollback')
            self.assertEqual([x['source_id'] for x in r.memory_life.hot_records(topic)], ['41:delete'])
            self.assertFalse(r.bufstore.path_for(ROOM).exists())
            self.assertFalse(r.memory_life.hot_records(ROOM))
            svc.maintain('enable')
            with svc.service():
                self.assertEqual([x['source_id'] for x in r.memory_life.hot_records(topic)], ['41:delete'])

    async def test_unrouted_deletion_then_original_in_real_topic(self):
        import forks_service as svc
        topic = ROOM+'__topic__77'
        r.telegram_routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
        with patch.object(r.telegram_routes, 'place_of', side_effect=lambda c: c), \
                patch.object(r, '_known_forum', return_value=True), \
                patch.object(r, '_catalog_for_routing', AsyncMock(return_value={77})):
            svc.maintain('enable')
            with svc.service():
                await r.on_deleted(_DeletedEvent([42]))
                await r.on_new(_LiveEvent(_LiveMessage(42, 'belated-secret')))
                r._seen_ids.clear()  # reconnect: identical original, then conflicting bytes
                await r.on_new(_LiveEvent(_LiveMessage(42, 'belated-secret')))
                r._seen_ids.clear()
                with self.assertRaisesRegex(OSError, 'archive not confirmed'):
                    await r.on_new(_LiveEvent(_LiveMessage(42, 'different-secret')))
                await r._flush_buffers()
                self.assertNotIn('belated-secret', str(r.memory_life.hot_records(topic)))
                self.assertNotIn('belated-secret', str(r.memory_life.hot_records(ROOM)))
                self.assertTrue(any(row.get('topic_id') == 77 and row.get('text') == 'belated-secret'
                    for row in r.group_context.iter_records(ROOM, max_records=None)))
            svc.maintain('rollback')
            self.assertFalse(r.memory_life.hot_records(topic))
            self.assertEqual([x['source_id'] for x in r.memory_life.hot_records(ROOM)], ['42:delete'])
            svc.maintain('enable')
            with svc.service():
                self.assertFalse(r.memory_life.hot_records(topic))
                self.assertNotIn('belated-secret', r.group_context.context(ROOM, topic_id=77, limit=10))

    async def test_delayed_photo_does_not_reenter_pending_media(self):
        from types import SimpleNamespace
        await r.on_deleted(_DeletedEvent([41]))
        ref = SimpleNamespace(message_id=41, caption='deleted photo')
        with patch.object(r, '_capture_typed_media', AsyncMock(return_value=(ref, ''))):
            await r.on_new(_LiveEvent(_LiveMessage(41, 'deleted photo')))
        self.assertNotIn(ref, r._pending_media.get(ROOM, ()))

    async def test_backfill_and_phantom_buffers_are_not_edit_destinations(self):
        r.group_context.observe_message(peer_id=ROOM, topic_id=17, message_id=41,
            sender_id=10, sender_name='Alice', reply_to_message_id=None, timestamp=10,
            edited_at=20, text='different topic', origin='backfill')
        with patch.object(r, '_group_message_conversations', return_value=(ROOM+'__topic__19',)):
            await r.on_new(_LiveEvent(_LiveMessage(41, 'original')))
        rows = r.memory_life.iter_events(kinds={'conversation_message'}, strict=True)
        self.assertEqual([(x['chat_id'], x['source_id']) for x in rows], [(ROOM, '41')])
