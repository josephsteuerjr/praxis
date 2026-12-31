"""Voluntary commitments: scripted decisions, simulated transport, real case and run stores."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import agent
import forge
import mtproto_runner as runner
import run_context
import run_manager
import tasks
import telegram_outbox
import work_cases
import work_delivery
import work_dispatch
import work_lifecycle
import work_store
from test_bound_work_return import bench
from test_work_continuation_1912 import _tool
from test_work_exit import configure, tick
from test_work_reporting_2112 import pilot


SAY = 'Сверю дерево и пришлю результат.'
JOB = dict(goal='Сверить дерево', next_move='Сравнить файлы и ответить', report_required=True)
RESULT = 'Проверила: три файла совпали.'


def close():
    return _tool('end_turn', 'close', outcome='done', note='Следующий шаг: сверить дерево')


def chat(peer=42):
    channel = agent.ChannelContext(chat_id=str(peer), principal_id=peer, is_dm=True, owner=peer == 42,
                                   known=peer == 42, origin_message_id=88, origin_text='Проверишь архив?')
    return agent.voice_turn_envelope(str(peer), channel.origin_text, 'Test', ctx=channel)


def settle(turn):
    assert not turn.failed and not turn.deferred
    assert agent.run_delivery_completed(turn.run_id, silent=True)


@pytest.fixture
def io(bench, monkeypatch, tmp_path):
    p = monkeypatch
    configure(p)
    frames, wire = [], []
    def model(*a, **kw):
        frames.append((run_context.current_run(), str(kw['messages']),
                       {t.get('name'): t for t in kw['tools']}))
        assert len(frames) < 14
        return fx.step(len(frames))
    def reply(peer, text, parent):
        wire.append((peer, text, work_store.task_ids()))
        return 'message_id=89'
    async def send(peer, text, **kw):
        await kw['before_send']()
        wire.append((peer, text, kw['reply_to']))
        return SimpleNamespace(id=91), kw['random_id']
    def restart():
        mgr = run_manager.RunManager(tmp_path)
        p.setattr(agent, '_runs', lambda: mgr)
        p.setattr(runner, '_ONE_MIND', asyncio.Lock())
        p.setattr(runner, '_DIRECT_OUTBOX', telegram_outbox.TelegramOutbox(tmp_path / 'outbox'))
    p.setenv('PRAXIS_BASE', str(tmp_path))
    p.setenv('PRAXIS_OWNER_ID', '42')
    p.setattr(runner, 'OWNER_ID', 42)
    p.setattr(runner, '_owner_dm', lambda: (42, 'test'))
    p.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
    p.setattr(runner, '_self_id', None)
    p.setattr(runner, '_resolve_entity', AsyncMock(side_effect=lambda peer: peer))
    p.setattr(runner, '_send_message_idempotent', send)
    p.setattr(runner.rooms, 'is_frozen', lambda *a, **k: False)
    p.setattr(runner.addressed_replies, 'record_outbox', lambda *a: None)
    p.setattr(agent.llm, 'chat', model)
    p.setitem(agent._TELETHON, 'reply', reply)
    p.setattr(agent, 'tool_journal', lambda *a, **k: None)
    fx = SimpleNamespace(wire=wire, frames=frames, restart=restart)
    return fx


def test_plain_reply_and_note_do_not_accept(io):
    io.step = lambda n: _tool('reply', 'say', text=SAY) if n == 1 else close()
    settle(chat(555))
    io.restart()
    tick()
    assert io.wire == [('555', SAY, [])]
    assert not work_store.task_ids() and len(io.frames) == 2


def test_reply_to_report(io):
    def step(n):
        ctx = run_context.current_run()
        if n == 1:
            return _tool('reply', 'say', text=SAY, commitment=JOB)
        if n == 3:
            row = work_store.card(ctx.work_id)
            return _tool('work', 'resolve', action='finish', work_id=ctx.work_id, revision=row['revision'],
                         evidence='Matched three files', report_text=RESULT)
        return close()
    io.step = step
    turn = chat()
    wid, = work_store.task_ids()
    assert io.wire == [('42', SAY, [wid])]
    assert 'commitment' in io.frames[0][2]['reply']['input_schema']['properties']
    assert wid in io.frames[1][1] and len(io.frames) == 2
    tick()
    assert not work_store.card(wid)['run_ids']
    settle(turn)
    io.restart()
    tick()
    assert io.frames[2][0].work_id == wid and io.frames[2][0].run_id != turn.run_id
    assert work_store.card(wid)['status'] == 'verifying'
    for _ in range(2):
        io.restart()
        asyncio.run(work_delivery.tick(runner))
        tick()
    assert io.wire == [('42', SAY, [wid]), (42, RESULT, 88)]
    row = work_store.card(wid)
    assert row['status'] == 'done' and len(row['run_ids']) == 1
    assert row['continuity']['report']['receipt']['message_id'] == 91


def test_unknown_contact_separate_send_before_closing(io, monkeypatch):
    def step(n):
        ctx = run_context.current_run()
        if n == 1:
            return _tool('reply', 'invalid', text=SAY, commitment=JOB)
        if n == 2:
            assert not io.wire and not work_store.task_ids()
            return _tool('reply', 'take', text=SAY, commitment=dict(JOB, report_required=False, when=None))
        if n == 4:
            return _tool('send_message', 'answer', to='555', text=RESULT)
        if n == 5:
            assert 'message_id=90' in io.frames[-1][1]
            return _tool('work', 'done', action='finish', work_id=ctx.work_id,
                         revision=work_store.card(ctx.work_id)['revision'], evidence='message_id=90')
        return close()
    monkeypatch.setitem(agent._TELETHON, 'send_message', lambda to, text: io.wire.append((to, text)) or 'message_id=90')
    io.step = step
    settle(chat(555))
    wid, = work_store.task_ids()
    io.restart()
    tick(); tick()
    assert 'без автоотчёта' in io.frames[3][1] and '555' in io.frames[3][1]
    assert io.wire == [('555', SAY, [wid]), ('555', RESULT)]
    assert work_store.card(wid)['status'] == 'done'
    assert not work_store.card(wid)['continuity']['report']


def test_linked_source_requires_route_then_reports_obstacle_after_restart(io, tmp_path, monkeypatch):
    p = monkeypatch
    root = 'code-1234abcd'
    p.setenv('PRAXIS_LINKED_WORK', 'pilot-v2')
    p.setenv('PRAXIS_FORGE_EVENTS', '1')
    pilot(p)
    p.setattr(forge, 'BASE', tmp_path)
    p.setattr(forge, 'TASKS_DIR', tmp_path / 'memory/.forge/tasks')
    p.setattr(forge, '_id', lambda prefix: root)
    p.setattr(forge, '_git_root', lambda path: None)
    p.setattr(forge, '_arm_upstreams', lambda *a: None)
    p.setattr(forge, '_orientation_text', lambda row: 'coding-задача ' + row['id'])
    p.setitem(agent._TELETHON, 'linked_report', runner._sync_linked_report)
    p.setattr(runner, '_threadsafe_result', lambda fn, timeout: asyncio.run(fn()))
    target = tmp_path / 'src'
    target.mkdir()
    notice = 'Нужен исходный архив.'
    def step(n):
        if n == 1:
            return _tool('coding_session', 'open', action='start', goal='Compare two builds',
                         isolation='direct', target=str(target), success_criteria=['Archives compared'],
                         work=dict(action='accept', bounds='offline', next_move='Check input', report_required=True))
        if n in (2, 4):
            return _tool('reply', f'say-{n}', text=SAY, linked_task_id=root)
        if n == 3:
            assert not io.wire and 'arm its return' in io.frames[-1][1]
            return _tool('remind_self', 'alarm', kind='linked_window', target=root,
                         when='now', goal='Check input')
        if n == 5:
            # A read failure between registration and network cannot retire a valid promise.
            ctx = run_context.current_run()
            read = type(tasks.TASKS).read_text
            def unavailable(path, *a, **k):
                if path == tasks.TASKS:
                    raise failure('fixture: temporarily unavailable')
                return read(path, *a, **k)
            for failure in (FileNotFoundError, OSError):
                with p.context() as fault:
                    fault.setattr(type(tasks.TASKS), 'read_text', unavailable)
                    with pytest.raises(failure):
                        agent.work_hand.check_reply(tmp_path, ctx, 'say-4', dict(linked_task_id=root))
            assert root in agent.work_hand.check_reply(tmp_path, ctx, 'say-4', dict(linked_task_id=root))
        if n == 6:
            return _tool('coding_session', 'status', action='status', task_id=root)
        if n == 7:
            row = work_lifecycle.read(tmp_path, root)
            return _tool('coding_session', 'block', action='work', task_id=root,
                         work=dict(action='block', revision=row['revision'], reason='No second archive',
                                   next_move='Compare after receipt', results=[], blocked_by='Sender', report_text=notice))
        if n == 8:
            rev = work_lifecycle.last_decision(work_lifecycle.read(tmp_path, root))['revision']
            return _tool('coding_session', 'report', action='work', task_id=root,
                         work=dict(action='report', revision=rev))
        return close()
    io.step = step
    turn = chat()
    assert len(io.frames) == 5, io.frames[-1][1][-1200:]
    settle(turn)
    assert io.wire == [('42', SAY, [])] and len(tasks.due()) == 1
    io.restart()
    for _ in range(2):
        asyncio.run(runner._fire_due_tasks())
    assert len(io.frames) == 9, io.frames[-1][1][-1200:]
    assert io.frames[5][0].run_id != turn.run_id and not tasks.list_open()
    assert io.wire == [('42', SAY, []), (42, notice, 88)]
    assert work_lifecycle.view(work_lifecycle.read(tmp_path, root))['final_report_due']
    assert not work_store.task_ids()


@pytest.mark.parametrize('bad', [{}, False, dict(JOB, wait_for='manual'), dict(JOB, wait_for='time'),
                                 dict(JOB, when='invalid'), dict(JOB, wait_for='forge'),
                                 dict(JOB, action='finish'), dict(JOB, report_required=1)])
def test_invalid_choice_never_sends_or_registers(io, bad):
    io.step = lambda n: _tool('reply', 'say', text=SAY, commitment=bad) if n == 1 else close()
    settle(chat())
    assert not io.wire and not work_store.task_ids()
    assert '[work]' in io.frames[1][1]


def test_failed_registration_and_failed_delivery_are_different(io, monkeypatch):
    def fail(*a, **k):
        raise OSError('fixture')
    io.step = lambda n: _tool('reply', 'say', text=SAY, commitment=JOB) if n == 1 else close()
    with monkeypatch.context() as p:
        p.setattr(work_cases, '_save', fail)
        settle(chat())
    assert not work_cases.rows() and not io.wire
    io.frames.clear()
    def refused(*a):
        io.wire.append(a)
        return agent.DirectSendRefusal('not_sent')
    monkeypatch.setitem(agent._TELETHON, 'reply', refused)
    def step(n):
        return _tool('reply', f'say-{n}', text=SAY, commitment=JOB) if n < 3 else close()
    io.step = step
    settle(chat())
    row, = work_cases.rows()
    assert len(io.wire) == 1 and row['revision'] == 1
    assert 'not_sent' in io.frames[1][1] and row['id'] in io.frames[1][1]
    assert 'existing or changed' in io.frames[2][1]
    # Refusal of the acknowledgement is not withdrawal of the accepted work.
    io.restart()
    wid = row['id']
    io.step = lambda n: (_tool('work', 'resolve', action='finish', work_id=wid,
                                revision=work_store.card(wid)['revision'], evidence='checked', report_text=RESULT)
                         if n == 4 else close())
    tick(); tick()
    asyncio.run(work_delivery.tick(runner))
    assert work_store.card(wid)['status'] == 'done' and len(work_store.card(wid)['run_ids']) == 1
    assert len(io.wire) == 2 and io.wire[-1] == (42, RESULT, 88)


def real_queue(io, monkeypatch):
    p = monkeypatch
    io.restart()
    p.setenv('PRAXIS_TOOLS_POINTERS', 'on')
    p.setitem(agent._TELETHON, 'reply', runner._sync_reply)
    p.setitem(agent._TELETHON, 'project_direct_outbox_acceptance', runner._project_direct_outbox_acceptance)
    p.setattr(runner, '_threadsafe_result', lambda fn, timeout: asyncio.run(fn()))
    p.setattr(runner, '_resolve_entity', AsyncMock(return_value=SimpleNamespace(id=42, first_name='Test')))
    p.setattr(runner, '_DIRECT_OUTBOX_RECONCILED', set())
    async def send(peer, text, **kw):
        if kw.get('before_send'):
            await kw['before_send']()
        io.wire.append((peer.id, text, work_store.task_ids()))
        return SimpleNamespace(id=92), kw['random_id']
    p.setattr(runner, '_send_message_idempotent', send)


def test_real_reply_queue_and_timed_return(io, monkeypatch):
    p = monkeypatch
    real_queue(io, p)
    choice = dict(JOB, wait_for='time', when='2099-12-29T13:00:00+04:00', slot='later')
    io.step = lambda n: _tool('reply', 'say', text=SAY, commitment=choice) if n == 1 else close()
    turn = chat()
    wid, = work_store.task_ids()
    assert io.wire == [(42, SAY, [wid])], io.frames[-1][1][-1200:]
    settle(turn)
    io.restart()
    entry, = runner._DIRECT_OUTBOX.accepted()
    assert entry['key'] == f'telegram-outbox:{turn.run_id}:tool:say'
    assert entry['payload'] == {'text': SAY}
    assert work_store.card(wid)['continuity']['source']['call_id'] == 'say'
    tick()
    assert not work_store.card(wid)['run_ids']
    assert 'commitment' in io.frames[0][2]['reply']['input_schema']['properties']
    assert wid in io.frames[1][1]
    p.setattr(work_dispatch, 'time', SimpleNamespace(time=lambda: work_store.card(wid)['continuity']['when']))
    io.step = lambda n: (_tool('work', 'resolve', action='finish', work_id=wid,
                                revision=work_store.card(wid)['revision'], evidence='checked', report_text=RESULT)
                         if n == 3 else close())
    tick(); tick()
    assert 'work' in io.frames[2][2]
    assert work_store.card(wid)['status'] == 'verifying'
    assert len(io.wire) == 1 and len(io.frames) == 4


def test_paused_clock_holds_only_opt_in(io, tmp_path):
    pause = tmp_path / 'memory/.control/autonomy-paused.json'
    pause.parent.mkdir(parents=True, exist_ok=True)
    pause.write_text('{}')
    def step(n):
        if n == 1:
            return _tool('reply', 'say', text=SAY, commitment=JOB)
        if n == 2:
            return _tool('reply', 'plain', text='Привет!')
        return close()
    io.step = step
    settle(chat())
    assert 'automatic returns paused' in io.frames[1][1]
    assert io.wire == [('42', 'Привет!', [])] and not work_store.task_ids()


@pytest.mark.parametrize('late', [False, True])
def test_cancel_before_wire_or_before_late_ack(io, monkeypatch, late):
    real_queue(io, monkeypatch)
    def cancel(ctx):
        row, = work_cases.rows()
        work_cases.execute(ctx, 'cancel', work_id=row['id'], revision=1, reason='Superseded')
    async def delayed(peer, text, **kw):
        if not late:
            cancel(run_context.current_run())
        await kw['before_send']()
        io.wire.append(text)
        raise ConnectionError('missing ACK')
    monkeypatch.setattr(runner, '_send_message_idempotent', delayed)
    io.step = lambda n: _tool('reply', 'say', text=SAY, commitment=dict(JOB, slot='late', report_required=False))
    turn = chat()
    assert io.wire == ([SAY] if late else []) and len(io.frames) == 1
    io.restart()
    mgr = agent._runs()
    rid = turn.run_id
    assert mgr.manifest(rid)['status'] == 'paused'
    wid, = work_store.task_ids()
    key = f'telegram-outbox:{rid}:tool:say'
    box = runner._DIRECT_OUTBOX
    if late:
        cancel(mgr.context(rid))
        box.mark_accepted(key, message_id=93)
        entry = box.get(key)
        assert agent.run_direct_outbox_accepted(entry) and agent.run_direct_outbox_accepted(entry)
        result, = [e for e in mgr.iter_events(rid) if e['kind'] == 'tool_result']
        head = result['result']['inline']['head']
        assert wid in head and 'message_id=93' in head and io.wire == [SAY]
    else:
        entry = box.get(key)
        assert entry['state'] in ('retry', 'pending')
        with pytest.raises(runner.DirectOutboxUnsendable):
            asyncio.run(runner._send_direct_outbox_entry(entry))
        assert not io.wire
    assert work_store.card(wid)['status'] == 'cancelled'


def test_restart_after_accept_before_first_send(io, monkeypatch):
    import run_resume
    from test_work_continuation_1912 import Crash
    real_queue(io, monkeypatch)
    save = work_cases._save
    def interrupt(*a, **k):
        save(*a, **k)
        raise Crash
    io.step = lambda n: _tool('reply', 'say', text=SAY, commitment=JOB) if n == 1 else close()
    with monkeypatch.context() as p:
        p.setattr(work_cases, '_save', interrupt)
        with pytest.raises(Crash):
            chat()
    row, = work_cases.rows()
    assert not io.wire
    rid = row['continuity']['source']['run_id']
    agent.work_loop.release(rid)
    io.restart()
    mgr = agent._runs()
    mgr.recover(run_ids=[rid])
    plan = run_resume.plan_resume(mgr, rid)
    assert plan.auto_resume, plan.reason
    result = agent.resume_durable_run(rid)
    assert io.wire == [(42, SAY, [row['id']])], result
    assert work_cases.rows() == [row]
    assert len(runner._DIRECT_OUTBOX.accepted()) == 1


def test_missing_first_ack_then_resume_return_and_report(io, monkeypatch):
    real_queue(io, monkeypatch)
    async def delayed(peer, text, **kw):
        await kw['before_send']()
        io.wire.append((peer.id, text))
        raise ConnectionError('missing ACK')
    monkeypatch.setattr(runner, '_send_message_idempotent', delayed)
    def step(n):
        ctx = run_context.current_run()
        if n == 1:
            return _tool('reply', 'say', text=SAY, commitment=JOB)
        if n == 3:
            return _tool('work', 'resolve', action='finish', work_id=ctx.work_id,
                         revision=work_store.card(ctx.work_id)['revision'], evidence='checked', report_text=RESULT)
        return close()
    io.step = step
    turn = chat()
    rid = turn.run_id
    wid, = work_store.task_ids()
    io.restart()
    mgr = agent._runs()
    assert mgr.manifest(rid)['status'] == 'paused'
    tick()
    assert not work_store.card(wid)['run_ids'] and io.wire == [(42, SAY)]
    key = f'telegram-outbox:{rid}:tool:say'
    box = runner._DIRECT_OUTBOX
    box.mark_accepted(key, message_id=93)
    assert agent.run_direct_outbox_accepted(box.get(key))
    resumed = agent.resume_durable_run(rid)
    assert len(io.frames) == 2 and wid in io.frames[1][1], resumed
    if mgr.manifest(rid)['status'] != 'done':
        assert agent.run_delivery_completed(rid, silent=True)
    assert mgr.manifest(rid)['status'] == 'done'
    io.restart()
    tick(); tick()
    assert work_store.card(wid)['status'] == 'verifying'
    async def report(peer, text, **kw):
        await kw['before_send']()
        io.wire.append((peer.id, text, kw['reply_to']))
        return SimpleNamespace(id=94), kw['random_id']
    monkeypatch.setattr(runner, '_send_message_idempotent', report)
    for _ in range(2):
        asyncio.run(work_delivery.tick(runner))
        tick()
    row = work_store.card(wid)
    assert row['status'] == 'done' and len(row['run_ids']) == 1
    assert row['continuity']['report']['receipt']['message_id'] == 94
    assert io.wire == [(42, SAY), (42, RESULT, 88)]


@pytest.mark.parametrize('draft', ['Ответ по делу: 包括 ту запись за 25.09 ', 'микс: 训练 отдельно и рантайм训练ный хвост'])
def test_ack_after_language_context_is_gone(io, monkeypatch, draft):
    real_queue(io, monkeypatch)
    monkeypatch.setenv('PRAXIS_CJK_VKLADKI_LLM', '0')
    convo = '训练 数据 质量 模型 训练 数据 实验 训练 corpus'
    expected = agent._strip_generation_artifacts(draft, convo)[0]
    assert expected != draft and expected != agent._strip_generation_artifacts(draft)[0]
    async def delayed(peer, text, **kw):
        await kw['before_send']()
        io.wire.append(text)
        raise ConnectionError('missing ACK')
    monkeypatch.setattr(runner, '_send_message_idempotent', delayed)
    def respond(n):
        agent._TURN_CONVO.set(convo)
        return _tool('reply', 'say', text=draft, commitment=JOB)
    io.step = respond
    turn = chat()
    assert io.wire == [expected]
    io.restart()
    assert not agent._TURN_CONVO.get()
    key = f'telegram-outbox:{turn.run_id}:tool:say'
    box = runner._DIRECT_OUTBOX
    box.mark_accepted(key, message_id=93)
    with pytest.raises(agent.DurableExecutionError):
        agent.run_direct_outbox_accepted(dict(box.get(key), payload={'text': 'wrong receipt'}))
    assert agent.run_direct_outbox_accepted(box.get(key))
    assert len(work_store.task_ids()) == 1 and len(io.wire) == 1
