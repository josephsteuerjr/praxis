"""Real Telegram admission through the voice boundary; no Telegram or provider."""
import asyncio
import contextlib
import datetime as dt
import os
import threading
import unittest
from collections import defaultdict, deque
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import _sandbox  # redirect before importing the runner, including plain unittest
from test_deep_group_context import TempGroupMemory, runner as r

DM = '821025'
GROUP = '-100821025'
OLD = 'Send the draft to Alice'
NEW = 'Keep the draft private'


def event(chat, mid, text, date, edit=None):
    peer = NS(forum=False, participants_count=3)
    sender = NS(id=int(DM), first_name='Ada', is_self=False, bot=False)
    msg = NS(id=mid, message=text, date=date, edit_date=edit, out=False,
             reply_to=None, reply_to_msg_id=None, is_reply=False, mentioned=chat == GROUP)
    return NS(chat_id=int(chat), chat=peer, is_private=chat == DM, is_group=chat == GROUP,
              sender_id=sender.id, out=False, message=msg, get_chat=AsyncMock(return_value=peer),
              get_sender=AsyncMock(return_value=sender))


class EditBurst(TempGroupMemory, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(seconds=3)
        self.voice = Mock(return_value=NS(text='', outbound=(), failed=False,
                                          deferred=False, retry_media=False, run_id=''))
        self.enterContext(patch.dict(os.environ, PRAXIS_DIALOGUE_ROLES='1', PRAXIS_KEAT_CAPTURE='off'))
        self.enterContext(patch.multiple(
            r, OWNER_ID=int(DM), client=NS(action=lambda *_: contextlib.nullcontext()),
            _under_tests=lambda: False, _maybe_compact=AsyncMock(), _debounce_delay=lambda: 0,
            _cooldown=lambda *a, **k: 0, _ONE_MIND=r._OneMind(), _MODERATION_PRIORITY_PENDING=False,
            _GROUP_WAKE_RECOVERY_DONE=None, _FOCUS_YIELD=None, _INFLIGHT_NEW_MESSAGES={},
            _revision_reception_counter=0, _revision_reception_orders={}, _revision_order_by_chat_source={},
            _LIFE_RECORD_LOCKS={}, _meta={}, _debounce={}, _deferred={}, _passing=set(),
            _dm_lock_waiters={}, _dm_rearm=set(), _supersede_gen={}, _last_pass=defaultdict(float),
            _group_wakes={}, _group_wakes_waiting={}, _group_wakes_consumed={}, _group_settling=set(),
            _active_addressed_inboxes={}, _GROUP_WAKE_STATE_GENERATION=0, _GROUP_WAKE_STATE_WRITTEN=0,
            _chat_desc={}, _entity_cache={}, _seen_ids=defaultdict(deque), _pending_media=defaultdict(deque),
            _recent_msgs=defaultdict(deque), _recent_senders=defaultdict(deque)))
        self.enterContext(patch.object(r.agent, 'voice_turn_envelope', self.voice))
        self.enterContext(patch.object(r.rooms, 'is_allowed', return_value=True))
        self.enterContext(patch.object(r.rooms, 'effective_mode', return_value='normal'))
        self.enterContext(patch.object(r.frame_epoch, 'room_enabled', return_value=False))
        self.enterContext(patch.object(r.telegram_contacts, 'observe'))
        self.enterContext(patch.object(r.work_cases, 'enabled', return_value=False))
        self.enterContext(patch.object(r, '_keat_group_user_principal', return_value=None))
        self.addAsyncCleanup(self.drain)

    async def drain(self):
        tasks = [*r._debounce.values(), *r._deferred.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_six_edits_then_new_overtaken_by_its_own_edit(self):
        early = self.now - dt.timedelta(minutes=1)
        for mid in range(1, 7):
            r.memory_life.record_message(DM, f'Ada: before {mid}', actor='Ada', is_dm=True,
                                         source_id=str(mid), ts=early.timestamp() + mid)
        r.memory_life.record_message(DM, 'Praxis: ready', direction='out', actor='Praxis',
                                     is_dm=True, source_id='90', ts=self.now.timestamp() - 2)
        arrived = asyncio.Queue()

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                arrived.put_nowait(asyncio.current_task())
                return await super().acquire()

        r._LIFE_RECORD_LOCKS[DM] = ObservedLock()
        release = threading.Event()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        record = r.memory_life.record_message
        writes = []

        def gated(*args, **kw):
            writes.append(str(kw['source_id']))
            if len(writes) == 1:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(30):
                    raise TimeoutError('test did not release first life writer')
            return record(*args, **kw)

        tasks = []

        async def queue(handler):
            task = asyncio.create_task(handler)
            tasks.append(task)
            self.assertIs(await asyncio.wait_for(arrived.get(), 5), task)

        with patch.object(r.memory_life, 'record_message', gated), patch.object(
                r.memory_life, 'record_edit_batch', wraps=r.memory_life.record_edit_batch) as batches:
            try:
                for mid in range(1, 7):
                    await queue(r.on_edited(event(DM, mid, f'after {mid}', early + dt.timedelta(seconds=mid),
                                                  early + dt.timedelta(seconds=20 + mid))))
                    if mid == 1:
                        await asyncio.wait_for(entered.wait(), 5)
                await queue(r.on_new(event(DM, 91, OLD, self.now)))
                pending = r._INFLIGHT_NEW_MESSAGES[DM, 91]
                self.assertEqual(pending['chat_id'], DM)
                await queue(r.on_edited(event(DM, 91, NEW, self.now, self.now + dt.timedelta(seconds=1))))
                self.assertEqual(pending['revision']['text'], NEW)
                self.assertEqual(len(writes), 1)
                self.assertNotIn(DM, r._debounce)
                self.voice.assert_not_called()
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), 30)
        batches.assert_called_once()
        self.assertEqual(len(batches.call_args.args[1]), 5)
        await asyncio.wait_for(r._debounce[DM], 10)
        self.assertEqual([s.split(':')[0] for s in writes], ['1','2','3','4','5','6','91','91'])
        self.assertEqual(writes[6], '91')
        self.assertTrue(writes[7].startswith('91:edit:'))
        self.assertEqual(r._supersede_gen[DM], 1)
        self.assertNotIn(DM, r._deferred)
        self.voice.assert_called_once()
        (chat, last_n, speaker), kw = self.voice.call_args
        ctx = kw['ctx']
        self.assertEqual((chat, speaker, ctx.origin_message_id, ctx.origin_text), (DM, 'Ada', 91, NEW))
        self.assertEqual(tuple(ctx.reply_targets), ((91, 'Ada', NEW),))
        for text in (last_n, kw['current_text']):
            self.assertEqual(text.count(NEW), 1, text)
            self.assertNotIn(OLD, text)
        self.assertNotIn(OLD, str(kw['history']))
        rows = r.memory_life.iter_events(chat_id=DM, kinds={'conversation_message'}, strict=True)
        self.assertCountEqual([str(row['source_id']) for row in rows],
                              [str(mid) for mid in range(1, 7)] + ['90'] + writes)

    async def enqueue_three(self):
        lock = r._LIFE_RECORD_LOCKS.setdefault(DM, asyncio.Lock())
        async with lock:
            tasks = []
            for mid in (11, 12, 13):
                sid = f'{mid}:edit:1'
                tasks.append(asyncio.create_task(r._record_life_message_offloop(
                    DM, f'Ada: new {mid}', actor='Ada', direction='in', source_id=sid,
                    is_dm=True, ts=mid, dedupe_key=f'telegram:{DM}:{sid}:in', _projection_out={})))
            await asyncio.sleep(0)
            self.assertEqual(len(r._LIFE_WAITING[lock]), 3)
        return tasks

    async def test_batch_limit_preserves_the_remainder(self):
        with patch.object(r, '_EDIT_BATCH_SIZE', 2), patch.object(
                r.memory_life, 'record_edit_batch', wraps=r.memory_life.record_edit_batch) as batches:
            self.assertEqual(await asyncio.gather(*await self.enqueue_three()), [True]*3)
        batches.assert_called_once()
        self.assertEqual(len(batches.call_args.args[1]), 2)
        self.assertEqual([item['source_id'] for item in r.memory_life.hot_records(DM)],
                         ['11:edit:1', '12:edit:1', '13:edit:1'])

    async def test_failed_edit_cannot_drop_its_neighbors(self):
        real = r.memory_life._append_record
        def fail_one(row):
            if row.get('source_id') == '12:edit:1':
                raise OSError('one bad append')
            real(row)
        with patch.object(r.memory_life, '_append_record', fail_one):
            self.assertEqual(await asyncio.gather(*await self.enqueue_three()), [True, False, True])
        self.assertFalse(r._life_source_persisted(DM, '12:edit:1'))
        self.assertEqual([i['source_id'] for i in r.memory_life.rebuild_state(DM)['hot']],
                         ['11:edit:1', '13:edit:1'])
        self.assertEqual(await asyncio.gather(*await self.enqueue_three()), [True]*3)
        self.assertEqual(len(r.memory_life.iter_events(chat_id=DM, strict=True)), 3)

    async def test_cancelled_batch_drains_before_next_write(self):
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        real = r.memory_life.record_edit_batch
        def hold(*args):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(10):
                raise TimeoutError('hold')
            return real(*args)
        with patch.object(r.memory_life, 'record_edit_batch', hold):
            tasks = await self.enqueue_three()
            try:
                await asyncio.wait_for(started.wait(), 5)
                tasks[0].cancel()
                tasks[1].cancel()
                await asyncio.sleep(0)
                self.assertTrue(r._LIFE_RECORD_LOCKS[DM].locked())
                self.assertFalse(any(t.done() for t in tasks))
            finally:
                release.set()
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(all(isinstance(v, asyncio.CancelledError) for v in outcomes[:2]))
        self.assertIs(outcomes[2], True)
        self.assertNotIn(r._LIFE_RECORD_LOCKS[DM], r._LIFE_WAITING)
        self.assertEqual(len(r.memory_life.iter_events(chat_id=DM, strict=True)), 3)

    async def test_known_peer_deletion_withdraws_queued_mention(self):
        # Keep the model busy until deletion. A replacement timer is a legitimate no-op.
        await r._ONE_MIND.acquire()
        try:
            await r.on_new(event(GROUP, 92, OLD, self.now))
            self.assertEqual(r._group_wakes[GROUP].message_id, 92)
            first = r._debounce[GROUP]
            await r.on_deleted(NS(chat_id=int(GROUP), deleted_ids=[92]))
            self.assertNotIn(GROUP, r._group_wakes)
            self.assertNotIn(GROUP, r._group_wakes_waiting)
        finally:
            r._ONE_MIND.release()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(first, 5)
        if r._debounce.get(GROUP) is not first and GROUP in r._debounce:
            await asyncio.wait_for(r._debounce[GROUP], 5)
        self.assertNotIn(GROUP, r._deferred)
        self.voice.assert_not_called()
        self.assertEqual(r.group_context.latest_message(GROUP, 92)['kind'], 'deletion')
        self.assertEqual([row['source_id'] for row in r.memory_life.hot_records(GROUP)], ['92:delete'])
        self.assertNotIn(OLD, '\n'.join(r._buf[GROUP]))
