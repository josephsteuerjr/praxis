"""Real run/card stores, scripted model and final Telegram I/O only."""
import asyncio
from datetime import datetime, timedelta, timezone
import unittest

import agent
import mtproto_runner as runner
import run_context
import run_manager
import tasks
import work_cases
import work_dispatch
import work_exit
import work_store
import test_work_reporting_2112 as reports
from test_bound_work_return import bench
from test_work_continuation_1912 import _say, _status, _tool, _inputs
from test_work_pump_1612 import ROOT, OTHER, _publish, _root, _tick, pump


def configure(p):
    for name, value in dict(CONTINUITY='1', WORK_EXIT='decision-v1', WORK_LOOP='off',
                            CHAT_REPLY_HAND='on', TOOLS_POINTERS='off', WORK_CONTINUATIONS='4').items():
        p.setenv('PRAXIS_' + name, value)


def ordinary(p, mgr):
    configure(p)
    source = agent.ChannelContext(chat_id='42', principal_id=42, is_dm=True, owner=True,
                                  origin_message_id=501, origin_text='Estimate')
    ctx = agent._create_durable_run(ctx=source, kind='chat_turn', goal='Estimate', conversation='Estimate')
    card = work_cases.execute(ctx, 'accept', goal='Estimate', next_move='Read', report_required=True)
    mgr.transition(ctx.run_id, 'done', expected='running')
    return card['id']


def tick():
    asyncio.run(work_dispatch.tick(runner))


def test_register_before_promise_and_return_after_restart(bench, monkeypatch):
    configure(monkeypatch)
    channel = agent.ChannelContext(chat_id='555', principal_id=555, is_dm=True, owner=False,
                                   known=False, origin_message_id=88, origin_text='Проверишь архив?')
    frames, wire, diary = [], [], []
    def model(*a, **kw):
        frames.append((str(kw['system']), str(kw['messages'][-1]), {t.get('name') for t in kw['tools']}))
        if len(frames) == 1:
            return _tool('work', 'accept-1', action='accept', goal='Проверить архив',
                         next_move='Сверить дерево, ответить в чат 555', wait_for='ready', report_required=False)
        if len(frames) == 2:
            return _tool('reply', 'answer', text='Сверю дерево.')
        if len(frames) == 3:
            return _tool('end_turn', 'close', outcome='done')
        if len(frames) == 4:
            wid = run_context.current_run().work_id
            return _tool('work', 'resolve', action='finish', work_id=wid,
                         revision=work_store.card(wid)['revision'], evidence='Дерево сверено')
        return _tool('end_turn', 'close-window', outcome='done')
    def send(chat, text, parent):
        wire.append((chat, text))
        return 'Отправила: message_id=89'
    monkeypatch.setitem(agent._TELETHON, 'reply', send)
    monkeypatch.setattr(agent, 'tool_journal', lambda text, **kw: diary.append(text))
    monkeypatch.setattr(agent.llm, 'chat', model)
    turn = agent.voice_turn_envelope('555', channel.origin_text, 'Сосед', ctx=channel)
    assert bench.context(turn.run_id).scope == 'unknown'
    assert not turn.failed and len(frames) == 3
    assert 'ДО ОБЕЩАНИЯ' in frames[0][0] and 'без автоотчёта' in frames[0][0]
    assert 'work' in frames[0][2] and channel.origin_text in frames[0][1]
    wid, = work_store.task_ids()
    assert wid in frames[1][1] and work_store.card(wid)['status'] == 'ready'
    hint = 'ПРОВЕРКА ПЕРЕД ВЫХОДОМ'
    assert hint in frames[2][1] and frames[2][1].index(hint) < frames[2][1].index('зови `end_turn`')
    assert any('message_id=89' in line for line in diary) and hint not in str(diary)
    # The runner settles the empty outbound envelope after a spoken reply.
    tick()
    assert not work_store.card(wid)['run_ids']
    assert agent.run_delivery_completed(turn.run_id, silent=True)
    reopened = run_manager.RunManager(bench.base)
    monkeypatch.setattr(agent, '_runs', lambda: reopened)
    tick()
    tick()
    row = work_store.card(wid)
    assert row['status'] == 'done' and len(row['run_ids']) == 1 and len(frames) == 5
    assert 'ДО ОБЕЩАНИЯ' not in frames[3][0]
    assert wire == [('555', 'Сверю дерево.')]


def test_repair_after_reply_despite_unrelated_card(bench, monkeypatch):
    unrelated = ordinary(monkeypatch, bench)
    channel = agent.ChannelContext(chat_id='555', principal_id=555, is_dm=True, owner=False,
                                   known=False, origin_message_id=89, origin_text='Когда проверишь?')
    frames, wire = [], []
    args = dict(action='accept', goal='Сверить дерево', next_move='Взять копию', wait_for='ready')
    def model(*a, **kw):
        frames.append(str(kw['messages'][-1]))
        if len(frames) == 1:
            return _tool('reply', 'answer', text='Проверю позже.')
        if len(frames) == 2:
            return _tool('work', 'invalid', **args, report_required=True)
        if len(frames) == 3:
            assert work_store.task_ids() == [unrelated]
            return _tool('work', 'repair', **args, report_required=False)
        return _tool('end_turn', 'close', outcome='done')
    monkeypatch.setitem(agent._TELETHON, 'reply', lambda chat, text, parent: wire.append(text) or 'message_id=90')
    monkeypatch.setattr(agent.llm, 'chat', model)
    turn = agent.voice_turn_envelope('555', channel.origin_text, 'Сосед', ctx=channel)
    assert not turn.failed and len(frames) == 4
    assert 'ПРОВЕРКА ПЕРЕД ВЫХОДОМ' in frames[1] and unrelated not in str(frames)
    assert 'report needs the original Telegram DM' in frames[2]
    wid, = set(work_store.task_ids()) - {unrelated}
    assert wid in frames[3] and work_store.card(wid)['status'] == 'ready'
    assert wire == ['Проверю позже.'] and agent.run_delivery_completed(turn.run_id, silent=True)


def test_late_reply_receipt_also_prompts_once(bench, monkeypatch):
    import telegram_outbox
    configure(monkeypatch)
    channel = agent.ChannelContext(chat_id='555', principal_id=555, is_dm=True, owner=False,
                                   origin_message_id=97, origin_text='Когда?')
    ctx = agent._create_durable_run(ctx=channel, kind='chat_turn', goal='Check', conversation='Когда?')
    rid = ctx.run_id
    key = f'telegram-outbox:{rid}:tool:late'
    bench.start_tool(rid, 'late', 'reply', {'text': 'Завтра'}, side_effect=True, idempotency_key=key)
    bench.transition(rid, 'paused', expected='running')
    random_id = telegram_outbox.stable_random_id(key)
    entry = dict(state='accepted', key=key, kind='text', run_id=rid, call_id='late', purpose='tool:reply',
                 peer_id=555, topic_id=None, reply_to=None, random_id=random_id, payload=dict(text='Завтра'),
                 receipt=dict(message_id=98, random_id=random_id))
    monkeypatch.setattr(agent, 'project_direct_outbox_acceptance', lambda e: True)
    assert agent.run_direct_outbox_accepted(entry) and agent.run_direct_outbox_accepted(entry)
    event, = [e for e in bench.iter_events(rid) if e['kind'] == 'tool_result']
    assert 'ПРОВЕРКА ПЕРЕД ВЫХОДОМ' in event['result']['inline']['head']
    assert entry['payload'] == {'text': 'Завтра'}


def test_status_is_not_a_commitment(bench, monkeypatch):
    configure(monkeypatch)
    channel = agent.ChannelContext(chat_id='42', principal_id=42, is_dm=True, owner=True,
                                   origin_message_id=31, origin_text='Что уже проверено?')
    inputs = []
    def model(*a, **kw):
        inputs.append(str(kw['system']))
        return _tool('end_turn', 'close', outcome='done', note='Обсудили: «проверю позже»')
    monkeypatch.setattr(agent.llm, 'chat', model)
    turn = agent.voice_turn_envelope('42', channel.origin_text, 'Егор', ctx=channel)
    assert not turn.failed and len(inputs) == 1 and not work_store.task_ids()
    assert 'Здесь явно выбери report_required=true' in inputs[0]
    monkeypatch.delenv('PRAXIS_WORK_EXIT')
    assert not work_exit.guide(bench.context(turn.run_id)) and not work_exit.after_reply(bench.context(turn.run_id))


def test_ordinary_exit(bench, monkeypatch):
    wid = ordinary(monkeypatch, bench)
    calls = []
    def model(*a, **kw):
        row = work_store.card(wid)
        calls.append((str(kw['messages'][-1]), str(kw['system'] if 'system' in kw else a)))
        if len(calls) == 1:
            return _tool('end_turn', 'close', outcome='wait', note='Later')
        if len(calls) == 2:
            return _say('I wrote down the conclusion.')
        if len(calls) == 3:
            return _tool('task_control', 'bypass', action='done', evidence='Notes')
        if len(calls) == 4:
            return _tool('work', 'invalid', action='cancel', work_id=wid, revision=row['revision'], reason='Now')
        if len(calls) == 5:
            return _tool('work', 'choice', action='defer', work_id=wid, revision=row['revision'],
                         wait_for='time', when=(datetime.now(timezone.utc)+timedelta(hours=5)).isoformat())
        assert len(calls) == 6
        return _tool('end_turn', 'end', outcome='done')
    monkeypatch.setattr(agent.llm, 'chat', model)
    tick()
    tick()
    row = work_store.card(wid)
    assert len(calls) == 6, row
    assert all(wid in t and 'defer' in t and work_exit.WARNING in t for t, _ in calls[:5])
    assert 'Решение по делу' in calls[0][1]
    assert row['status'] == 'waiting' and row['continuity']['report_required']
    rid = row['run_ids'][-1]
    assert bench.manifest(rid)['status'] == 'done'
    assert len([e for e in bench.iter_events(rid) if e['kind']=='work_exit_refused']) == 3


def test_exhaustion_never_done_or_repeat(bench, monkeypatch):
    wid = ordinary(monkeypatch, bench)
    monkeypatch.setenv('PRAXIS_WORK_CONTINUATIONS', '1')
    calls = []
    def model(*a, **kw):
        calls.append(True)
        return _say('Conclusion')
    monkeypatch.setattr(agent.llm, 'chat', model)
    tick()
    monkeypatch.setattr(agent, '_runs', lambda: run_manager.RunManager(bench.base))
    tick()
    tick()
    row = work_store.card(wid)
    assert row['status'] == 'blocked' and row['continuity']['report_required']
    assert len(calls) == 2 and len(row['run_ids']) == 1
    assert bench.manifest(row['run_ids'][0])['status'] == 'failed'


def test_pause_before_choice(bench, monkeypatch):
    wid = ordinary(monkeypatch, bench)
    def pause(*a, **kw):
        bench.request_pause(run_context.current_run().run_id, actor='owner', reason='manual')
        return _say('Stop now')
    monkeypatch.setattr(agent.llm, 'chat', pause)
    tick()
    tick()
    row = work_store.card(wid)
    rid, = row['run_ids']
    assert row['continuity']['claim']['run_id'] == rid and bench.manifest(rid)['status'] == 'paused'


def test_plain_chat_and_foreign_case(bench, monkeypatch):
    wid = ordinary(monkeypatch, bench)
    for cid in ('42', '43'):
        ctx = run_context.RunContext.create(kind='chat_turn', principal_id=cid, scope='owner',
                                            goal='Hello', origin_chat_id=cid, delivery_chat_id=cid)
        bench.create(ctx, 'Hello')
        bench.transition(ctx.run_id, 'running')
        with run_context.bind_run(ctx):
            assert not work_exit.pending(bench.base, ctx, bench)
            assert 'Ход закрыт' in agent.tool_end_turn('done')
            assert agent._finish_durable_run(ctx.run_id, 'done', strict=True)
    assert work_store.card(wid)['status'] == 'ready'


class Linked(unittest.TestCase):
    def setUp(self):
        h = self.h = reports.Reporting()
        self.addCleanup(h.doCleanups)
        h.setup_case(current_contract=True)
        configure(h.patch)

    def test_exhaustion_then_separate_report(self):
        h = self.h
        h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '0')
        h.run_steps(_status, lambda: _say('No decision'))
        manager = agent._runs()
        self.assertEqual(manager.manifest(h.rid)['status'], 'failed')
        self.assertTrue(work_exit.exhausted(list(manager.iter_events(h.rid))))
        self.assertFalse(h.card()['claim'] or h.wire)
        h.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
        _tick()
        self.assertEqual(len(h.calls), 2)
        h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '4')
        h.patch.setattr(runner, '_self_id', None)
        h.patch.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
        h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
        h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
        h.window_steps(lambda: _tool('remind_self', 'clock', kind='linked_window', target=ROOT,
                                     when='in 0m', goal='Check unfinished review'))
        h.calls = []
        h.steps = (_status, lambda: h.choose('finish', body=reports.BODY), h.report, h.end)
        asyncio.run(runner._fire_due_tasks())
        asyncio.run(runner._fire_due_tasks())
        self.assertEqual(h.card()['phase'], 'done', str(h.calls[-1])[-2500:])
        self.assertEqual(len(h.wire), 1)
        self.assertEqual(agent._runs().manifest(h.rid)['status'], 'done')

    def test_early_end_then_block_with_interim_report(self):
        h = self.h
        h.run_steps(_status, lambda: _tool('end_turn', 'early', outcome='done'),
                    lambda: _say('Review inconclusive'),
                    lambda: h.renewed('block', blocked_by='Waiting for fixture', report_text='Need fixture.'),
                    h.report, h.end)
        self.assertEqual(len(h.calls), 6)
        self.assertIn('Решение по делу', str(_inputs(h.rid)[0][1]['system']))
        for call in h.calls[:4]:
            self.assertIn(ROOT, str(call[-1]))
            self.assertIn('resume_on', str(call[-1]))
        self.assertEqual(agent._runs().manifest(h.rid)['status'], 'done')
        self.assertEqual(h.card()['phase'], 'blocked')
        self.assertTrue(h.card()['report']['interim'])
        _tick()
        self.assertEqual(len(h.wire), 1)

    def test_late_supplement_requires_fresh_decision(self):
        from test_work_continuation_1912 import _arrives
        h = self.h
        def arrival():
            _arrives(h, 876)
            return _status('second-read')
        h.run_steps(_status, lambda: h.renewed('continue', results=[]),
                    lambda: _tool('remind_self', 'clock', kind='linked_window', target=ROOT,
                                  when='in 1h', goal='Check myself'), arrival,
                    lambda: _tool('end_turn', 'stale', outcome='done'),
                    lambda: _status('fresh'), lambda: h.choose('drop', body='Not installing'), h.report, h.end)
        self.assertIn('После решения пришли', str(h.calls[4][-1]))
        self.assertIn('Ход не закрыт', str(h.calls[5]))
        self.assertEqual(h.card()['phase'], 'dropped')
        self.assertEqual(len(h.wire), 1)
        self.assertEqual(agent._runs().manifest(h.rid)['status'], 'done')

    def test_hidden_session_cannot_arm_a_continue(self):
        h = self.h
        h.patch.setattr(agent, 'linked_report_available', lambda: len(h.calls) < 2)
        h.run_steps(_status, lambda: h.renewed('continue', results=[]),
                    lambda: _tool('remind_self', 'alarm', kind='linked_window', target=ROOT,
                                  when='in 1h', goal='Check myself'),
                    lambda: _tool('end_turn', 'stale', outcome='done'),
                    lambda: h.choose('drop', body='No direct session'), h.report, h.end)
        self.assertIn('Ход не закрыт', str(h.calls[4]))
        self.assertEqual(h.card()['phase'], 'dropped')
        self.assertEqual(len(h.wire), 1)

    def test_continue_needs_alarm_then_alarm_needs_decision(self):
        h = self.h
        h.run_steps(_status, lambda: h.renewed('continue', results=[]),
                    lambda: _tool('end_turn', 'early', outcome='done'),
                    lambda: _tool('remind_self', 'clock', kind='linked_window', target=ROOT,
                                  when='in 0m', goal='Check myself'), h.end)
        self.assertEqual(len(h.calls), 5)
        self.assertIn('возврат не назначен', str(h.calls[3]))
        self.assertEqual(agent._runs().manifest(h.rid)['status'], 'done')
        self.assertEqual(len(tasks.due()), 1)
        self.assertEqual(h.card()['report']['delivery']['state'], 'owed')
        h.patch.setattr(runner, '_self_id', None)
        h.patch.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
        h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
        h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
        h.calls = []
        h.steps = (_status, lambda: _say('I noted the result'),
                   lambda: h.choose('finish', body=reports.BODY), h.report, h.end)
        asyncio.run(runner._fire_due_tasks())
        self.assertEqual(len(h.calls), 5)
        self.assertIn('Ход не закрыт', str(h.calls[2]))
        self.assertEqual(agent._runs().manifest(h.rid)['status'], 'done')
        asyncio.run(runner._fire_due_tasks())
        self.assertEqual(len(h.wire), 1)
        self.assertEqual(h.card()['phase'], 'done')


def test_unlinked_batch(pump, monkeypatch):
    configure(monkeypatch)
    other = 'code-01234567'
    _root(other)
    for tid in [OTHER, other]:
        _publish(tid, 10)
    calls = []
    def model(*a, **kw):
        calls.append(str(kw['messages'][-1]))
        n = len(calls)
        if n in (1, 3):
            return _tool('work', str(n), action='accept', slot=OTHER if n == 1 else other,
                         personal=True, goal='Review', next_move='Check later', wait_for='time',
                         when=(datetime.now(timezone.utc)+timedelta(hours=2)).isoformat())
        assert n in (2, 4)
        return _tool('end_turn', str(n), outcome='done')
    monkeypatch.setattr(agent.llm, 'chat', model)
    _tick()
    _tick()
    assert len(calls) == 4
    assert OTHER in calls[0] and other in calls[0]
    assert OTHER not in calls[1] and other in calls[1]
    assert len(work_cases.rows()) == 2


def test_unlinked_exhaustion_preserves_accepted(pump, monkeypatch):
    configure(monkeypatch)
    monkeypatch.setenv('PRAXIS_WORK_CONTINUATIONS', '0')
    other = 'code-01234567'
    _root(other)
    for tid in (OTHER, other):
        _publish(tid, 10)
    calls = []
    def model(*a, **kw):
        ctx = run_context.current_run()
        calls.append(ctx.run_id)
        if len(calls) == 1:
            return _tool('work', 'accept', action='accept', slot=OTHER, personal=True,
                         goal='Review', next_move='Check', wait_for='ready')
        if len(calls) == 3:
            row, = work_cases.rows()
            return _tool('work', 'stop', action='defer', work_id=row['id'], revision=row['revision'],
                         wait_for='manual', reason='Checked')
        return _tool('end_turn', 'close', outcome='done')
    monkeypatch.setattr(agent.llm, 'chat', model)
    _tick()
    rid = calls[0]
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, '_runs', lambda: manager)
    assert manager.manifest(rid)['status'] == 'failed'
    assert work_exit.exhausted(list(manager.iter_events(rid, strict=True)))
    _tick(); tick(); tick(); _tick()
    row, = work_cases.rows()
    assert len(calls) == 4 and calls[:2] == [rid, rid] and calls[2] == calls[3] != rid
    assert row['run_ids'] == [calls[2]] and manager.manifest(calls[2])['status'] == 'done'


def test_old_alarm_requires_own_control(bench, monkeypatch):
    configure(monkeypatch)
    row = work_store.open_card(goal='Follow-up', origin='praxis:self')
    alarm = tasks.add('wake', 'Check', work_id=row['id'])
    calls = []
    def model(*a, **kw):
        calls.append(str(kw['messages'][-1]))
        if len(calls) == 1:
            return _tool('end_turn', 'bypass', outcome='done')
        return _tool('task_control', 'decision', action='done', evidence='Read the full file')
    monkeypatch.setattr(agent.llm, 'chat', model)
    assert asyncio.run(runner._fire_task(alarm))
    saved = work_store.card(row['id'])
    assert len(calls) == 2 and 'task_control' in calls[0]
    assert saved['status'] == 'done' and saved['decision_run'] == saved['run_ids'][-1]
    assert bench.manifest(saved['decision_run'])['status'] == 'done'


def test_missing_choice_cannot_land_after_restart(bench, monkeypatch):
    wid = ordinary(monkeypatch, bench)
    ctx = run_context.RunContext.create(kind='task_window', goal='Return', scope='owner',
                                        principal_id='praxis:self', work_id=wid)
    bench.create(ctx, 'unresolved')
    bench.transition(ctx.run_id, 'running')
    def attach(row):
        row['status'] = 'running'
        row['continuity']['claim'] = dict(run_id=ctx.run_id, revision=row['revision'] + 1)
    work_cases.update(wid, attach)
    work_store.attach_run(wid, ctx.run_id)
    reopened = run_manager.RunManager(bench.base)
    monkeypatch.setattr(agent, '_runs', lambda: reopened)
    with run_context.bind_run(ctx):
        assert 'Ход не закрыт' in agent.tool_end_turn('blocked', 'Missing verdict')
        assert not agent._finish_durable_run(ctx.run_id, 'done')
    assert reopened.manifest(ctx.run_id)['status'] == 'failed'
    assert work_store.card(wid)['continuity']['report_required']


def test_forget_warning_and_manual_reason(bench, monkeypatch):
    import json
    configure(monkeypatch)
    ctx = run_context.RunContext.create(kind='task_window', goal='Trial', scope='owner', principal_id='praxis:self')
    with run_context.bind_run(ctx):
        args = dict(action='accept', goal='Read', personal=True, next_move='Check', wait_for='manual')
        assert not json.loads(agent.tool_work(**args))['ok']
        saved = json.loads(agent.tool_work(**args, reason='Only on request'))
        assert saved['ok'] and work_exit.WARNING in saved['return_warning']
        assert not json.loads(agent.tool_work(action='finish', work_id=saved['id'], revision=9, evidence='X'))['ok']
        done = json.loads(agent.tool_work(action='finish', work_id=saved['id'], revision=1, evidence='X'))
        assert done['status'] == 'done' and work_exit.WARNING in done['return_warning']


def test_restart_after_rejected_text(bench, monkeypatch):
    from test_work_continuation_1912 import Crash
    import run_resume
    import pytest
    wid = ordinary(monkeypatch, bench)
    calls = []
    def model(*a, **kw):
        calls.append(str(kw['messages']))
        if len(calls) == 1:
            return _say('Conclusion only')
        if len(calls) == 2:
            return _tool('work', 'defer', action='defer', work_id=wid,
                         revision=work_store.card(wid)['revision'], wait_for='message')
        assert len(calls) == 3
        return _tool('end_turn', 'end', outcome='done')
    monkeypatch.setattr(agent.llm, 'chat', model)
    save = agent._persist_tool_loop_checkpoint
    def interrupt(**kw):
        save(**kw)
        if kw['iteration'] == 1:
            raise Crash
    with monkeypatch.context() as patch:
        patch.setattr(agent, '_persist_tool_loop_checkpoint', interrupt)
        with pytest.raises(Crash):
            tick()
    rid, = work_store.card(wid)['run_ids']
    agent.work_loop.release(rid)
    mgr = run_manager.RunManager(bench.base)
    monkeypatch.setattr(agent, '_runs', lambda: mgr)
    mgr.recover(run_ids=[rid])
    plan = run_resume.plan_resume(mgr, rid)
    assert plan.auto_resume and plan.kind == 'continue_checkpoint', plan.reason
    result = agent.resume_durable_run(rid)
    assert mgr.manifest(rid)['status'] == 'done', result
    assert len(calls) == 3 and 'Ход не закрыт' in calls[1]
    assert work_store.card(wid)['status'] == 'waiting'


def test_unlinked_start_is_not_a_decision(bench, monkeypatch, tmp_path):
    import forge
    configure(monkeypatch)
    ctx = run_context.RunContext.create(kind='chat_turn', scope='owner', principal_id='42', goal='Build',
                                        origin_chat_id='42', delivery_chat_id='42', origin_message_ids=[54])
    bench.create(ctx, 'start')
    bench.transition(ctx.run_id, 'running')
    monkeypatch.setattr(forge, '_resolve_target', lambda _: (tmp_path, 'isolated'))
    monkeypatch.setattr(forge, '_git_root', lambda _: None)
    monkeypatch.setattr(forge, '_arm_upstreams', lambda _: None)
    monkeypatch.setattr(forge, '_orientation_text', lambda _: 'Localized output')
    with run_context.bind_run(ctx):
        assert agent.tool_coding_session(action='start', goal='Build', isolation='direct') == 'Localized output'
        tid, = [p.name for p in forge.TASKS_DIR.glob('code-*')]
        assert tid in agent.tool_end_turn('done')
        work_cases.execute(ctx, 'accept', goal='Check', next_move='Read', slot=tid, report_required=True)
        assert not work_exit.pending(tmp_path, ctx, bench)
        assert 'Ход закрыт' in agent.tool_end_turn('done')


def test_old_alarm_consumed_wait_is_not_new_decision(bench, monkeypatch):
    configure(monkeypatch)
    monkeypatch.setenv('PRAXIS_WORK_LOOP', 'on')
    monkeypatch.setenv('PRAXIS_WORK_WAIT_FLOOR_SEC', '0')
    row = work_store.open_card(goal='Investigate', origin='praxis:self')
    alarm = tasks.add('wake', 'Wait then check', work_id=row['id'])
    calls = []
    def model(*a, **kw):
        calls.append(str(kw['messages']))
        if len(calls) == 1:
            return _tool('task_control', 'pause', action='wait', wake_on='Check again')
        if len(calls) == 2:
            return _tool('end_turn', 'bypass', outcome='done')
        assert len(calls) == 3
        return _tool('task_control', 'done', action='done', evidence='Checked')
    monkeypatch.setattr(agent.llm, 'chat', model)
    assert asyncio.run(runner._fire_task(alarm))
    rid, = work_store.card(row['id'])['run_ids']
    assert bench.manifest(rid)['status'] == 'paused'
    agent.work_loop.release(rid)
    result = agent.resume_durable_run(rid)
    assert len(calls) == 3 and 'Ход не закрыт' in calls[-1], result
    assert bench.manifest(rid)['status'] == 'done' and work_store.card(row['id'])['status'] == 'done'


def test_same_turn_sibling_is_resolved_before_seal(bench, monkeypatch):
    import json
    wid = ordinary(monkeypatch, bench)
    calls = []
    def model(*a, **kw):
        ctx = run_context.current_run()
        calls.append(str(kw['messages']))
        if len(calls) == 1:
            for root in ['hcode-00000002', 'wcode-00000003']:
                work_exit.bind(bench, ctx, 'batch', root, kind='event')
            refused = json.loads(agent.tool_work(action='finish', work_id=wid,
                revision=work_store.card(wid)['revision'], evidence='X', report_text='Answer'))
            assert not refused['ok'] and 'Сначала' in refused['error']
            assert work_store.card(wid)['status'] == 'running'
            for root in ['hcode-00000002', 'wcode-00000003']:
                work_cases.execute(ctx, 'accept', slot=root, personal=True, goal='Check',
                                   next_move='Read', wait_for='manual', reason='Review on request')
            return _tool('work', 'after', action='defer', work_id=wid, revision=work_store.card(wid)['revision'],
                         wait_for='document')
        assert len(calls) == 2
        return _tool('end_turn', 'end', outcome='done')
    monkeypatch.setattr(agent.llm, 'chat', model)
    tick()
    assert len(calls) == 2 and work_store.card(wid)['status'] == 'waiting'
