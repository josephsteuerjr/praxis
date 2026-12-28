"""Mutable room evidence: exact bytes, scope, cutover, and current model input."""
from hashlib import sha256
import os
import unittest
from unittest.mock import patch

import forks_documents as docs
import forks_runtime as runtime
import memory_life as ml
from test_coverage_vs_current import Base, OTHER, ROOM


@unittest.skipUnless(os.name == 'posix', 'POSIX Store')
class Documents(Base):
    def setUp(self):
        super().setUp()
        self.path = ml.MEM_DIR / 'rooms' / f'{ROOM}.md'
        self.path.parent.mkdir(parents=True)
        self.store = self.enterContext(runtime.Store())
        self.store.import_room(ROOM)
        self.enterContext(runtime.activate(self.store))

    def search(self, query, chat=ROOM):
        return docs.navigate(self.store, chat, action='search', query=query)

    def test_same_metadata_current_bytes_and_pinned_open(self):
        raw = b'# Test\r\nmode: normal\r\n\r\nMeetingTuesday\r\n'
        self.path.write_bytes(raw)
        initial = self.path.stat()
        first, = self.search('meetingtuesday')
        self.assertEqual(first['text'], 'MeetingTuesday')
        self.assertEqual(first['version'], sha256(raw).hexdigest())
        pin = dict(action='open', address=first['address'], version=first['version'])
        self.assertEqual(docs.navigate(self.store, ROOM, **pin), [first])
        self.path.write_bytes(raw.replace(b'Tuesday', b'Mondays'))
        os.utime(self.path, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        self.assertEqual(self.path.stat().st_size, initial.st_size)
        self.assertEqual(self.path.stat().st_mtime_ns, initial.st_mtime_ns)
        self.assertFalse(docs.navigate(self.store, ROOM, **pin))
        self.assertFalse(self.search('MeetingTuesday'))
        second, = self.search('MeetingMondays')
        self.assertNotEqual(first['version'], second['version'])
        changes = self.store.db.total_changes
        self.assertEqual(self.search('MeetingMondays'), [second])
        self.assertEqual(changes, self.store.db.total_changes)
        self.path.unlink()
        self.assertFalse(self.search('MeetingMondays'))
        self.assertFalse(docs.snapshot(self.store, ROOM).version)

    def test_peer_profile_shared_with_topic_but_never_another_peer(self):
        self.path.write_text('Северная', encoding='utf-8')
        other = self.path.with_name(f'{OTHER}.md')
        other.write_text('Южная', encoding='utf-8')
        self.assertEqual(self.search('северная', ROOM+'__topic__7'), self.search('Северная'))
        self.assertTrue(self.search('южная', OTHER))
        self.assertFalse(self.search('южная'))
        self.assertFalse(self.search('Северная', OTHER))
        other.write_bytes(self.path.read_bytes())
        first, = self.search('северная')
        self.assertFalse(docs.navigate(self.store, OTHER, action='open', address=first['address'],
                                       version=first['version']))
        with self.assertRaises(ValueError):
            self.search('Северная', '../rooms/' + ROOM)
        self.path.unlink()
        self.path.symlink_to(other)
        with self.assertRaises(OSError):
            self.search('Северная')

    def test_missing_manual_index_row_cannot_remove_current_evidence(self):
        self.path.write_bytes(b'OneRevision')
        self.assertTrue(self.search('onerevision'))
        self.store.db.execute('DELETE FROM profile_fts WHERE rowid=?', (-int(ROOM),))
        self.assertEqual(docs.snapshot(self.store, ROOM).text, 'OneRevision')
        self.assertTrue(self.search('onerevision'))

    def test_empty_and_absent_are_different_cuts(self):
        doc = docs.snapshot(self.store, ROOM)
        self.path.touch()
        with self.assertRaisesRegex(RuntimeError, 'profile changed'):
            docs.require_version(self.store.root, doc.peer, doc.version)
        empty = docs.snapshot(self.store, ROOM)
        docs.require_version(self.store.root, empty.peer, empty.version)
        self.path.unlink()
        with self.assertRaisesRegex(RuntimeError, 'profile changed'):
            docs.require_version(self.store.root, empty.peer, empty.version)

    def test_legacy_envelope_retires_only_room_tier_after_cutover(self):
        import agent
        import frame_epoch
        import frame_layout
        receipt = dict(n=1, anchor=42, frozen_at='2026-12-26', reason='reused',
                       chars=20, frozen_reason='first', drift={})
        blocks = [('Эта комната', 'json', 'StaleAgreement'), ('BASE', 'json', 'KeepIt')]
        self.addCleanup(frame_layout.reset)
        self.addCleanup(frame_epoch.reset)
        with patch.object(frame_epoch, 'serve', return_value=(blocks, receipt)):
            agent._epoch_serve(ROOM, 42, [], [])
            self.assertIn('StaleAgreement', frame_epoch.taken()[0])
            agent._epoch_serve(ROOM, 42, [], [], live_tier=docs.TIER)
            rendered, proof = frame_epoch.taken()
            self.assertNotIn('StaleAgreement', rendered)
            self.assertIn('KeepIt', rendered)
            self.assertEqual(proof['chars'], 6)


@unittest.skipUnless(os.name == 'posix', 'POSIX Store')
class ModelInput(unittest.TestCase):
    def _change_during_dispatch(self, before, after, *, addressed=True):
        import asyncio
        import json
        from collections import defaultdict
        from dataclasses import replace
        import test_forks_frame as live
        from bench_documents import profile, search

        case = live.StoreWakeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        agent, runner = live.agent, live.runner
        path = ml.MEM_DIR / 'rooms' / f'{ROOM}.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        if before:
            path.write_bytes(profile(before))
        wake = replace(case._wake(3, live.OLD), addressed=addressed)
        self.enterContext(patch.multiple(
            runner, _meta={ROOM: dict(is_dm=False, name='Lee', peer_id=ROOM)},
            _group_wakes={ROOM: wake}, _group_wakes_waiting={}, _group_wakes_consumed={},
            _last_pass=defaultdict(float), _passing=set(), _missed={}, _ONE_MIND=asyncio.Lock(),
            _active_addressed_inboxes={}, _resuming_group_keys=set(), _pending_media=defaultdict(list)))
        self.enterContext(patch.object(runner, '_group_wake_state_path', return_value=ml.BASE/'pending.json'))
        self.enterContext(patch.object(runner, '_cooldown', return_value=0))
        arm = self.enterContext(patch.object(runner, '_arm'))
        defer = self.enterContext(patch.object(runner, '_defer_pass'))
        chat = self.enterContext(patch.object(agent.llm, 'chat', return_value=agent.llm.LLMResponse(
            stop_reason='tool_use', blocks=[dict(type='tool_use', id='finish', name='end_turn',
                                                  input=dict(outcome='done'))])))
        presented = runner._ActiveAddressedInbox.presented
        attempts = []

        def race(inbox, *args, **kwargs):
            # The rendered model input already exists; the final FIFO guard hasn't run.
            if after:
                stamp = path.stat() if before else None
                path.write_bytes(profile(after))
                if stamp:
                    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            else:
                path.unlink()
            attempts.append((inbox, search(agent, ROOM, after or before)[1]))
            return presented(inbox, *args, **kwargs)

        with patch.object(runner._ActiveAddressedInbox, 'presented', race):
            asyncio.run(runner._run_pass(ROOM))
        (inbox, found), = attempts
        self.assertEqual([hit['text'] for hit in found], [f'Срок договора: {after}.'] if after else [])
        chat.assert_not_called()
        self.assertFalse(inbox.read_ids())
        self.assertTrue(inbox.profile_retry)
        self.assertIn(ROOM, runner._group_wakes)
        self.assertTrue(arm.called or defer.called)
        asyncio.run(runner._run_pass(ROOM))
        self.assertNotIn(ROOM, runner._group_wakes)
        chat.assert_called_once()
        request = json.dumps([chat.call_args.kwargs[k] for k in ('system', 'messages')], ensure_ascii=False)
        self.assertIn(live.OLD, request)
        if after:
            self.assertIn(after, request)
            self.assertIn(sha256(profile(after)).hexdigest(), request)
        if before:
            self.assertNotIn(before, request)
            self.assertNotIn(sha256(profile(before)).hexdigest(), request)

    def test_edit_between_render_and_dispatch(self):
        self._change_during_dispatch('BeforeX', 'AfterXX')

    def test_delete_between_render_and_dispatch(self):
        self._change_during_dispatch('BeforeX', None)

    def test_create_between_render_and_dispatch_ambient(self):
        self._change_during_dispatch(None, 'AfterXX', addressed=False)

    def test_direct_turn_checks_once_not_after_a_tool(self):
        import test_forks_frame as live
        case = live.StoreWakeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        path = ml.MEM_DIR / 'rooms' / f'{ROOM}.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'BeforeX')
        requests = []

        def provider(role, *, messages, **kwargs):
            requests.append(str(messages))
            if len(requests) == 1:
                path.write_bytes(b'AfterXX')
                tool, args = 'memory_navigate', dict(action='search', corpus='profile', query='AfterXX')
            else:
                tool, args = 'end_turn', dict(outcome='done')
            return live.agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(
                type='tool_use', id=str(len(requests)), name=tool, input=args)])

        with patch.object(docs, 'require_version', wraps=docs.require_version) as check, \
                patch.object(live.agent.llm, 'chat', provider):
            case.flow.turn(3, live.OLD)
        check.assert_called_once_with(case.store.root, ROOM, sha256(b'BeforeX').hexdigest())
        first, following = requests
        self.assertIn('BeforeX', first)
        self.assertNotIn('AfterXX', first)
        self.assertIn(sha256(b'AfterXX').hexdigest(), following)

    def test_first_full_request_after_direct_edit(self):
        import test_group_compact_roundtrip as rt
        from bench_documents import TERMS, frame, profile, search
        from bench_forks import BASE_TS, HOT, write_sources
        from bench_increment import record
        case = rt.OrdinaryGroupCompact()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        self.enterContext(patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off',
                                     PRAXIS_FRAME_V6='serve', PRAXIS_AUTO_RECALL_K='0'))
        self.enterContext(patch.object(rt.gc, 'GROUPS_DIR', ml.MEM_DIR / 'groups'))
        self.enterContext(patch.object(rt.fe, 'STORE', ml.MEM_DIR / '.state' / 'epoch'))
        self.enterContext(patch.object(rt.agent, 'ROOMS_DIR', ml.MEM_DIR / 'rooms'))
        path = rt.agent.ROOMS_DIR / f'{ROOM}.md'
        path.parent.mkdir(parents=True)
        path.write_bytes(profile(TERMS[0]))
        stamp = path.stat()
        write_sources(rt, n=8, leaf=2, neighbors=3, mirror=False)
        with runtime.Store() as store:
            store.import_room(ROOM, budget=rt.agent._summary_context_budget(ROOM))
            with runtime.activate(store):
                mid = HOT + 8
                self.assertTrue(search(rt.agent, ROOM, TERMS[0])[1])
                before = frame(rt, mid, 'hot_0400', TERMS[0])
                path.write_bytes(profile(TERMS[1]))
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertTrue(search(rt.agent, ROOM, TERMS[1])[1])
                record(rt, mid+1, 'Проверка', BASE_TS + mid+1)
                after = frame(rt, mid+1, 'Проверка', TERMS[1])
                self.assertEqual(before[2:], after[2:])
                self.assertFalse(search(rt.agent, ROOM, TERMS[0])[1])
