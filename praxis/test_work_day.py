"""A day with no Forge: real cards, scheduler, model frames, run store and outbox."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import agent
import mtproto_runner as runner
import run_context
import run_manager
import telegram_outbox
import work_cases
import work_dispatch
import work_store
import workshop
from test_bound_work_return import bench


def test_day(bench, tmp_path, monkeypatch):
    p = monkeypatch
    p.setenv('PRAXIS_CONTINUITY', '1')
    p.setenv('PRAXIS_OWNER_ID', '42')
    p.setenv('PRAXIS_BASE', str(tmp_path))
    p.setenv('PRAXIS_TOOLS_POINTERS', 'off')
    p.setattr(workshop, 'BASE', tmp_path)
    p.setattr(runner, 'OWNER_ID', 42)
    p.setattr(runner, '_owner_dm', lambda: (42, 'test'))
    p.setattr(runner.rooms, 'is_frozen', lambda *a, **k: False)
    p.setattr(runner, '_resolve_entity', AsyncMock(side_effect=lambda peer: peer))
    p.setattr(runner.addressed_replies, 'record_outbox', lambda *a: None)
    p.setattr(agent, '_pre_model_timing_enabled', lambda: False, raising=False)
    wire, calls = [], []

    async def send(peer, text, **kw):
        await kw['before_send']()
        wire.append((peer, kw['reply_to'], text))
        return SimpleNamespace(id=900 + len(wire)), kw['random_id']

    p.setattr(runner, '_send_message_idempotent', send)
    origin = agent.ChannelContext(chat_id='42', principal_id=42, is_dm=True, owner=True,
                                  origin_message_id=501, origin_text='Two requests')
    ctx = agent._create_durable_run(ctx=origin, kind='chat_turn', goal='Two requests', conversation='Two requests')
    now = datetime.now(timezone.utc)
    with run_context.bind_run(ctx):
        def accept(slot, **kwargs):
            result = json.loads(agent.tool_work(action='accept', slot=slot, goal=slot, next_move='Check '+slot,
                                                report_required=True, **kwargs))
            assert result['ok'], result
            return result['id']
        a = accept('estimate', wait_for='document', reply_to=501)
        b = accept('evening', wait_for='time', when=(now + timedelta(hours=5)).isoformat())
        assert a != b
    bench.transition(ctx.run_id, 'done', expected='running')
    private = agent.ChannelContext(chat_id=None, principal_id='praxis:self', is_dm=True,
                                  owner=False, known=True, _scope_override='owner')
    me = agent._create_durable_run(ctx=private, kind='task_window', goal='My time', conversation='My choice')
    with run_context.bind_run(me):
        own = json.loads(agent.tool_work(action='accept', goal='Book', next_move='Read chapter four',
                                         personal=True, wait_for='manual'))['id']
        assert all(w in agent.tool_my_agenda() for w in [a, b, own])
    bench.transition(me.run_id, 'done', expected='running')
    other = agent._create_durable_run(ctx=origin, kind='chat_turn', goal='Weather', conversation='Weather')
    bench.transition(other.run_id, 'done', expected='running')

    def restart():
        mgr = run_manager.RunManager(tmp_path)
        p.setattr(agent, '_runs', lambda: mgr)
        p.setattr(runner, '_DIRECT_OUTBOX', telegram_outbox.TelegramOutbox(tmp_path / 'outbox'))
        p.setattr(runner, '_ONE_MIND', asyncio.Lock())

    def model(*args, **kw):
        run = run_context.current_run(required=True)
        wid = run.work_id
        row = work_store.card(wid)
        frame = json.dumps(kw['messages'], ensure_ascii=False)
        calls.append((wid, run.run_id, frame))
        if len(calls) % 2:
            data = dict(action='finish', work_id=wid, revision=row['revision'], evidence='checked')
            if wid != own:
                data['report_text'] = 'Result: ' + row['goal']
            name = 'work'
        else:
            name, data = 'task_control', dict(action='done', evidence='decision recorded')
        if len(calls) > 6:
            raise AssertionError('unexpected model call')
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[
            dict(type='tool_use', name=name, id='act-'+str(len(calls)), input=data)])

    p.setattr(agent.llm, 'chat', model)
    restart()
    jobs = runner._clock_jobs()
    def tick():
        for name in ['schedule', 'continuity_reports']:
            asyncio.run(jobs[name][1]())
    tick()
    assert not calls
    dst = tmp_path / 'workspace/inbox/private/estimate.txt'
    dst.parent.mkdir(parents=True, exist_ok=True)
    p.setattr(workshop, 'inbox_accept', lambda *a, **k: (dst, ''))
    msg = SimpleNamespace(file=SimpleNamespace(name=dst.name, size=2), download_media=AsyncMock(return_value=None))
    doc = {}
    asyncio.run(runner._inbox_download(msg, receipt=doc))
    assert not doc
    work_dispatch.observe('42', 502, sender_id=42, reply_to=501, text='[Файл: estimate.txt]')
    tick()
    assert not calls
    dst.write_bytes(b'17')
    msg.download_media.return_value = str(dst)
    asyncio.run(runner._inbox_download(msg, receipt=doc))
    assert doc['size'] == 2
    for _ in range(2):
        work_dispatch.observe('42', 503, sender_id=42, reply_to=501, document=doc, text='Смета\u2028готова')
    restart()
    tick()
    assert [v[0] for v in calls] == [a, a], (calls and calls[-1][-1][-500:], work_store.card(a))
    assert 'Check estimate' in calls[0][2] and dst.name in calls[0][2] and 'Check evening' not in calls[0][2]
    assert wire == [(42, 501, 'Result: estimate')], work_store.card(a)
    restart()
    work_dispatch.observe('42', 503, sender_id=42, reply_to=501, document=doc)
    tick()
    assert len(calls) == 2 and len(wire) == 1
    assert work_store.card(b)['status'] == work_store.card(own)['status'] == 'waiting'
    with run_context.bind_run(me):
        choice = json.loads(agent.tool_work(action='revise', work_id=own, revision=1,
                                           next_move='Read chapter five', wait_for='ready'))
        assert choice['ok'], choice
    tick()
    assert [v[0] for v in calls[2:]] == [own, own] and 'Read chapter five' in calls[2][2]
    assert len(wire) == 1
    p.setattr(work_dispatch, 'time', SimpleNamespace(time=lambda: now.timestamp() + 6*3600))
    tick()
    tick()
    assert [v[0] for v in calls[4:]] == [b, b]
    assert wire == [(42, 501, 'Result: estimate'), (42, 501, 'Result: evening')]
    assert not work_cases.rows()
    for wid, rid, _ in calls[::2]:
        assert agent._runs().manifest(rid)['status'] == 'done'
        assert work_store.card(wid)['status'] == 'done'


def test_forge_is_an_input_not_a_second_wake(bench, tmp_path, monkeypatch):
    import forge
    from core import events, subagents
    from test_bound_work_return import _forge_child
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    monkeypatch.setenv('PRAXIS_BASE', str(tmp_path))
    monkeypatch.setenv('PRAXIS_FORGE_EVENTS', '1')
    monkeypatch.setattr(agent, '_pre_model_timing_enabled', lambda: False, raising=False)
    origin = agent.ChannelContext(chat_id=None, principal_id='praxis:self', is_dm=True,
                                  owner=False, known=True, _scope_override='owner')
    ctx = agent._create_durable_run(ctx=origin, kind='task_window', goal='My time', conversation='Trial')
    row = work_cases.execute(ctx, 'accept', goal='Trial', next_move='First plan', wait_for='manual', personal=True)
    task, child, unit = _forge_child(row, ctx.run_id)
    row = work_cases.execute(ctx, 'defer', work_id=row['id'], revision=1, wait_for='forge',
                             forge_task=task, forge_agent=child, next_move='Corrected plan')
    bench.transition(ctx.run_id, 'done', expected='running')
    key = subagents.event_key(task, child)
    events.emit('subagent_result', 'forge', {'task_id': task, 'agent_id': child}, dedup_key=key)
    generic, seen = [], []
    monkeypatch.setattr(agent, 'forge_event_turn', lambda batch: generic.extend(batch))

    def model(*args, **kw):
        run = run_context.current_run(required=True)
        seen.append((run.work_id, json.dumps(kw['messages'], ensure_ascii=False)))
        if len(seen) == 1:
            name = 'work'
            data = dict(action='finish', work_id=row['id'], revision=work_store.card(row['id'])['revision'],
                        evidence='Reviewed the direct worker receipt')
        elif len(seen) == 2:
            name, data = 'task_control', dict(action='done', evidence='Confirmed')
        else:
            raise AssertionError('duplicate')
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[
            dict(type='tool_use', name=name, id='act-'+str(len(seen)), input=data)])

    monkeypatch.setattr(agent.llm, 'chat', model)
    asyncio.run(runner._run_forge_event_pass())
    asyncio.run(runner._fire_due_tasks())
    assert not generic and not seen
    forge._atomic_json(unit / 'result.json', {'status':'done', 'summary':'needle'})
    digest = work_cases.forge_receipt(row)['result_sha256']
    stop = tmp_path / 'memory/.control/autonomy-paused.json'
    stop.parent.mkdir(exist_ok=True)
    stop.write_text('{}')
    asyncio.run(runner._fire_due_tasks())
    assert not seen
    stop.unlink()
    for _ in range(2):
        asyncio.run(runner._fire_due_tasks())
        asyncio.run(runner._run_forge_event_pass())
    assert not generic and len(seen) == 2 and seen[0][0] == row['id']
    assert digest in seen[0][1] and 'Corrected plan' in seen[0][1] and 'First plan' not in seen[0][1]
    assert work_store.card(row['id'])['status'] == 'done'
    assert not events.undelivered()


def test_admitted_dm_document(tmp_path, monkeypatch):
    from test_epoch_revision_receipts_2010 import IncomingEpochReceipts
    fx = IncomingEpochReceipts()
    fx.setUp()
    try:
        monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
        monkeypatch.setattr(work_store, 'BASE', tmp_path)
        monkeypatch.setattr(workshop, 'BASE', tmp_path)
        monkeypatch.setattr(runner, 'OWNER_ID', 42)
        monkeypatch.setattr(runner, '_under_tests', lambda: True)
        ctx = run_context.RunContext.create(kind='chat_turn', goal='Doc', scope='owner', principal_id='42',
                                            origin_chat_id='42', origin_message_ids=[7], delivery_chat_id='42')
        dst = tmp_path / 'workspace/inbox/private/input.txt'
        dst.parent.mkdir(parents=True)
        dst.write_bytes(b'42')
        monkeypatch.setattr(workshop, 'inbox_accept', lambda *a, **k: (dst, ''))
        for mid, label in [(6101, 'price'), (6102, 'deadline')]:
            case = work_cases.execute(ctx, 'accept', goal=label, next_move='Check', slot=label,
                                      wait_for='document', reply_to=mid-1, report_required=False)
            ev = fx.event(mid, 'Attached')
            ev.is_private = True
            ev.chat_id = ev.sender_id = ev.sender.id = 42
            msg = ev.message
            msg.out = False
            msg.reply_to_msg_id = mid-1
            msg.document = SimpleNamespace(mime_type='text/plain', attributes=[])
            msg.file = SimpleNamespace(name='input.txt', size=2)
            msg.download_media = AsyncMock(return_value=str(dst))
            asyncio.run(runner.on_new(ev))
            observed = work_store.card(case['id'])['continuity']['event']
            assert observed['message_id'] == mid and observed['document']['size'] == 2
        assert {r['continuity']['event']['message_id'] for r in work_cases.rows()} == {6101, 6102}
    finally:
        fx.doCleanups()


def test_accept_crash_after_decision_before_tool_result(bench, monkeypatch):
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    ctx = run_context.RunContext.create(kind='task_window', principal_id='praxis:self', scope='owner', goal='Read')
    bench.create(ctx, 'Personal')
    bench.transition(ctx.run_id, 'running')
    args = dict(action='accept', personal=True, goal='Read', next_move='Second page', wait_for='manual')
    key = agent._tool_idempotency_key(ctx, 'open1', 'work', args)
    assert key
    bench.start_tool(ctx.run_id, 'open1', 'work', args, side_effect=True, idempotency_key=key)
    first = work_cases.execute(ctx, _call_id='open1', **args)
    bench.recover(run_ids=[ctx.run_id])
    assert bench.manifest(ctx.run_id)['status'] == 'paused'
    assert bench.outstanding_tools(ctx.run_id)['open1']['idempotent']
    assert work_cases.execute(ctx, _call_id='open1', **args) == first
    assert work_cases.rows() == [first]


def test_personal_window_uses_one_return(bench, monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    monkeypatch.setenv('PRAXIS_TOOLS_POINTERS', 'off')
    monkeypatch.setattr(agent, '_self_intent_eligible', lambda goal: True)
    heuristic = Mock()
    monkeypatch.setattr(agent.promises, 'note_self_intent', heuristic)
    def call(name, **args):
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(type='tool_use', id=name, name=name, input=args)])
    model = Mock(side_effect=[call('work', action='accept', personal=True, goal='Music', next_move='Listen', wait_for='manual'),
                              call('task_control', action='done', evidence='Registered')])
    monkeypatch.setattr(agent.llm, 'chat', model)
    agent.task_window('Free choice', transport='connected')
    assert model.call_count == 2
    assert work_cases.rows()[0]['continuity']['personal']
    heuristic.assert_not_called()


def test_two_actual_payloads_one_report(bench, tmp_path, monkeypatch):
    """The answer must be derived from the tool results, not from two status bits."""
    import forge
    import hashlib
    import secrets
    import re
    from test_bound_work_return import _forge_child
    p = monkeypatch
    p.setenv('PRAXIS_CONTINUITY', '1')
    p.setenv('PRAXIS_OWNER_ID', '42')
    p.setenv('PRAXIS_BASE', str(tmp_path))
    p.setenv('PRAXIS_TOOLS_POINTERS', 'off')
    p.setattr(agent, '_pre_model_timing_enabled', lambda: False, raising=False)
    p.setattr(runner, '_owner_dm', lambda: (42, 'test'))
    p.setattr(runner.rooms, 'is_frozen', lambda *a, **k: False)
    p.setattr(runner, '_resolve_entity', AsyncMock(side_effect=lambda peer: peer))
    p.setattr(runner.addressed_replies, 'record_outbox', lambda *a: None)
    p.setattr(forge, 'TASKS_DIR', tmp_path / 'memory/.forge/tasks')
    p.setattr(runner, '_DIRECT_OUTBOX', telegram_outbox.TelegramOutbox(tmp_path / 'outbox'))
    origin = agent.ChannelContext(chat_id='42', principal_id=42, is_dm=True, owner=True,
                                  origin_message_id=711, origin_text='Compare both')
    ctx = agent._create_durable_run(ctx=origin, kind='chat_turn', goal='Compare', conversation='Compare both')
    row = work_cases.execute(ctx, 'accept', goal='Compare', next_move='Read both', wait_for='manual', report_required=True)
    wid = row['id']
    workers = [_forge_child(row, ctx.run_id, child_id='agent-1000000'+n) for n in ('1', '2')]
    selection = [dict(forge_task=t, forge_agent=a) for t, a, _ in workers]
    work_cases.execute(ctx, 'defer', work_id=wid, revision=1, wait_for='all', workers=selection)
    bench.transition(ctx.run_id, 'done', expected='running')
    seen, wire, expected = [], [], []

    async def send(peer, text, **kw):
        await kw['before_send']()
        wire.append((peer, kw['reply_to'], text))
        return SimpleNamespace(id=718), kw['random_id']

    def model(*args, messages, tools, **kw):
        frame = json.dumps(messages, ensure_ascii=False)
        seen.append(frame)
        turn = len(seen)
        def call(name, **data):
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[
                dict(type='tool_use', name=name, id='read-'+str(turn), input=data)])
        if turn == 1:
            assert all(value not in frame for value in expected)
            assert 'payload_sha256' in frame
            assert 'unified' in str(next(t for t in tools if t.get('name') == 'my_agenda'))
            return call('my_agenda', view='work', root=wid)
        if turn in (2, 3):
            # Select by the two exact result hashes actually exposed in the first input.
            task, aid, unit = workers[turn - 2]
            digest = hashlib.sha256((unit / 'result.json').read_bytes()).hexdigest()
            assert digest in seen[0] and aid in seen[0] and task in seen[0]
            assert 'execution_count' in frame or 'executions' in frame
            return call('coding_agent', action='payload', kind='result', task_id=task,
                        agent_id=aid, payload_sha256=digest)
        if turn == 4:
            found = list(dict.fromkeys(re.findall(r'proof_[a-f0-9]{16}', frame)))
            assert found == expected, frame[-1500:]
            return call('work', action='finish', work_id=wid, revision=work_store.card(wid)['revision'],
                        evidence='Read both worker records', report_text=' + '.join(found))
        assert turn == 5
        return call('task_control', action='done', evidence='Confirmed')

    p.setattr(agent.llm, 'chat', model)
    p.setattr(runner, '_send_message_idempotent', send)
    for i, (tid, aid, unit) in enumerate(workers):
        expected.append('proof_' + secrets.token_hex(8))
        forge._atomic_json(unit / 'request.json', dict(id=aid, task_id=tid))
        forge._atomic_json(unit / 'result.json', dict(status='done', finished=datetime.now(timezone.utc).isoformat(),
                                                      summary=expected[-1]))
        manifest = forge._task_file(tid)
        forge._atomic_json(manifest, dict(json.loads(manifest.read_bytes()), status='active', root=str(tmp_path)))
        if i == 0:
            asyncio.run(runner._fire_due_tasks())
            assert not seen
            p.setattr(agent, '_runs', lambda: run_manager.RunManager(tmp_path))
    for _ in range(2):
        asyncio.run(runner._fire_due_tasks())
        asyncio.run(runner._clock_jobs()['continuity_reports'][1]())
    assert wire == [(42, 711, ' + '.join(expected))], (len(seen), seen[-1][-1500:] if seen else '', work_store.card(wid))
    assert len(seen) == 5 and work_store.card(wid)['status'] == 'done'
