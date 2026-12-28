"""Synthetic first-input checks, including mutable state *outside* the epoch."""
import asyncio
import datetime
import json
import os
import sys
import time
import unittest
from collections import defaultdict
from dataclasses import replace
from unittest.mock import patch

import archive_repair
import forks_runtime as runtime
import forks_selection
import notes
import telegram_routes
import test_group_compact_roundtrip as flow
import turns
from test_coverage_vs_current import ROOM

agent, runner, ml, fe = flow.agent, flow.runner, flow.ml, flow.fe
OLD, NEW = 'FIRST_FRAME_SEND_252', 'FIRST_FRAME_CANCEL_252'


class TurnSourceTests(unittest.TestCase):
    def test_exact_prefix_survives_append_but_not_replacement_or_scope_change(self):
        tape = dict(complete=True, chat=ROOM, scope={'topic_id': None}, boundary='root',
                    summary='fold', rows=[dict(line='A'), dict(line='B')], store_cut=['db', 1])
        row = turns._clip(dict(turns.begin(chat_id=ROOM, scope='group', gist_in=OLD),
                               tools=[OLD], why=OLD, note=OLD, out=OLD,
                               delivery='accepted', tape_stamp=turns.tape_stamp(tape)))
        extended = dict(tape, rows=tape['rows'] + [dict(line='C')])
        self.assertIn(OLD, turns._frame_line(row, extended))
        for changed in [dict(extended, rows=[dict(line='X'), *extended['rows'][1:]]),
                        dict(extended, summary='repaired'), dict(extended, store_cut=['db', 2]),
                        dict(extended, scope={'topic_id': 7}), {}, dict(extended, complete=False)]:
            text = turns._frame_line(row, changed)
            self.assertNotIn(OLD, text)
            self.assertIn('accepted', text)
        del row['tape_stamp']
        self.assertNotIn(OLD, turns._frame_line(row, extended))
        self.assertIn(OLD, turns._frame_line(row, None))
        self.assertIn(OLD, turns.format_line(row))


@unittest.skipUnless(sys.platform == 'linux', 'POSIX Store lease')
class StoreWakeTests(unittest.TestCase):
    def setUp(self):
        self.flow = flow.OrdinaryGroupCompact()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.addCleanup(self.flow.tearDown)
        state = ml.MEM_DIR / '.state'
        self.enterContext(patch.multiple(turns, BASE=ml.BASE, STATE_DIR=state,
                          PATH=state/'turns.jsonl', ARCHIVE_DIR=ml.MEM_DIR/'self',
                          _RING=None, _FILE_LINES=0, _ARCHIVED_IDS=set()))
        self.enterContext(patch.multiple(flow.gc, BASE=ml.BASE, MEM_DIR=ml.MEM_DIR,
                          STATE_DIR=state/'group_context', GROUPS_DIR=ml.MEM_DIR/'groups'))
        self.enterContext(patch.object(archive_repair, 'BASE', ml.BASE))
        self.enterContext(patch.object(notes, 'SCRATCH_DIR', ml.MEM_DIR/'.scratch'))
        self.enterContext(patch.dict(os.environ, PRAXIS_AUTO_RECALL_K='0'))
        self.enterContext(patch.object(flow.context_policy, 'read', return_value={
            **flow.context_policy.LEGACY, 'recent_work_chars': 1200}))
        self.flow._msg(1, 'unrelated-neighbour')
        ml.record_message(ROOM, 'Praxis: okay', actor='Praxis', direction='out',
                          source_id='2', is_dm=False, ts=2.)
        self.source = self.flow._msg(3, OLD)
        telegram_routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
        self.store = self.enterContext(runtime.Store(hint_budget=1500))
        self.store.import_room(ROOM)
        self.enterContext(runtime.activate(self.store))

    def _wake(self, mid, text):
        return runner._group_trigger_snapshot(ROOM, mid=mid, message_ts=float(mid),
            kind='reply', addressed=True, query=text, name='Lee', sender_id=2,
            is_owner=False, known=True, family=False)

    def test_projected_runner_requires_all_group_epochs_before_boot(self):
        for enabled, rooms in [('0', '*'), ('1', ROOM)]:
            with patch.dict(os.environ, PRAXIS_FRAME_EPOCH=enabled, PRAXIS_FRAME_EPOCH_ROOMS=rooms), \
                    patch.object(runner, '_wait_panic_release') as boot, \
                    self.assertLogs(runner.log, level='CRITICAL') as logs, \
                    self.assertRaises(SystemExit) as error:
                asyncio.run(runner.main())
            self.assertEqual(error.exception.code, 78)
            self.assertIn('PRAXIS_FRAME_EPOCH_ROOMS=*', str(logs.output))
            boot.assert_not_called()

    def _dispatch(self, wake, note):
        calls = []

        def chat(role, *, system, messages, **kwargs):
            calls.append(json.dumps([system, messages], ensure_ascii=False))
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(
                type='tool_use', id='finish', name='end_turn', input=dict(outcome='done', note=note))])

        tape = wake.epoch_snapshot
        history, current = runner._group_dialogue(wake.turns_snapshot, exact=True)
        ctx = agent.ChannelContext(chat_id=ROOM, room_id=ROOM, principal_id=2, is_dm=False,
                                  known=True, addressed=True, address_kind='reply',
                                  origin_message_id=wake.message_id, origin_text=wake.query,
                                  address_message_id=wake.message_id, missed_hours=1,
                                  reply_targets=((3, 'Lee', OLD),), telegram_root_group=True)
        inbox = runner._ActiveAddressedInbox(ROOM, wake, opening=wake.also_addressed)
        token = agent._TURN_ADDRESSED_INBOUND.set(inbox)
        try:
            with patch.object(agent.llm, 'chat', chat), fe.bind(ROOM, tape['anchor'], tape=tape):
                result = agent.voice_turn_envelope(ROOM, wake.context_snapshot, 'Lee', ctx=ctx,
                                                   history=history, current_text=current)
        finally:
            agent._TURN_ADDRESSED_INBOUND.reset(token)
        self.addCleanup(flow.work_loop.release, result.run_id)
        self.assertFalse(result.failed or result.deferred)
        self.assertEqual(len(calls), 1)
        self.assertIn('unrelated-neighbour', calls[0])
        return calls[0]

    def test_recover_queued_edit_and_keep_verified_note_until_source_changes(self):
        original = self._wake(3, OLD)
        self.assertIn(OLD, self._dispatch(original, 'handoff-373 ' + OLD))
        self.flow._msg(4, 'where now?')
        followup = self._wake(4, 'where now?')
        self.assertIs(runner._reselect_store_wake(ROOM, original)[0], original)
        prompt = self._dispatch(followup, 'handoff-374 ' + OLD)
        self.assertIn('latest_lived_turn', prompt)
        self.assertIn('recent_work_note', prompt)
        self.assertIn('handoff-373', prompt)
        turns._reset()
        self.enterContext(patch.object(agent, '_BOOT_TS', datetime.datetime.now(datetime.timezone.utc)))
        notes.append(ROOM, OLD)
        self.flow._edit(3, NEW)
        pending = replace(followup, also_addressed=(original,))
        revised, removed = runner._reselect_store_wake(ROOM, pending)
        self.assertFalse(removed)
        self.assertIn(NEW, revised.also_addressed[0].inbound_text)
        prompt = self._dispatch(revised, 'handoff-375')
        self.assertIn(NEW, prompt)
        self.assertNotIn(OLD, prompt)
        self.assertNotIn('handoff-374', prompt)
        self.assertIn('last_lived_turn', prompt)
        self.assertIn(OLD, turns.describe_room(chat_id=ROOM))
        self.assertIn(OLD, notes.read(ROOM))

    def test_pending_anchor_refresh_deletion_and_last_dispatch_check(self):
        wake = self._wake(3, OLD)
        inbox = runner._ActiveAddressedInbox(ROOM, wake)
        with fe.bind(ROOM, wake.epoch_snapshot['anchor'], tape=wake.epoch_snapshot):
            self.flow._edit(3, NEW)
            with self.assertRaisesRegex(RuntimeError, 'changed before provider'):
                inbox.presented()
        fresh, _ = runner._reselect_store_wake(ROOM, wake)
        self.assertIn(NEW, fresh.query)
        self.assertNotIn(OLD, self._dispatch(fresh, 'done'))
        self.flow._delete(3, ts=11_000.)
        self.assertEqual(runner._reselect_store_wake(ROOM, fresh), (None, {3}))

    def test_pending_message_moved_to_another_topic_is_not_a_live_trigger_here(self):
        wake = self._wake(3, OLD)
        self.flow._edit(3, NEW, chat=ROOM + '__topic__7')
        self.assertEqual(runner._reselect_store_wake(ROOM, wake), (None, {3}))
        self.flow._msg(4, 'unrelated request')
        prompt = self._dispatch(self._wake(4, 'unrelated request'), 'done')
        self.assertNotIn(OLD, prompt)
        self.assertNotIn(NEW, prompt)

    def test_archive_only_recovery_and_fresh_epoch_with_older_trigger(self):
        args = dict(peer_id=ROOM, topic_id=None, message_id=7, sender_id=2,
                    sender_name='Lee', reply_to_message_id=None, timestamp=7., origin='live')
        self.assertTrue(flow.gc.observe_message(**args, text='archive-original'))
        wake = self._wake(7, 'archive-original')
        self.assertIs(runner._reselect_store_wake(ROOM, wake)[0], wake)
        self.assertTrue(flow.gc.observe_message(**args, text='archive-correction',
                        edited_at=datetime.datetime.now(datetime.timezone.utc), revision_order=1))
        repaired = self._wake(7, 'archive-original')
        self.assertTrue(runner._store_wake_current(ROOM, repaired.epoch_snapshot))
        selected, _ = runner._reselect_store_wake(ROOM, repaired)
        self.assertEqual(selected.query, 'archive-correction')
        prompt = self._dispatch(selected, 'done')
        self.assertIn('archive-correction', prompt)
        self.assertNotIn('archive-original', prompt)

    def test_edit_manual_search_and_first_provider_input_without_restart(self):
        self.store.select(ROOM, [(self.source['id'], [])], follow_current=True)
        wake = self._wake(3, OLD)
        self.assertIn(OLD, self._dispatch(wake, 'copied ' + OLD))
        self.flow._msg(4, 'FIRST_FRAME')
        pending = self._wake(4, 'FIRST_FRAME')
        calls = []

        def capture(role, *, system, messages, **kwargs):
            calls.append((time.monotonic(), json.dumps([system, messages], ensure_ascii=False)))
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(
                type='tool_use', id='finish', name='end_turn', input=dict(outcome='done'))])

        with patch.multiple(runner, _meta={ROOM: dict(is_dm=False, name='Lee', peer_id=ROOM)},
                            _group_wakes={ROOM: pending}, _group_wakes_waiting={}, _group_wakes_consumed={},
                            _last_pass=defaultdict(float), _passing=set(), _missed={},
                            _ONE_MIND=asyncio.Lock(), _active_addressed_inboxes={},
                            _resuming_group_keys=set(), _pending_media=defaultdict(list)), \
                patch.object(runner, '_group_wake_state_path', return_value=ml.BASE/'pending.json'), \
                patch.object(runner, '_arm') as arm, patch.object(runner, '_defer_pass') as defer, \
                patch.object(agent.llm, 'chat', capture):
            start = time.monotonic()
            edit = self.flow._edit(3, NEW)
            committed = time.monotonic()
            hits = forks_selection.navigate(self.store, ROOM, action='search', query='CANCEL', mode='fts')
            self.assertEqual([hit['text'] for hit in hits], [edit['text']])
            found = time.monotonic()
            asyncio.run(runner._run_pass(ROOM))
            self.assertNotIn(ROOM, runner._group_wakes)
            arm.assert_not_called()
            defer.assert_not_called()
        self.assertEqual(len(calls), 1)
        at, prompt = calls[0]
        self.assertIn('unrelated-neighbour', prompt)
        self.assertIn(NEW, prompt)
        self.assertNotIn(OLD, prompt)
        print('Store: edit/search/first llm.chat cumulative ms',
              [round((t-start)*1000, 1) for t in (committed, found, at)])
