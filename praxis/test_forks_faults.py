"""Regression controls from the joint lab, now requiring the *corrected* voice input.

Linux, synthetic local files, no network. 'Cold' = a reopened Store, not a
flushed OS cache. None of the corrections is supplied by the query or provider.
"""
import asyncio
import datetime as dt
import json
import os
import re
import sys
import time
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import archive_repair
import forks_runtime as fr
import telegram_routes as routes
import test_group_compact_roundtrip as flow
import turns
from test_coverage_vs_current import ROOM, OTHER

ml, gc, fe, runner = flow.ml, flow.gc, flow.fe, flow.runner
QUESTION = 'Что делаем?'


@unittest.skipUnless(sys.platform == 'linux', 'Store requires POSIX locks and directory fsync')
class ForksFaults(unittest.TestCase):
    def setUp(self):
        self.flow = flow.OrdinaryGroupCompact()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.addCleanup(self.flow.tearDown)
        state = ml.MEM_DIR / '.state'
        self.enterContext(patch.multiple(turns, BASE=ml.BASE, STATE_DIR=state,
                                         PATH=state/'turns.jsonl', ARCHIVE_DIR=ml.MEM_DIR/'self',
                                         _RING=None, _FILE_LINES=0, _ARCHIVED_IDS=set()))
        self.enterContext(patch.object(archive_repair, 'BASE', ml.BASE))
        self.enterContext(patch.multiple(gc, BASE=ml.BASE, MEM_DIR=ml.MEM_DIR,
                                         STATE_DIR=state/'group_context', GROUPS_DIR=ml.MEM_DIR/'groups'))
        self.enterContext(patch.multiple(runner, _persisted_life_sources=set(),
                                         _LIFE_RECORD_LOCKS={}, _LIFE_WAITING={}))
        self.enterContext(patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off',
                                     PRAXIS_FRAME_V6='serve', PRAXIS_AUTO_RECALL_K='0',
                                     PRAXIS_EPOCH_ARCHIVE_GRACE_SEC='120'))
        self.original = self.flow._msg(1, 'SEND_42')
        self.flow._compact([self.original, self.flow._msg(2, 'ARCHIVED_B')], summary='SEND_42')
        for chat, marker in [(ROOM, 'CONTROL_OK'), (OTHER, 'NEIGHBOR_OK')]:
            self.flow._msg(3, marker, chat=chat)
            ml.record_message(chat, 'Praxis: Уточню.', actor='Praxis', direction='out',
                              source_id='4', is_dm=False, ts=4.5)
            self.flow._msg(5, QUESTION, chat=chat)
            ml.rebuild_state(chat)
            routes.observe(chat, kind='get_forum_topics_ok', message_id=1)
            self.assertEqual(routes.read_scope(chat).members, frozenset({None}))

    def voice(self, mid=5, *, chat=ROOM, present=(), absent=()):
        """Capture every system/message byte at chat(), including non-tape tiers."""
        calls = []

        def provider(role, *, messages, system, **kwargs):
            calls.append((role, json.dumps([system, messages], ensure_ascii=False)))
            return flow.agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(
                type='tool_use', id=f'close-{mid}', name='end_turn', input={'outcome': 'done'})])

        route = runner.telegram_topics.route_from_conversation_id(chat)
        with patch.object(flow, 'ROOM', chat), patch.object(runner, '_route_from_state', return_value=route), \
                patch.object(flow.agent.llm, 'chat', provider):
            _, tape = self.flow.turn(mid, QUESTION)
        self.assertEqual([role for role, _ in calls], ['voice'])
        self.assertTrue(tape['complete'])
        self.assertEqual(tape['chat'], chat)
        prompt = calls[0][1]
        controls = ('CONTROL_OK', 'NEIGHBOR_OK') if chat == ROOM else ('NEIGHBOR_OK', 'CONTROL_OK')
        lines = [r['line'] for r in tape['rows']]
        self.assertEqual(sum(controls[0] in line for line in lines), 1)
        for marker in (controls[0], *present):
            self.assertGreater(prompt.count(marker), 0, ('missing from llm.chat', marker))
        for marker in ('ARCHIVED_B', controls[1], *absent):
            self.assertEqual(prompt.count(marker), 0, ('unexpected in llm.chat', marker))
            self.assertNotIn(marker, tape['summary'])
            self.assertFalse(any(marker in line for line in lines), ('unexpected in tape', marker))
        return lines

    def corrected(self):
        lines = self.voice(present=('CANCEL_42',), absent=('SEND_42',))
        self.assertEqual(sum('CANCEL_42' in line for line in lines), 1)

    def assert_edit_count(self, expected):
        # Read the files independently of the projection, cursor and RAM caches.
        hits = [json.loads(line) for day in ml.EVENTS_DIR.glob('*.jsonl')
                for line in day.read_bytes().split(b'\n') if b'CANCEL_42' in line]
        self.assertEqual(len(hits), expected)
        if expected:
            self.assertEqual(hits[0]['chat_id'], ROOM)
            self.assertTrue(hits[0]['source_id'].startswith('1:edit:'))
            return hits[0]

    @contextmanager
    def restored(self):
        # Only a refusal *at open* permits explicit offline reconciliation.
        # An error reading a ready projection must not be rescued by the test.
        with ExitStack() as stack:
            try:
                store = stack.enter_context(fr.Store())
            except RuntimeError:
                fr.Store.rebuild(ROOM)
                store = stack.enter_context(fr.Store())
            with fr.activate(store):
                yield store

    def test_writer_at_final_import_scan(self):
        # Deliberately bypass the new writer lease. Publish valid bytes into
        # the day which SQL has just consumed, before the final source check.
        event = dict(self.original, id=ml._id('evt', 6.), ts=ml._utc_iso(6.),
                     source_id='1:edit:1', text='Николай: CANCEL_42',
                     dedupe_key=f'telegram:{ROOM}:1:edit:in')
        payload = json.dumps(event, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
        injected = False
        with fr.Store() as store:
            scan = store._scan

            def interleave(*args, **kwargs):
                nonlocal injected
                projected = store.db.execute('SELECT 1 FROM ev WHERE id=?', (self.original['id'],)).fetchone()
                if not injected and projected:
                    with ml._event_file(6.).open('ab') as out:
                        out.write(payload)
                        out.flush()
                        os.fsync(out.fileno())
                    injected = True
                return scan(*args, **kwargs)

            with patch.object(store, '_scan', interleave):
                try:
                    store.import_room(ROOM)
                except RuntimeError:
                    with self.assertRaises(RuntimeError):
                        store.check()
                    refused = True
                else:
                    refused = False
                    with fr.activate(store):
                        self.corrected()  # a successful import must ALREADY have caught up
        self.assertTrue(injected, 'the changed journal was not tested after SQL consumed it')
        self.assertEqual(self.assert_edit_count(1)['id'], event['id'])
        if refused:
            fr.Store.rebuild(ROOM)
        with fr.Store() as store, fr.activate(store):
            self.corrected()
            self.assertEqual(self.flow._edit(1, 'CANCEL_42', ts=6.)['id'], event['id'])
            self.corrected()
            self.voice(chat=OTHER, absent=('SEND_42', 'CANCEL_42'))
            self.assert_edit_count(1)

    def observe(self, mid, topic, text, **kwargs):
        self.assertTrue(gc.observe_message(peer_id=ROOM, topic_id=topic, message_id=mid,
                        sender_id=2, sender_name='Николай', reply_to_message_id=None,
                        timestamp=1., text=text, origin='live', **kwargs))

    def test_edited_fold_fts_and_very_next_voice_agree_without_restart(self):
        import forks_selection

        def search(token):
            return forks_selection.navigate(store, ROOM, action='search', query=token, mode='fts')

        with fr.Store(hint_budget=0) as store:
            store.import_room(ROOM)
            store.select(ROOM, [(self.original['id'], [])], follow_current=True)
            with fr.activate(store):
                before, = search('SEND')
                self.assertEqual(before['address'], 'life:' + self.original['id'])
                self.voice(present=('SEND_42',), absent=('CANCEL_42',))
                # The first request after the edit must agree with the manual
                # hit, without a second inbound event or a hint containing it.
                edit = self.flow._edit(1, 'CANCEL_42', ts=6.)
                after, = search('CANCEL')
                self.assertEqual((after['address'], after['text']), ('life:' + edit['id'], edit['text']))
                self.assertNotEqual(before['version'], after['version'])
                self.assertFalse(search('SEND'))
                self.corrected()
                self.assert_edit_count(1)

    def outage(self, age, *, restart=True):
        with fr.Store() as store:
            store.import_room(ROOM)
        with fr.Store() as store, fr.activate(store):
            self.voice(present=('SEND_42',), absent=('CANCEL_42',))
            before = fe.path_for(ROOM).read_bytes()
            edited = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age)
            self.observe(1, None, 'CANCEL_42', edited_at=edited, revision_order=1)
            row, = [json.loads(line) for line in gc.archive_path(ROOM).read_bytes().splitlines()]
            sid, direction, line = gc.epoch_life_signature(row)
            self.assertEqual(sid, runner._edit_revision_source_id(1, edited, text='CANCEL_42', media=''))
            self.assertEqual(fe.archive_grace_sec(), 120.)
            self.assertEqual(fe._occurrence_age(row, time.time()) < 120, age < 120)

            def record():
                return asyncio.run(runner._record_life_message_offloop(
                    ROOM, line, actor='Николай', direction=direction, source_id=sid,
                    is_dm=False, ts=edited.timestamp(), dedupe_key=f'telegram:{ROOM}:{sid}:in',
                    revision_order=1))

            # A failure BEFORE recording the Life intent leaves just the durable
            # archive as evidence. Only this edit is down; the other room works.
            append = store.append

            def fail_edit(rec, *args, **kwargs):
                if rec.get('source_id') == sid:
                    raise OSError('Life edit unavailable')
                return append(rec, *args, **kwargs)

            with patch.object(store, 'append', fail_edit):
                self.assertFalse(record())
                self.assert_edit_count(0)
                with self.assertRaises((RuntimeError, OSError)):
                    runner._group_context_frozen(ROOM, {'context_hot': 1})
                self.assertEqual(fe.path_for(ROOM).read_bytes(), before)
                self.voice(chat=OTHER, absent=('SEND_42', 'CANCEL_42'))
                self.assert_edit_count(0)
            if not restart:
                self.corrected()
                self.assert_edit_count(1)
        with fr.Store() as store, fr.activate(store):
            # No second Telegram message, redelivery or manual repair. Re-freeze
            # the existing trigger; only *after* these checks retry the producer.
            self.corrected()
            recovered = self.assert_edit_count(1)
            self.assertEqual((recovered['source_id'], recovered['text']), (sid, line))
            self.corrected()
            self.assertTrue(record())
            ml.note_message_revision(ROOM, 1, line, actor='Николай', ts=1.)
            self.corrected()
            self.assertEqual(self.assert_edit_count(1)['id'], recovered['id'])
        with fr.Store() as store, fr.activate(store):
            self.corrected()
            self.assert_edit_count(1)

    def test_archive_only_edit_fresh(self):
        self.outage(age=0)

    def test_archive_only_edit_after_grace(self):
        self.outage(age=121)

    def test_archive_only_edit_while_running(self):
        self.outage(age=0, restart=False)

    def swap(self, *, fresh_epoch):
        self.observe(15, None, 'ARCH_A_POS')
        self.observe(16, 7, 'ARCH_B_POS')
        for mid in range(17, 25):
            self.observe(mid, 7, 'FOREIGN_PADDING' * 90)
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store):
                self.voice(present=('ARCH_A_POS',), absent=('ARCH_B_POS', 'FOREIGN_PADDING'))
        # New turns remember the question, not the last recovered archive row.
        # Exercise the historical leak too: an older build could have retained
        # that row as its gist. Its original scope stamp must still protect it.
        current = json.loads(turns.PATH.read_bytes().splitlines()[-1])
        self.assertEqual(current['in'], 'Николай: ' + QUESTION)
        self.assertIn('tape_stamp', current)
        turns.record({**current, 'in': 'ARCH_A_POS'})
        prior = turns.PATH.read_bytes()
        self.assertIn('ARCH_A_POS', json.loads(prior.splitlines()[-1])['in'])
        archive = gc.archive_path(ROOM)
        stamp = archive.stat()
        old = archive.read_bytes()
        lines = old.splitlines(keepends=True)
        lines[0] = re.sub(rb'("topic_id": *)null', rb'\g<1>7', lines[0])
        lines[1] = re.sub(rb'("topic_id": *)7', rb'\g<1>null', lines[1])
        new = b''.join(lines)
        self.assertEqual([json.loads(line)['topic_id'] for line in lines[:2]], [7, None])
        self.assertNotEqual(old, new)
        self.assertEqual(len(old), len(new))
        self.assertEqual(old[-4096:], new[-4096:])
        archive.write_bytes(new)
        os.utime(archive, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        gc._KEY_CACHE.clear()
        fe._RECEIPT_CACHE = None
        turns._RING = None
        with self.restored():
            if fresh_epoch:
                self.enterContext(patch.object(fe, 'STORE', self.flow.tmp/'empty-epochs'))
            else:
                fe.flip(ROOM, 'changed copy')
            for mid in (31, 32):
                self.flow._msg(mid, QUESTION, ts=time.time())
                lines = self.voice(mid, present=('ARCH_B_POS',), absent=('ARCH_A_POS', 'FOREIGN_PADDING'))
                self.assertEqual(sum('ARCH_B_POS' in line for line in lines), 1)
            self.assertTrue(turns.PATH.read_bytes().startswith(prior))
            self.voice(chat=OTHER, absent=('ARCH_A_POS', 'ARCH_B_POS', 'FOREIGN_PADDING'))

    def test_swapped_archive_with_old_receipts(self):
        self.swap(fresh_epoch=False)

    def test_swapped_archive_with_empty_epoch_and_old_turn(self):
        self.swap(fresh_epoch=True)
