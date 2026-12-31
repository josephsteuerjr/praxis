"""A revision can finish after the worker froze the wake but before publication."""
import asyncio
from unittest.mock import AsyncMock, patch

from test_forks_delayed import (DeliveryFixture, ROOM, _DeletedEvent, _EditedMessage,
                                _LiveEvent, _LiveMessage, r)


class WakeAdmission(DeliveryFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict('os.environ', PRAXIS_FRAME_EPOCH='1',
            PRAXIS_FRAME_EPOCH_ROOMS='*', PRAXIS_FRAME_EPOCH_MAX_CHARS='0'))
        self.enterContext(patch.object(r.frame_epoch, 'STORE', self.memory / '.state/epochs'))
        self.enterContext(patch.object(r.agent, '_build_prompt_parts', return_value=()))
        self.enterContext(patch.object(r, '_maybe_compact', AsyncMock()))
        self.enterContext(patch.object(r, '_group_wake_admissions', {}))
        self.install = self.enterContext(patch.object(r, '_install_group_wake', wraps=r._install_group_wake))

    async def race(self, *updates):
        original = _LiveMessage(44, 'old question', mentioned=True)
        original.date = _EditedMessage(44, '').date
        offload = asyncio.to_thread
        pending = list(updates)

        async def interleave(fn, *args, **kw):
            result = await offload(fn, *args, **kw)
            if fn is r._group_trigger_snapshot and result.message_id == 44 and pending:
                await pending.pop(0)()
            return result

        with patch.object(asyncio, 'to_thread', interleave):
            await r.on_new(_LiveEvent(original))
        self.assertFalse(pending)
        self.assertNotIn(ROOM, r._group_wake_admissions)

    async def edit(self, text='corrected'):
        msg = _EditedMessage(44, text)
        msg.photo = None
        await r.on_edited(_LiveEvent(msg))

    async def test_only_latest_edit_is_published_with_its_own_snapshot(self):
        import forks_service as svc
        svc.maintain('enable')
        with svc.service():
            await self.race(self.edit, lambda: self.edit('final question'))
            wake = r._group_wakes[ROOM]
            self.install.assert_called_once_with(ROOM, wake)
            r._arm.assert_called_once_with(ROOM)
            self.assertEqual(wake.query, 'final question')
            self.assertEqual(wake.inbound_text, wake.query)
            self.assertIn(wake.query, wake.context_snapshot)
            self.assertNotIn('old question', wake.context_snapshot)
            self.assertEqual(wake.reply_targets_snapshot, ((44, 'Alice', wake.query),))
            self.assertEqual(wake.revision_source_id, r._buffer_revision_source(ROOM, 44))
            self.assertEqual(wake.revision_order, 2)
            self.assertTrue(r._store_wake_current(ROOM, wake.epoch_snapshot))

    async def test_deleted_trigger_is_never_installed(self):
        await self.race(lambda: r.on_deleted(_DeletedEvent([44])))
        self.install.assert_not_called()
        r._arm.assert_not_called()
        self.assertNotIn(ROOM, r._group_wakes)

    async def test_withdrawal_survives_absence_of_local_buffer_tombstone(self):
        # A different Life destination owns the tombstone; this mirror is cleared.
        with patch.object(r, '_deletion_life_chats', return_value=(ROOM+'__topic__77',)):
            await self.race(lambda: r.on_deleted(_DeletedEvent([44])))
        self.assertEqual(r._buffer_revision_source(ROOM, 44), '')
        self.install.assert_not_called()
        r._arm.assert_not_called()

    async def test_newer_address_wins_during_rebuild(self):
        newer = _LiveMessage(42, 'new address', mentioned=True)
        await self.race(self.edit, lambda: r.on_new(_LiveEvent(newer)))
        self.assertEqual(r._group_wakes[ROOM].message_id, 42)
        self.install.assert_called_once()
        r._arm.assert_called_once_with(ROOM)

    async def test_failed_edit_does_not_publish_original(self):
        async def failed_edit():
            with patch.object(r, '_record_life_message_offloop', AsyncMock(return_value=False)):
                await self.edit()

        with self.assertRaisesRegex(OSError, 'persistence failed'):
            await self.race(failed_edit)
        self.install.assert_not_called()
        r._arm.assert_not_called()
        self.assertNotIn(ROOM, r._group_wake_admissions)
        self.assertNotIn(44, r._seen_ids[ROOM])
