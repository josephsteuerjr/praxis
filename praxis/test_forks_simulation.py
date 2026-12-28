"""Paired offline simulation: python -B praxis_test.py -v test_forks_simulation.

Two freshly authored histories, not a second reader in a live turn. Compare the
ordered source content and roles at llm.chat, not random compact/run addresses,
clocks or the mutable last-turn notice (unverified old excerpts are withheld
by the new reader). The new hands are checked separately. No model or Telegram.
"""
from collections import defaultdict
from contextlib import contextmanager, ExitStack
from datetime import datetime
import json
import os
import sys
import unittest
from unittest.mock import patch

import archive_repair
import forks_runtime
import forks_service
import notes
import telegram_routes
import test_group_compact_roundtrip as flow
import turns
from test_coverage_vs_current import ROOM
from test_forks_navigation import call

agent, runner, life, archive = flow.agent, flow.runner, flow.ml, flow.gc
TOPIC = ROOM + '__topic__17'
OLD = 'Листопад: привезут шесть ящиков.'
COVERED = 'Листопад: остальное уже на складе.'
FIRST = 'Первый итог: шесть ящиков в пути.'
CORRECTED = 'Листопад: привезут восемь ящиков.'
SECOND = 'Второй итог: восемь ящиков в пути.'
DELETED = '[deleted #1]'
HOT = 'Груз принимают у северных ворот.'
OWN = 'Я проверю накладную.'
ANSWER = 'Проверяю адрес доставки.'
NEIGHBOR = 'Монтаж телескопа начнётся вечером.'
NEIGHBOR_OWN = 'Я найду карту неба.'
SOURCES = (OLD, COVERED, FIRST, CORRECTED, SECOND, DELETED, HOT, OWN, ANSWER,
           NEIGHBOR, NEIGHBOR_OWN)
EXTRA = {'memory_navigate', 'memory_link'}
BASE_TS = 1_700_000_000


@contextmanager
def isolated():
    group = flow.OrdinaryGroupCompact()
    group.setUp()
    with ExitStack() as stack:
        stack.callback(group.doCleanups)
        stack.callback(group.tearDown)
        state = life.MEM_DIR / '.state'
        # Use the actual namespaces transferred by enable and rollback.
        stack.enter_context(patch.object(flow.fe, 'STORE', state / 'epoch'))
        stack.enter_context(patch.multiple(turns, BASE=life.BASE, STATE_DIR=state,
            PATH=state/'turns.jsonl', ARCHIVE_DIR=life.MEM_DIR/'self',
            _RING=None, _FILE_LINES=0, _ARCHIVED_IDS=set()))
        stack.enter_context(patch.multiple(archive, BASE=life.BASE, MEM_DIR=life.MEM_DIR,
            STATE_DIR=state/'group_context', GROUPS_DIR=life.MEM_DIR/'groups'))
        stack.enter_context(patch.object(archive_repair, 'BASE', life.BASE))
        stack.enter_context(patch.object(notes, 'SCRATCH_DIR', life.MEM_DIR/'.scratch'))
        stack.enter_context(patch.multiple(runner, _recent_msgs=defaultdict(list), _pending_media={}))
        stack.enter_context(patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off',
            PRAXIS_AUTO_RECALL_K='0', PRAXIS_FORKS_HINT_CHARS='0', PRAXIS_FORKS_MINILM_DIR=''))
        telegram_routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
        yield group


@unittest.skipUnless(sys.platform == 'linux', 'POSIX service leases and directory fsync')
class GroupSimulation(unittest.TestCase):
    def record(self, mid, text, *, chat=ROOM, own=False, edit=None, delete=None):
        """Both real writers, with the exact revision receipt of the first."""
        actor = 'Praxis' if own else 'Николай'
        if delete is not None:
            receipt = {}
            self.assertTrue(archive.observe_deletion(peer_id=ROOM, message_id=mid,
                timestamp=BASE_TS + delete, origin='live', _receipt_out=receipt))
            actor = 'Telegram'
        else:
            self.assertTrue(archive.observe_message(peer_id=ROOM, message_id=mid,
                topic_id=17 if chat == TOPIC else None, timestamp=BASE_TS + mid,
                sender_id=3 if own else 2, sender_name=actor, outgoing=own,
                text=text, reply_to_message_id=None, origin='live',
                edited_at=BASE_TS + edit if edit else None, revision_order=1 if edit else None))
            receipt = archive.latest_message(ROOM, mid)
        sid, direction, line = archive.epoch_life_signature(receipt)
        stamp = float(BASE_TS + (delete or edit or mid))
        row = life.record_message(chat, line, actor=actor, direction=direction,
            source_id=sid, ts=stamp, is_dm=False, revision_order=1 if edit else None,
            dedupe_key=f'telegram:{chat}:{sid}:{direction}')
        if edit or delete:
            life.note_message_revision(chat, mid, line, actor=actor, ts=stamp)
        return row

    def ask(self, mid, expected, *, chat=ROOM, reply=False, change=None):
        query = f'Вопрос {mid}: что нового?'
        self.record(mid, query, chat=chat)
        route = runner.telegram_topics.route_from_conversation_id(chat)
        active = forks_runtime.active() is not None
        calls, sent = [], []
        # The old reader quotes its last turn globally. It can repeat the reply
        # hand in the other topic or an edit after its new recap has replaced it.
        # Only this EXACT labelled legacy receipt is outside the dialogue check.
        previous = turns.state_line(boot_ts=agent._BOOT_TS.timestamp())
        receipt = json.dumps(dict(label='latest_lived_turn', content=previous),
                             ensure_ascii=False, separators=(',', ':'))

        def bridge(destination, text, reply_to=''):
            sent.append((str(destination), text))
            self.record(mid+1, text, own=True)
            return f'Отправила → группа (chat_id={ROOM}, message_id={mid+1})'

        def provider(role, *, system, messages, tools, **kwargs):
            # Snapshot before the tool loop mutates its messages in place.
            calls.append((role, json.dumps(system, ensure_ascii=False),
                [(m['role'], json.dumps(m['content'], ensure_ascii=False)) for m in messages],
                tuple(t['name'] for t in tools if t.get('input_schema'))))
            if reply and len(calls) == 1:
                return call('say', 'reply', text=ANSWER, reply_to=f'{ROOM}/{mid}')
            return call('finish', 'end_turn', outcome='done')

        with patch.object(runner, '_route_from_state', return_value=route), \
                patch.dict(agent._TELETHON, {'reply': bridge}), patch.object(agent.llm, 'chat', provider):
            wake = runner._group_trigger_snapshot(chat, mid=mid, message_ts=float(BASE_TS + mid),
                kind='reply', addressed=True, query=query, name='Николай', sender_id=2,
                is_owner=False, known=True, family=False)
            if change:
                # The request is already queued. A mutation of a folded source
                # must reach the first dispatch, not just the next fresh wake.
                before = wake.epoch_snapshot
                self.assertIn(FIRST if change == 'edit' else SECOND, before['summary'])
                if change == 'edit':
                    self.record(1, CORRECTED, edit=mid+1)
                else:
                    self.record(1, None, delete=mid+1)
                if active:
                    self.assertFalse(runner._store_wake_current(chat, before))
                    wake, removed = runner._reselect_store_wake(chat, wake)
                    self.assertFalse(removed)
                else:
                    wake = runner._build_refreshed_group_wake(chat, wake, message_id=1,
                        deleted=change == 'delete', query=CORRECTED if change == 'edit' else None)
                self.assertIsNotNone(wake)
            tape = wake.epoch_snapshot
            self.assertTrue(tape['complete'] and not tape['held'])
            self.assertEqual('store_cut' in tape, active)
            self.assertEqual(tape['scope']['topic_id'], route.topic_id)
            self.assertFalse(tape['scope']['whole_room'])
            history, current = runner._group_dialogue(wake.turns_snapshot, exact=True)
            self.assertTrue(history and current)
            ctx = agent.ChannelContext(chat_id=chat, room_id=ROOM, principal_id=2, is_dm=False,
                known=True, addressed=True, address_kind='reply', origin_text=query,
                origin_message_id=mid, address_message_id=mid, telegram_root_group=chat == ROOM)
            with flow.fe.bind(chat, tape['anchor'], tape=tape):
                turn = agent.voice_turn_envelope(chat, wake.context_snapshot, 'Николай',
                    ctx=ctx, history=history, current_text=current)
        try:
            self.assertTrue(turn.run_id and not (turn.failed or turn.deferred or turn.text), turn)
            self.assertEqual(sent, [(ROOM, ANSWER)] if reply else [])
            self.assertEqual([c[0] for c in calls], ['voice'] * (1 + int(reply)))
            agent.run_delivery_completed(turn.run_id, silent=True)
        finally:
            flow.work_loop.release(turn.run_id)
        _, system, messages, hands = calls[0]
        self.assertIn(query, messages[-1][1])
        self.assertTrue({'reply', 'compact_prepare', 'compact_write', 'end_turn'} <= set(hands))
        self.assertEqual(set(hands) & EXTRA, EXTRA if active else set())
        # Do NOT exempt the active projection: it has to withhold unverified
        # old quotes, even from operational continuity, before provider dispatch.
        if not active and previous:
            quoted = json.dumps(receipt, ensure_ascii=False)[1:-1]
            messages = [(role, body.replace(quoted, '')) for role, body in messages]
        prompt = system + '\n' + '\n'.join(body for _, body in messages)
        if getattr(self, 'checking_map', False):
            self.assertIn('INDEX-CONTROL-27', prompt)
            warning = 'При активном SQL эта карта не обновляется. Используй её для навигации, а не как список текущих записей.'
            self.assertEqual(warning in prompt, active)
            if active:
                self.assertLess(prompt.index(warning), prompt.index('INDEX-CONTROL-27'))
        for text in set(SOURCES) - set(expected):
            self.assertNotIn(text, prompt, (mid, active, 'unexpected source', text))
        observed = []
        for role, body in messages:
            hits = [(body.index(text), text) for text in SOURCES if text in body]
            for _, text in sorted(hits):
                observed.extend([(role, text)] * body.count(text))
        self.assertEqual([text for _, text in observed], list(expected), (mid, active, observed))
        for role, text in observed:
            self.assertEqual(role, 'assistant' if text in (OWN, ANSWER, NEIGHBOR_OWN) else 'user')
        return observed, tuple(t for t in hands if t not in EXTRA)

    def simulate(self, crossing):
        frames = {}
        with isolated() as group:
            with forks_service.service() as baseline:
                self.assertIsNone(baseline)
                old = group._compact([self.record(1, OLD), self.record(2, COVERED)], summary=FIRST)
                self.record(10, HOT)
                self.record(11, OWN, own=True)
                self.record(18, NEIGHBOR, chat=TOPIC)
                self.record(19, NEIGHBOR_OWN, chat=TOPIC, own=True)
                frames['before'] = self.ask(30, [FIRST, HOT, OWN])
            if crossing:
                self.assertEqual(forks_service.maintain('enable')['mode'], 'active')
            with forks_service.service() as store:
                self.assertEqual(store is not None, crossing)
                frames['first'] = self.ask(31, [FIRST, HOT, OWN], reply=True)
                frames['topic'] = self.ask(33, [NEIGHBOR, NEIGHBOR_OWN], chat=TOPIC)
                stand = [HOT, OWN, ANSWER]
                frames['edit'] = self.ask(34, [*stand, CORRECTED], change='edit')
                draft = life.prepare_authored_fold(ROOM, compact_id=old['id'])
                self.assertEqual(draft.get('kind'), 'refresh', draft)
                sources = [r['text'] for r in draft['sources']]
                self.assertEqual(len(sources), 2)
                self.assertIn(CORRECTED, str(sources))
                self.assertIn(COVERED, str(sources))
                self.assertNotIn(OLD, str(sources))
                published = life.apply_authored_fold(ROOM, draft['selection'], SECOND)
                self.assertTrue(published['ok'] and not published['remaining_count'], published)
                frames['compact'] = self.ask(36, [SECOND, *stand])
            # Restart of the memory service and in-memory turn/epoch caches,
            # in this interpreter. No process launch and no deletion of files.
            turns._reset()
            flow.fe.reset()
            flow.fe._RECEIPT_CACHE = None
            with patch.object(agent, '_BOOT_TS', datetime.now()), forks_service.service() as reopened:
                self.assertEqual(reopened is not None, crossing)
                if crossing:
                    self.assertIsNot(reopened, store)
                frames['reopen'] = self.ask(37, [SECOND, *stand])
                frames['delete'] = self.ask(38, [*stand, DELETED], change='delete')
            if crossing:
                self.assertEqual(forks_service.maintain('rollback')['mode'], 'legacy')
            with forks_service.service() as legacy:
                self.assertIsNone(legacy)
                frames['returned'] = self.ask(40, [*stand, DELETED])
                frames['other-returned'] = self.ask(41, [NEIGHBOR, NEIGHBOR_OWN], chat=TOPIC)
            if crossing:
                # Legacy has just appended; never reuse a stale projection.
                self.assertEqual(forks_service.maintain('rebuild')['mode'], 'active')
            with forks_service.service() as again:
                self.assertEqual(again is not None, crossing)
                frames['reentry'] = self.ask(42, [*stand, DELETED])
        return frames

    def test_navigation_warning_reaches_provider_only_in_sql(self):
        with isolated(), patch.dict(os.environ, PRAXIS_FRAME_INDEX_BODY='on'), \
                patch.object(agent, 'INDEX_MD', life.MEM_DIR / 'INDEX.md'):
            agent.INDEX_MD.parent.mkdir(parents=True, exist_ok=True)
            agent.INDEX_MD.write_text('INDEX-CONTROL-27', encoding='utf8')
            self.checking_map = True
            self.record(1, HOT)
            self.record(2, OWN, own=True)
            forks_service.maintain('migrate-preserving')
            with forks_service.service():
                self.ask(3, [HOT, OWN])
            forks_service.maintain('rollback')
            with forks_service.service():
                self.ask(4, [HOT, OWN])

    def test_first_inputs_across_cut_and_return(self):
        control = self.simulate(False)
        crossed = self.simulate(True)
        self.assertEqual(control.keys(), crossed.keys())
        for phase, frame in control.items():
            with self.subTest(phase=phase):
                self.assertEqual(frame, crossed[phase])
