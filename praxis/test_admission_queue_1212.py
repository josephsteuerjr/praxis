"""Admission must make progress without preempting an executing turn."""
import asyncio
import threading
import os
import unittest
from unittest.mock import patch, AsyncMock, Mock
from types import SimpleNamespace

with patch.dict(os.environ):
    import mtproto_runner as runner


class Queue(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lock = runner._OneMind()
        self.owner = dict(is_dm=True, is_owner=True, sender_id=11, origin_message_id=50,
                          priority=True)
        self.defer = Mock()
        self.loop = asyncio.get_running_loop()
        self.enterContext(patch.multiple(
            runner, _ONE_MIND=self.lock, _FOCUS_YIELD=None, OWNER_ID=11,
            _MODERATION_PRIORITY_PENDING=False, _MODERATION_EVENTS_TASK=None,
            _MODERATION_TICK_FAILURES=0, _meta={"11": self.owner},
            _route_from_state=Mock(return_value=SimpleNamespace(peer_id="11", topic_id=None)),
            _passing=set(), _debounce={}, _deferred={}, _supersede_gen={}, _dm_rearm=set(), _dm_lock_waiters={}))
        self.enterContext(patch.object(runner.perception, "note_skip"))
        self.enterContext(patch("core.events.enabled", return_value=True))
        self.read = self.enterContext(patch("core.events.undelivered", return_value=[{"id": "probe"}]))
        self.enterContext(patch.object(runner.agent.llm, "configured", return_value=True))
        self.bump = self.enterContext(patch("core.events.bump_attempts",
                                            side_effect=AssertionError("premature claim")))
        self.enterContext(patch("core.events.bump_attempts_if", self.bump))
        self.enterContext(patch("core.events.next_attempts_if", self.bump))

    async def cancel(self, task):
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_real_review_queues_once_then_dm_then_no_new_forge(self):
        await self.lock.acquire()
        runner._debounce["other"] = self.loop.create_future()
        self.addCleanup(runner._debounce["other"].cancel)
        await runner._moderation_events_once()
        review = runner._MODERATION_EVENTS_TASK
        self.addAsyncCleanup(self.cancel, review)
        await asyncio.sleep(0)
        self.assertIsNotNone(review)
        self.assertEqual(self.lock._parked, 1)
        self.assertTrue(runner._MODERATION_PRIORITY_PENDING)
        await runner._moderation_events_once()
        self.assertIs(review, runner._MODERATION_EVENTS_TASK)
        with patch.object(runner, "_defer_pass", self.defer):
            order = []
            acquire = self.lock.acquire
            async def stop_at_admission():
                await acquire()
                order.append("dm")
                self.lock.release()
                raise asyncio.CancelledError
            self.lock.acquire = stop_at_admission
            dm = asyncio.create_task(runner._run_pass("11"))
            self.addAsyncCleanup(self.cancel, dm)
            await asyncio.sleep(0)
            self.defer.assert_not_called()
            self.assertEqual(self.lock._parked, 2)
            self.bump.assert_not_called()
            def drained(*args):
                order.append("review")
                return []
            self.read.side_effect = drained
            await runner._run_forge_event_pass()
            self.assertEqual(self.lock._parked, 2)
            self.lock.release()
            self.assertFalse(runner._one_mind_is_free())
            await review
            with self.assertRaises(asyncio.CancelledError):
                await dm
            self.assertEqual(order, ["review", "dm"])
            self.assertNotIn("11", runner._passing)
            self.assertFalse(runner._MODERATION_PRIORITY_PENDING)
            self.bump.assert_not_called()

    async def test_cancelled_review_can_requeue_and_disabled_source_cannot_claim(self):
        await self.lock.acquire()
        await runner._moderation_events_once()
        review = runner._MODERATION_EVENTS_TASK
        await asyncio.sleep(0)
        self.assertEqual(self.lock._parked, 1)
        await self.cancel(review)
        self.assertFalse(runner._MODERATION_QUEUED)
        self.assertTrue(runner._MODERATION_PRIORITY_PENDING)
        await runner._moderation_events_once()
        replacement = runner._MODERATION_EVENTS_TASK
        self.addAsyncCleanup(self.cancel, replacement)
        await asyncio.sleep(0)
        with patch("core.events.enabled", return_value=False):
            self.lock.release()
            await replacement
        self.assertFalse(runner._MODERATION_PRIORITY_PENDING)
        self.bump.assert_not_called()

    async def test_only_confirmed_focus_recipient_can_cross_unclaimed_priority(self):
        focus = runner._FocusYield(self.loop, "test")
        focus.native_mid = 50
        focus.offered = asyncio.Queue()
        runner._FOCUS_YIELD = focus
        runner._MODERATION_PRIORITY_PENDING = True
        await self.lock.acquire()
        with patch.object(runner, "_defer_pass", self.defer):
            for change in (dict(sender_id=7), dict(origin_message_id=49),
                           dict(is_owner=False), dict(origin_message_id=None)):
                runner._meta["11"] = dict(self.owner, **change)
                await asyncio.wait_for(runner._run_pass("11"), 1)
                self.assertTrue(focus.offered.empty())
            self.assertEqual(self.defer.call_count, 4)
            runner._meta["11"] = self.owner
            dm = asyncio.create_task(runner._run_pass("11"))
            self.addAsyncCleanup(self.cancel, dm)
            await asyncio.sleep(0)
            self.assertFalse(focus.offered.empty())
            self.assertIs(focus.offered.get_nowait(), dm)
            self.assertTrue(runner._MODERATION_PRIORITY_PENDING)
            self.assertEqual(self.lock._parked, 1)
            await self.cancel(dm)
            self.assertNotIn("11", runner._passing)
            self.lock.release()

    async def test_new_dm_debounce_supersedes_sleeping_retry_only(self):
        with patch.object(runner, "_run_pass", new_callable=AsyncMock) as admit, \
                patch.object(runner.perception, "value", return_value=0):
            runner._defer_pass("11", 0)
            retry = runner._deferred["11"]
            await asyncio.sleep(0)
            runner._arm("11")
            await asyncio.gather(retry, runner._debounce["11"], return_exceptions=True)
            self.assertNotIn("11", runner._deferred)
            admit.assert_awaited_once_with("11")

    async def test_focus_bell_supersedes_woken_retry_waiting_for_lock(self):
        await self.lock.acquire()
        runner._defer_pass("11", 0)
        old = runner._deferred["11"]
        self.addAsyncCleanup(self.cancel, old)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(self.lock._parked, 1)
        self.assertNotIn("11", runner._deferred)
        focus = runner._FocusYield(self.loop, "test")
        focus.native_mid = 51
        focus.offered = asyncio.Queue()
        runner._FOCUS_YIELD = focus
        runner._meta["11"] = dict(self.owner, origin_message_id=51)
        with patch.object(runner.perception, "value", return_value=0):
            runner._arm("11")
            new = runner._debounce["11"]
            self.addAsyncCleanup(self.cancel, new)
            self.assertIs(await asyncio.wait_for(focus.offered.get(), 1), new)
            self.assertTrue(old.cancelled())
            self.assertNotIn("11", runner._dm_rearm)
            self.assertIs(runner._dm_lock_waiters["11"], new)
            await self.cancel(new)
            self.assertNotIn("11", runner._dm_lock_waiters)
            self.lock.release()

    async def check_cancelled_holder(self, fn, work, *, fail_after_cancel=False):
        started = asyncio.Event()
        release = threading.Event()
        def worker(*a, **k):
            self.loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise AssertionError("test never released the model")
            if fail_after_cancel:
                raise RuntimeError("late worker failure")
            return []
        with patch.object(runner.agent, fn, side_effect=worker):
            holder = asyncio.create_task(work())
            self.addAsyncCleanup(self.cancel, holder)
            try:
                await asyncio.wait_for(started.wait(), 2)
                await runner._moderation_events_once()
                review = runner._MODERATION_EVENTS_TASK
                self.addAsyncCleanup(self.cancel, review)
                await asyncio.sleep(0)
                self.assertEqual(self.lock._parked, 1)
                before = self.read.call_count
                self.read.return_value = []
                holder.cancel()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertFalse(holder.done())
                self.assertTrue(self.lock.locked())
                self.assertEqual(self.lock._parked, 1)
                self.assertEqual(self.read.call_count, before)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await holder
            await review
            self.assertTrue(self.lock.free_now())

    async def test_no_review_during_cancelled_online_window(self):
        await self.check_cancelled_holder("task_window",
            lambda: runner._task_window("probe", keep_transport=True))

    async def test_no_review_during_cancelled_wake(self):
        await self.check_cancelled_holder("wake_turn", lambda: runner._wake_pass("probe"))

    async def test_no_review_during_cancelled_resume(self):
        with patch.object(runner, "_resume_failures", dict(not_before=0, ids=frozenset(), n=0)):
            await self.check_cancelled_holder("resume_durable_runs", runner._durable_resume_once)

    async def test_completed_forge_receipt_before_cancellation(self):
        self.bump.side_effect = None
        self.bump.return_value = {"probe": 1}
        with (patch.object(runner, "_focused_forge_keys", return_value=set()),
              patch.object(runner, "_FORGE_EVENT_LAST", {"ts": 0.0}),
              patch("forge._wake_load_seen", return_value=set()),
              patch("forge.mark_seen"), patch("core.events.compact"),
              patch("core.events.mark_delivered") as done):
            await self.check_cancelled_holder("forge_event_turn", runner._run_forge_event_pass)
            done.assert_called_once_with(["probe"])

    async def test_cancelled_window_cannot_restart_a_clock_on_late_failure(self):
        await self.check_cancelled_holder("task_window",
            lambda: runner._task_window("probe", keep_transport=True), fail_after_cancel=True)

    async def test_worker_failure_without_cancellation_stays_a_failure(self):
        def fail():
            raise ValueError("plain failure")
        with self.assertRaisesRegex(ValueError, "plain failure"):
            await runner._mind_worker(fail)
