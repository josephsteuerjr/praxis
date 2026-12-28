"""Synthetic runtime evidence at the prompt boundary; no live IO or workers."""
from __future__ import annotations

import datetime as dt
import json
import os
import time
from unittest.mock import patch

from test_turns import TurnsBase
import agent
import computer_memory
from core import notices
import keat_live
import praxis_time
import tasks
import turns
import workshop


class PresentFreshness(TurnsBase):
    def setUp(self):
        super().setUp()
        state = self.tmp / 'memory' / '.state'
        state.mkdir(exist_ok=True)
        self.marker = state / 'restart_reason.txt'
        self.enterContext(patch.dict(os.environ, PRAXIS_BASE=str(self.tmp), PRAXIS_NOTICES='on'))
        self.enterContext(patch.object(workshop, 'BASE', self.tmp))
        self.enterContext(patch.object(agent, 'STATE_DIR', state))
        self.enterContext(patch.object(notices, 'STATE_FILE', state / 'notices.json'))
        self.enterContext(patch.object(agent, 'UNDELIVERED_MEDIA_PATH', state / 'undelivered_media.json'))
        self.enterContext(patch.object(agent.selfgit, 'recent', return_value=[]))
        self.enterContext(patch.object(agent, '_recall_block', return_value=''))

    def evidence(self, **kwargs):
        return {r['label']: r['content'] for r in map(json.loads,
                agent.build_state_evidence_block(**kwargs).splitlines())}

    def test_request_is_not_boot_or_wake_even_after_an_unrelated_launch(self):
        self.marker.write_text('2001-03-01 10:30 — STALE-REQUEST (restart_self)', encoding='utf-8')
        # A restore can give an old marker a fresh mtime.
        for age in (2, 15 * 86400, -60):
            at = time.time() - age
            os.utime(self.marker, (at, at))
            with self.subTest(age=age), patch.object(agent, '_BOOT_TS', dt.datetime.now()):
                state = agent.build_state_block()
                self.assertIn('"current_process_cause":"unknown"', state)
                self.assertNotIn('"reason_recorded":true', state)
                for narrow in (True, False):
                    row = self.evidence(self_only=narrow)['restart_request_history']
                    self.assertIn('2001-03-01', row['record_label'])
                    self.assertNotIn('STALE-REQUEST', str(row))
                    self.assertIn('STALE-REQUEST', agent.tool_fs_read(row['source']))
                    self.assertNotEqual(row['file_modified_at'], row['process_started_at'])

    def test_request_after_boot_does_not_prove_exit_or_consume_another_request(self):
        with patch.object(agent, 'tool_journal'), patch.object(agent, '_schedule_exit') as leave, \
             patch.object(agent, '_emit_restart_deployment_notice'), patch.object(agent.selfgit, 'snapshot'), \
             patch.object(agent.selfdev, 'clear_restart_request'):
            agent.tool_restart_self('CURRENT-REQUEST')
            second = agent.tool_restart_self('ANOTHER-REQUEST')
        leave.assert_called_once()
        self.assertNotIn('УЖЕ исполнена', second)
        row = self.evidence()['restart_request_history']
        self.assertIn('CURRENT-REQUEST', row['request'])
        self.assertIn('не подтверждение', row['note'])
        self.assertIsNotNone(dt.datetime.fromisoformat(row['record_label']).tzinfo)
        self.assertNotIn('CURRENT-REQUEST', agent.build_state_block())

    def test_absent_and_unreadable_marker_do_not_hide_independent_repair(self):
        self.assertNotIn('restart_request_history', self.evidence())
        self.marker.mkdir()
        with patch.object(agent.epoch_repair, 'state_line', return_value='REPAIR'):
            rows = self.evidence()
        self.assertEqual(rows['restart_request_history']['read'], 'unavailable')
        self.assertEqual(rows['epoch_repair_now'], 'REPAIR')

    def test_same_chat_keeps_text_but_next_topic_and_internal_wake_have_only_receipt(self):
        self._mk(chat_id='-123__topic__1', scope='group', out='FOREIGN-OUTPUT',
                 gist_in='FOREIGN-INPUT', tools=['FOREIGN-TOOL'], note='FOREIGN-NOTE')
        here = agent.ChannelContext(chat_id='-123__topic__1', room_id='-123', is_dm=False)
        there = agent.ChannelContext(chat_id='-123__topic__2', room_id='-123', is_dm=False)
        self.assertIn('FOREIGN-OUTPUT', agent._build_prompt_parts(ctx=here)[2])
        for ctx in (there, agent.ChannelContext(chat_id='777', owner=True),
                    agent.ChannelContext(chat_id=None, principal_id=agent.PRAXIS_SELF_PRINCIPAL)):
            evidence = agent._build_prompt_parts(ctx=ctx)[2]
            self.assertNotIn('FOREIGN-', evidence)
            self.assertIn('memory/.state/turns.jsonl', evidence)
            self.assertIn('FOREIGN-OUTPUT', agent.tool_fs_read('memory/.state/turns.jsonl'))
        self._mk(chat_id=None, kind='wake', out='UNRELATED-WAKE')
        self.assertNotIn('UNRELATED-WAKE', agent._build_prompt_parts(ctx=ctx)[2])
        self.assertIn('UNRELATED-WAKE', turns.state_line())

    def test_read_forge_results_do_not_displace_or_repeat_as_new_work(self):
        def view(run, **kw):
            return notices.block_for_input(run_id=run, run_kind='chat_turn', chat_id='101',
                                           owner_context=True, **kw)
        for i in range(notices.ROWS):
            notices.note_node(task_id='task', unit_id=str(i), status='done', goal='READ-ME')
        self.assertEqual(view('first').count('READ-ME'), notices.ROWS)
        self.assertEqual(view('next', mid_turn=True), '')
        history = view('next')
        self.assertNotIn('READ-ME', history)
        self.assertIn('прочитано', history)
        self.assertNotIn('Пока ты', history)
        self.assertIn('READ-ME', agent.tool_fs_read('memory/.state/notices.json'))
        notices.note_node(task_id='task', unit_id='new', status='done', goal='NEW-NODE')
        notices.note_incoming(kind='reply', chat_id='-9', chat_title='room', who='speaker',
                             message_id='4', gist='NEW-ROOM', private=False)
        mixed = view('later')
        self.assertIn('NEW-ROOM', mixed)
        self.assertIn('NEW-NODE', mixed)
        self.assertNotIn('READ-ME', mixed)
        self.assertEqual(len(notices.pending()), notices.ROWS + 2)

    def test_public_node_summary_cannot_consume_first_owner_detail(self):
        def view(run, owner, **kw):
            return notices.block_for_input(run_id=run, run_kind='chat_turn', chat_id='101',
                                           owner_context=owner, **kw)
        now = time.time()
        for i in range(notices.ROWS):
            notices.note_node(task_id='task', unit_id=str(i), status='done', goal='DETAIL', ts=now + i)
        public = view('public', False)
        self.assertEqual(public.count('Forge · узел'), notices.ROWS)
        self.assertNotIn('DETAIL', public)
        self.assertNotIn('DETAIL', view('again', False))
        notices.note_incoming(kind='reply', chat_id='-9', chat_title='room', who='speaker',
                              message_id='4', gist='NEW-ROOM', private=False, ts=now - 10)
        first = view('owner', True)
        self.assertIn('NEW-ROOM', first.splitlines()[1])
        self.assertEqual(first.count('DETAIL'), notices.ROWS - 1)
        self.assertIn('ещё 1', first)
        self.assertEqual(view('owner', True, mid_turn=True).count('DETAIL'), 1)
        self.assertEqual(view('owner', True, mid_turn=True), '')
        history = view('later', True)
        self.assertNotIn('DETAIL', history)
        self.assertIn(f'Forge · прочитано: {notices.ROWS}', history)

    def test_deferred_mark_does_not_restore_cleared_or_consume_later_node(self):
        marks = []
        notices.note_node(task_id='task', unit_id='1', status='done', origin_chat='-1', goal='OLD')
        preview = notices.block_for_input(run_id='owner', run_kind='chat_turn', chat_id='101',
                                         owner_context=True, defer_marks=marks)
        self.assertIn('OLD', preview)
        notices.clear_chat('-1')
        notices.note_node(task_id='task', unit_id='1', status='done', origin_chat='-1', goal='LATER')
        mark, = marks
        mark()
        remaining, = notices.pending()
        self.assertIn('LATER', remaining['gist'])
        self.assertIsNone(remaining['shown_first_at'])

    def test_only_selected_owner_tier_marks_node_as_shown(self):
        ctx = agent.ChannelContext(chat_id='777', owner=True, is_dm=True)
        run = agent.run_context.RunContext.create(kind='chat_turn', goal='test',
                 principal_id='telegram:777', scope='owner', origin_chat_id='777')
        notices.note_node(task_id='task', unit_id='1', status='done', goal='DETAIL-ONCE')
        def frame(budget):
            with patch.dict(os.environ, PRAXIS_CONTEXT_BUDGET=str(budget)), \
                 patch.object(agent, '_terminal_tool_loop', return_value='ok') as loop:
                agent._voice_impl('hello', [], None, ctx=ctx, no_tools=True)
                return str(loop.call_args.kwargs['messages'])
        token = agent._TURN_CHANNEL.set(ctx)
        self.addCleanup(agent._TURN_CHANNEL.reset, token)
        with agent.run_context.bind_run(run):
            dropped = frame(1)
            self.assertIn('omitted_by_context_budget', dropped)
            self.assertIn('Mutable operational continuity', dropped)
            self.assertNotIn('DETAIL-ONCE', dropped)
            self.assertIsNone(notices.pending()[0]['shown_first_at'])
            with patch.object(agent.work_loop, 'finished', return_value=True):
                self.assertEqual(agent._notices_block(mid_turn=True), '')
            # A bound task may close even without the generic work loop (R5).
            with patch.object(agent.work_loop, 'taken', return_value={'action':'done'}), \
                    patch.object(agent.work_loop, 'active_for', return_value=False):
                self.assertEqual(agent._notices_block(mid_turn=True), '')
                self.assertIsNone(notices.pending()[0]['shown_first_at'])
            agent.build_system_parts(ctx=ctx)  # discards live evidence
            self.assertIn('DETAIL-ONCE', frame(0))
            later = frame(0)
            self.assertNotIn('DETAIL-ONCE', later)
            self.assertIn('Forge · прочитано: 1', later)

    def test_resume_selects_unread_notices_after_authored_wait(self):
        import test_work_wait_survives as waits
        lab = waits.WorkWaitBase()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        ctx = lab._work_run('new-owner-line')
        lab._checkpoint(ctx, work_state=waits.work_loop.snapshot())
        lab._old_guard_receipt(ctx)
        with patch.object(notices, 'live_window_runs', return_value=[ctx.run_id]):
            notices.note_owner_line('CHECK-SECOND', chat_id='101', message_id=23)
        lab._park(ctx, lab._say(ctx, 'wait', wake_on='check again'), now=time.time()-7200)
        with patch.object(agent, '_terminal_tool_loop', return_value='') as loop:
            agent.resume_durable_run(ctx.run_id)
        self.assertEqual(str(loop.call_args.kwargs['messages'][-1]).count('CHECK-SECOND'), 1)
        self.assertFalse(notices.pending()[0]['shown_runs'])
        marks = loop.call_args.kwargs['wake_marks']
        with patch.object(agent, '_model_call', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            agent._terminal_tool_loop(system='', messages=[], tools=[], wake_marks=marks)
        self.assertFalse(notices.pending()[0]['shown_runs'])
        reply = agent.llm.LLMResponse(stop_reason='end_turn', text='ready', blocks=[])
        with patch.object(agent, '_model_call', return_value=reply):
            agent._terminal_tool_loop(system='', messages=[], tools=[], wake_marks=marks)
            with patch.object(notices, '_save', side_effect=PermissionError):
                agent._terminal_tool_loop(system='', messages=[], tools=[], wake_marks=marks)
        self.assertEqual(notices.pending()[0]['shown_runs'], {ctx.run_id: 1})

    def test_interrupted_unlinked_wake_reconstructs_notices_on_retry(self):
        import test_work_wait_survives as waits
        lab = waits.WorkWaitBase()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        ctx = lab._work_run('retry-owner-line')
        self.addCleanup(agent.work_loop.release, ctx.run_id)
        with patch.object(notices, 'live_window_runs', return_value=[ctx.run_id]):
            notices.note_owner_line('CHECK-SECOND', chat_id='101', message_id=23)
        word = lab._say(ctx, 'wait', wake_on='check again')
        with agent.run_context.bind_run(ctx):
            lab._checkpoint(ctx, work_state=agent.work_loop.snapshot())
        lab._park(ctx, word, now=time.time()-7200)
        with patch.object(agent.llm, 'chat', side_effect=SystemExit(43)) as llm:
            with self.assertRaises(SystemExit):
                agent.resume_durable_run(ctx.run_id)
        self.assertIn('CHECK-SECOND', str(llm.call_args.kwargs['messages']))
        self.assertFalse(notices.pending()[0]['shown_runs'])
        agent.work_loop.release(ctx.run_id)
        lab.manager.recover(run_ids=[ctx.run_id])
        with patch.object(agent, '_terminal_tool_loop', return_value='') as loop:
            agent.resume_durable_run(ctx.run_id)
        self.assertEqual(str(loop.call_args.kwargs['messages']).count('CHECK-SECOND'), 1)

    def test_operator_receipt_is_not_delivery_and_old_receipts_reopen(self):
        def record(name, run, ts):
            with patch.object(computer_memory, '_utc_now', return_value=ts):
                return computer_memory.record({'task_id': run}, 'artifact.fetch', {}, 'interactive',
                       {'ok': True, 'artifact': {'name': name, 'size': 7, 'sha256': 'a' * 64}})
        old = (praxis_time.utc_now() - dt.timedelta(days=15)).isoformat()
        past = record('PAST-FILE', 'run-old', old)
        record('FRESH-FILE', 'run-new', praxis_time.utc_now().isoformat())
        agent.note_undelivered_media(run_id='run-old', queue_id='q', path='STILL-REFUSED')
        rows = self.evidence()
        self.assertIn('STILL-REFUSED', str(rows['undelivered_media']))
        self.assertNotIn('undelivered_media', self.evidence(self_only=True))
        row = rows['recent_durable_artifact_evidence']
        self.assertIn('не подтверждение доставки', row['note'])
        self.assertIn('FRESH-FILE', str(row))
        self.assertNotIn('PAST-FILE', str(row))
        receipt = row['older_or_unverified'][0]['receipt']
        self.assertEqual(receipt, past['receipt'])
        self.assertIn('PAST-FILE', agent.tool_fs_read(receipt))
        self.assertIn('PAST-FILE', str(computer_memory.recent_artifact_evidence()))
        with patch.object(agent.run_context, 'current_run') as current:
            current.return_value.run_id = 'run-old'
            self.assertIn('PAST-FILE', str(agent._artifact_observations()))

    def test_unknown_or_future_observation_time_is_not_recent(self):
        rows = [dict(at=at, receipt='obs.json', artifacts=['HIDDEN']) for at in
                ('bad date', None, '2030-01-02T03:04:05', '2999-01-01T00:00:00Z')]
        with patch.object(computer_memory, 'recent_artifact_evidence', return_value=rows):
            row = self.evidence()['recent_durable_artifact_evidence']
        self.assertNotIn('HIDDEN', str(row))
        self.assertEqual(len(row['older_or_unverified']), 4)

    def test_wake_provider_has_the_trigger_not_prior_chat_or_restart(self):
        self.marker.write_text('2001-01-01 04:00 — OLD-BOOT', encoding='utf-8')
        self._mk(chat_id='777', out='OLD-CHAT')
        for stable in ('on', 'off'):
            self._client('done')
            with patch.dict(os.environ, PRAXIS_FRAME_HEAD_STABLE_RUNS=stable), \
                 patch.object(agent, '_self_intent_eligible', return_value=False), \
                 patch.object(agent, 'telegram_transport_status', return_value='unknown'):
                agent.wake_turn('ACTUAL-TRIGGER')
            frame = str(self.fc.last['system']) + str(self.fc.last['messages'])
            self.assertIn('ACTUAL-TRIGGER', frame)
            self.assertIn('restart_request_history', frame)
            self.assertIn('current_process_cause', frame)
            for stale in ('OLD-BOOT', 'OLD-CHAT', 'Ты просила разбудить себя',
                          'Nobody summoned you', 'связи сейчас нет'):
                self.assertNotIn(stale, frame)
            self.assertNotIn('будильник', turns.format_line(turns.recent(1)[0]))

    def test_stored_author_and_exact_captured_seed_match_live_fallback(self):
        for author in ('owner', 'app', None, 'praxis'):
            for kind in ('wake', 'note', 'message'):
                task = dict(kind=kind, author=author, goal='CURRENT-GOAL')
                goal = tasks.message_reassessment_prompt(task) if kind == 'message' else task['goal']
                captured = keat_live._scheduled_wake_payload(task, 'occurrence')['content']
                self.assertEqual(captured, tasks.wake_seed(goal, task))
                self.assertEqual(tasks.wake_seed(goal, task, live='online'), captured[:-1] + '; online]')
                self.assertEqual(captured.count('CURRENT-GOAL'), 1)
                if author != 'praxis':
                    self.assertNotIn('Ты просила разбудить себя', captured)
                    self.assertIn(author or 'unknown', captured)

    def test_pre_change_owner_wake_cannot_adopt_a_self_authored_seed(self):
        # Replay an old persisted sidecar. Rendering changed: neither rewrite
        # the receipt nor reissue a grant at firing time.
        policy = self.tmp / 'policy.json'
        policy.write_text(json.dumps({
            'schema': 'keat.capture-policy.v1', 'namespace': 'present', 'root': str(self.tmp),
            'enrollments': [{'stream': 'scheduler:wake', 'mode': 'wake', 'capture': {
                'issuer': 'test', 'policy_revision': 'p1', 'audience': ['owner'],
                'transfer': 'none', 'presence_hidden': False}}],
        }))
        self.enterContext(patch.dict(os.environ, PRAXIS_KEAT_CAPTURE='on',
                                     PRAXIS_KEAT_CAPTURE_POLICY=str(policy)))
        task = dict(id='1234aabc', kind='wake', author='owner', goal='OWNER-GOAL', when='one-shot')
        old = 'Ты просила разбудить себя вот с чем: OWNER-GOAL\n\n[твой будильник]'
        with patch.object(keat_live, '_scheduled_wake_payload', return_value=dict(role='user', content=old)):
            task['_keat_wake_source'] = keat_live.issue_scheduled_wake(task, task['when'])
            self.assertEqual(keat_live.adopt_scheduled_wake(task)[1], old)
        with patch.object(keat_live, 'issue_scheduled_wake') as mint, \
             patch.object(agent.llm, 'configured', return_value=True), \
             patch.object(agent, '_create_durable_run', return_value=None), \
             patch.object(agent, '_voice', return_value='') as voice, \
             patch.object(agent, '_self_intent_eligible', return_value=False):
            self.assertEqual(keat_live.adopt_scheduled_wake(task), (None, None))
            agent.wake_turn(task['goal'], source_id=task)
            mint.assert_not_called()
            self.assertIn('OWNER-GOAL', voice.call_args.args[0])
            self.assertIn('author=owner', voice.call_args.args[0])
            self.assertNotIn('Ты просила разбудить себя', voice.call_args.args[0])
