"""Synthetic pass-to-pass contention; no Telegram, model, broker or live state."""
import asyncio
from collections import defaultdict
import os
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import pre_model_timing as timing
import serverd_client as client

with patch.dict(os.environ):
    import mtproto_runner as runner


class Attention(unittest.IsolatedAsyncioTestCase):
    async def test_pass_wait_correlates_with_actual_holder_not_just_busy_period(self):
        first, second = "-100101", "-100102"
        start, release = asyncio.Event(), asyncio.Event()
        lock = runner._OneMind()
        voices = []
        now = 0.0

        async def voice(chat, *args, **kwargs):
            voices.append(chat)
            if chat == first:
                start.set()
                await release.wait()
            return SimpleNamespace(deferred=False, failed=False, retry_media=False,
                                   run_id="", text="", outbound=())

        def wake(mid):
            return runner.GroupWake(
                message_id=mid, message_ts=float(mid), kind="name", speaker="fixture",
                sender_id=112, owner=False, known=True, family=False,
                context_snapshot="test", reply_targets_snapshot=(), media_snapshot=(),
                query="test", epoch_snapshot={})

        self.enterContext(patch.multiple(
            runner, _ONE_MIND=lock, _WAITING_CHATS=runner.service_turns.WaitingChats(),
            _FOCUS_YIELD=None, _MODERATION_PRIORITY_PENDING=False, _MODERATION_QUEUED=False,
            _group_wakes={first: wake(101), second: wake(102)}, _group_wakes_waiting={},
            _group_wakes_consumed={}, _active_addressed_inboxes={}, _resuming_group_keys=set(),
            _last_pass=defaultdict(float), _pending_media={}, _missed={}, _passing=set(),
            _debounce={}, _deferred={}, _supersede_gen={}, _cooldown=Mock(return_value=0),
            _meta={chat: dict(is_dm=False, room_policy={"cross_topics": "off"})
                   for chat in (first, second)},
            _route_from_state=lambda chat: SimpleNamespace(peer_id=chat, topic_id=None),
            _persist_group_wake_state_offloop=AsyncMock(return_value=True),
            _wake_covered=Mock(return_value=False), _voice_turn_offloaded=voice,
            _gate_group_wake_room_mode=Mock(return_value=("normal", "open")),
            time=SimpleNamespace(time=time.time, perf_counter=lambda: now)))
        self.enterContext(patch.object(runner.telegram_routes, "status_at", return_value=("false", 0)))
        self.enterContext(patch.object(runner.telegram_routes, "artifacts_of", return_value=()))
        self.enterContext(patch.object(runner.group_context, "orientation_bundle", return_value=""))
        self.enterContext(patch("core.notices.clear_chat"))
        # Only the runner's measurement clock is virtual. Both real admissions
        # must take the same lock, with the second task parked on the first.
        with self.assertLogs(runner.log, level="INFO") as logs:
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                group.create_task(runner._run_pass(first))
                await start.wait()
                now = .040
                group.create_task(runner._run_pass(second))
                await asyncio.sleep(0)
                self.assertEqual(lock._parked, 1)
                self.assertEqual(voices, [first])
                now = 107.635
                release.set()
        self.assertEqual(voices, [first, second])
        self.assertTrue(lock.free_now())
        self.assertEqual(lock.generation, 1)
        a, b = [line for line in logs.output if "telegram_pass_timing" in line]
        self.assertIn("one_mind_wait_ms=0.000", a)
        self.assertIn("one_mind_wait_ms=107595.000", b)
        self.assertIn("mind_ticket=1 holder_at_request=None", a)
        self.assertIn("mind_ticket=2 holder_at_request=1", b)

    async def test_cancelled_wait_and_reserved_handoff_do_not_invent_acquisitions(self):
        lock = runner._OneMind()
        async with lock:
            cancelled = asyncio.create_task(lock.acquire())
            await asyncio.sleep(0)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            self.assertEqual(lock.ticket, 1)

            async def recipient():
                async with lock:
                    self.assertEqual(lock.ticket, 2)
            await lock.yield_to(asyncio.create_task(recipient()))
            self.assertEqual(lock.ticket, 3)
            self.assertEqual(lock.generation, 1)
        self.assertTrue(lock.free_now())
        self.assertIsNone(lock.ticket)


class StatusTiming(unittest.TestCase):
    def test_only_real_observations_are_timed_including_a_failed_attempt(self):
        # Whichever consumer calls first pays. A successful shared observation
        # is still one sample and does not add to the non-overlapping total.
        now = 0.0
        clock = SimpleNamespace(monotonic=lambda: now)

        def observe():
            nonlocal now
            if now == 0:
                now = .023
                return {"ok": False, "code": "timeout"}
            now = 4.0
            return {"ok": True}

        token = timing._SUBSTAGES.set(None)
        self.addCleanup(timing._SUBSTAGES.reset, token)
        self.addCleanup(timing._PREPARATION.reset, timing._PREPARATION.set(None))
        with patch.object(timing, "time", clock), patch.object(client, "available", return_value=True), \
             patch.object(client, "status", side_effect=observe) as status:
            meter = timing.start()
            with client.prompt_status_scope():
                self.assertIn("НЕИЗВЕСТНО", client.state_line())
                self.assertTrue(client.prompt_status()["ok"])
                now = 5.224
                self.assertTrue(client.prompt_status()["ok"])
            timing.mark(meter, "old_context")
            data = timing.payload(meter)
            self.assertEqual(status.call_count, 2)
            self.assertEqual(data["measured_total_ms"], 5224)
            self.assertEqual(data["substages_ms"]["serverd.prompt_status"], 4000)
            self.assertNotIn("substages_ms", timing.payload(meter))
