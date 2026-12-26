"""Zero-debounce pass ownership across the group receipt boundary."""
import asyncio
from collections import defaultdict
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ):
    import mtproto_runner as r


class Rearm(unittest.IsolatedAsyncioTestCase):
    chat = "-100123"

    def wake(self, mid):
        return r.GroupWake(
            message_id=mid, message_ts=float(mid), kind="name", speaker="fixture",
            sender_id=112, owner=False, known=True, family=False,
            context_snapshot="test", reply_targets_snapshot=(), media_snapshot=(),
            query="test", epoch_snapshot={})

    async def asyncSetUp(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.seen = []
        self.initial = None
        self.tasks = set()
        self.calls = []
        self.fail = False
        self.queued = False

        async def persist():
            # Opening snapshots are immediate. Hold only the first post-commit
            # snapshot, like a slow disk, so the successor really can interleave.
            if asyncio.current_task() is self.initial and r._group_wakes_consumed:
                self.started.set()
                await self.release.wait()
                self.calls.append("persisted")
            return True

        async def voice(*args, ctx, **kwargs):
            self.seen.append(ctx.origin_message_id)
            if self.queued and ctx.origin_message_id == 101:
                r._group_wakes[self.chat] = self.wake(102)
            return SimpleNamespace(deferred=False, failed=self.fail, retry_media=False,
                                   run_id="", text="", outbound=())

        self.enterContext(patch.multiple(
            r, _ONE_MIND=r._OneMind(), _WAITING_CHATS=r.service_turns.WaitingChats(),
            _FOCUS_YIELD=None, _EXPECT_DISCONNECT=asyncio.Event(), _SHUTDOWN=asyncio.Event(),
            _MODERATION_PRIORITY_PENDING=False, _MODERATION_QUEUED=False,
            _group_wakes={self.chat: self.wake(101)}, _group_wakes_waiting={},
            _group_wakes_consumed={}, _active_addressed_inboxes={}, _resuming_group_keys=set(),
            _last_pass=defaultdict(float), _pending_media={}, _missed={}, _passing=set(),
            _debounce={}, _deferred={}, _supersede_gen={},
            _meta={self.chat: dict(is_dm=False, room_policy={"cross_topics": "off"})},
            _route_from_state=Mock(return_value=SimpleNamespace(peer_id=self.chat, topic_id=None)),
            _persist_group_wake_state_offloop=persist, _wake_covered=Mock(return_value=False),
            _gate_group_wake_room_mode=Mock(return_value=("normal", "open")),
            _voice_turn_offloaded=voice, _cooldown=Mock(return_value=0),
            _maybe_compact=AsyncMock()))
        self.enterContext(patch.object(r.perception, "value", return_value=0))
        self.enterContext(patch.object(r.telegram_routes, "status_at", return_value=("false", 0)))
        self.enterContext(patch.object(r.telegram_routes, "artifacts_of", return_value=()))
        self.enterContext(patch.object(r.group_context, "orientation_bundle", return_value=""))
        self.enterContext(patch("core.notices.clear_chat",
            side_effect=lambda chat, message_ids: self.calls.append(tuple(sorted(message_ids)))))

    async def asyncTearDown(self):
        self.release.set()
        self.tasks.update(r._debounce.values())
        self.tasks.update(r._deferred.values())
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def arm(self):
        r._arm(self.chat)
        task = r._debounce[self.chat]
        self.tasks.add(task)
        return task

    async def test_handover_rearming_itself_waits_for_receipt(self):
        self.queued = True
        async with r._ONE_MIND:
            self.initial = self.arm()
            for _ in range(10):
                if self.chat in r._passing:
                    break
                await asyncio.sleep(0)
            self.assertIn(self.chat, r._passing)
            handover = asyncio.create_task(r._service_handover(
                self.initial, "night", "index", "addressed", 0))
            self.tasks.add(handover)
            await asyncio.wait_for(self.started.wait(), 3)
            successor = r._debounce[self.chat]
            self.assertIsNot(successor, self.initial)
            await asyncio.sleep(0)
            self.assertEqual(self.seen, [101])
            self.assertFalse(handover.done())
            self.assertFalse(self.initial.cancelling())
            self.release.set()
            self.assertTrue(await asyncio.wait_for(handover, 3))
            self.assertEqual(self.calls, ["persisted", (101,)])
            self.assertTrue(r._ONE_MIND.locked())
        await asyncio.wait_for(successor, 3)
        self.assertEqual(self.seen, [101, 102])
        self.assertEqual(self.calls[-1], (102,))
        self.assertFalse(r._group_wakes_consumed)
        self.assertFalse(r._group_wakes)
        self.assertFalse(r._group_settling)

    async def test_external_arrival_cannot_cancel_cleanup_or_drop_successor(self):
        self.initial = self.arm()
        await asyncio.wait_for(self.started.wait(), 3)
        self.assertIs(r._debounce[self.chat], self.initial)
        r._group_wakes[self.chat] = self.wake(102)
        successor = self.arm()
        self.assertFalse(self.initial.cancelling())
        self.release.set()
        await asyncio.wait_for(asyncio.gather(self.initial, successor), 3)
        self.assertIs(r._debounce[self.chat], successor)
        self.assertEqual(self.seen, [101, 102])
        self.assertCountEqual(self.calls, ["persisted", (101,), (102,)])
        self.assertFalse(r._group_settling)

    async def test_failed_unchanged_wake_waits_but_new_input_does_not(self):
        self.fail = True
        self.initial = self.arm()
        await asyncio.wait_for(self.initial, 3)
        retry = r._deferred[self.chat]
        self.tasks.add(retry)
        self.assertEqual(self.seen, [101])
        self.assertFalse(retry.done())
        self.assertIs(r._debounce[self.chat], self.initial)
        self.assertEqual(r._group_wakes[self.chat].message_id, 101)
        self.fail = False
        successor = self.arm()
        await asyncio.wait_for(asyncio.gather(retry, successor, return_exceptions=True), 1)
        self.assertFalse(successor.cancelled())
        self.assertIsNone(successor.exception())
        self.assertEqual(self.seen, [101, 101])
        self.assertEqual(self.calls, [(101,)])
        self.assertFalse(r._deferred)
        self.assertFalse(r._group_wakes)

    async def test_filtered_resume_view_is_not_a_new_arrival(self):
        self.fail = True
        r._resuming_group_keys.add("pending")
        original = r._group_wakes[self.chat]
        with patch.object(r, "_recheck_resumed_group", AsyncMock(return_value=self.wake(101))):
            self.initial = self.arm()
            await asyncio.wait_for(self.initial, 3)
        self.assertIs(r._group_wakes[self.chat], original)
        self.assertEqual(self.seen, [101])
        self.assertIn(self.chat, r._deferred)
        self.assertIs(r._debounce[self.chat], self.initial)
