"""Voluntary promises through the real local archive, case, run and alarm stores."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import agent
import forge
import frame_language as language
import owner_stop
import run_context
import run_manager
import run_resume
import tasks
import tool_report
import transport
import work_cases as cases
import work_exit
import work_hand
import work_lifecycle as linked
import work_loop
import work_store as store
from localharness import case_dispatch, linked_delivery
from localharness.alarm_clock import AlarmClock
from t_case_delivery_2612 import TEXT, chat, window
from t_two_errands_2612 import feedback
from test_work_continuation_1912 import Crash, _tool


SAY = 'Проверю сборку · aperçu {valeur} [42]'
JOB = dict(goal='Compare α and β', next_move='Check input', report_required=True)
ROOT = 'code-a1b2c3d4'


@pytest.fixture
def io(window, monkeypatch, tmp_path):
    p = monkeypatch
    for key, value in dict(WORK_EXIT='decision-v1', CHAT_REPLY_HAND='on', WORK_LOOP='off',
                           TOOLS_POINTERS='off', LINKED_WORK='pilot-v2', FORGE_EVENTS='1').items():
        p.setenv('PRAXIS_' + key, value)
    p.setattr(agent, '_TELETHON', {})
    p.setattr(agent, 'TOOL_IMPL', dict(agent.TOOL_IMPL))
    transport.install(agent, window.adapter.desks)
    for module, name, value in (
        (agent.turns, 'PATH', tmp_path / 'memory/turns.jsonl'), (agent.turns, 'ARCHIVE_DIR', tmp_path / 'memory/self'),
        (agent.llm, 'configured', lambda: True), (agent, '_mailbox_evidence', lambda: ''),
        (agent, '_mailbox_frame_block', lambda: ''), (tasks, 'TASKS', tmp_path / 'memory/tasks.json'),
        (forge, 'BASE', tmp_path), (forge, 'TASKS_DIR', tmp_path / 'memory/.forge/tasks'),
        (forge, 'STATE_DIR', tmp_path / 'memory/.forge'), (tasks, 'add', tasks.add), (tasks, '_save', tasks._save),
    ):
        p.setattr(module, name, value)
    diary, frames = [], []
    p.setattr(agent, 'tool_journal', lambda text, **kw: diary.append(text))
    chan = agent.ChannelContext(owner=True, known=True, addressed=True, is_dm=True, chat_id=window.room)

    def model(*args, messages, tools, system, **kw):
        frames.append((run_context.current_run(), messages, {t.get('name'): t for t in tools}, str(system)))
        assert len(frames) < 14
        return fixture.step(len(frames))

    def voice():
        source = 'note:20261226T101102000003Z__to__' + window.room
        with window.adapter.owner_note(window.room, source):
            return agent.voice_turn_envelope(window.room, 'Inspect the inputs', 'Owner', ctx=chan)

    def restart():
        manager = run_manager.RunManager(tmp_path)
        p.setattr(agent, '_RUN_MANAGER', manager)
        # Reinstall all four adapter seams. Merely swapping _RUN_MANAGER
        # leaves create() without its reservation/activation callback.
        for module, name in ((agent, '_create_durable_run'), (agent, 'resume_durable_run'),
                             (agent.run_snapshot, 'write'), (agent._AgentResumeRuntime, '_validate_current_authority')):
            p.setattr(module, name, getattr(module, name).__wrapped__)
        p.setattr(agent, '_helene_continuity', None)
        window.adapter.install()
        if clock := getattr(window.adapter, 'alarm_clock', None):
            manager.focus_presented = clock.focus_presented
        return manager

    def invoke(ctx, cid='say', *, replay=False, **extras):
        args = dict(text=SAY, **extras)
        key = agent._tool_idempotency_key(ctx, cid, 'reply', args)
        agent._runs().start_tool(ctx.run_id, cid, 'reply', args, side_effect=True, idempotency_key=key)
        execution = dict(tool='reply', run_id=ctx.run_id, call_id=cid, args=args,
                         idempotency_key=key, replay='idempotency_key' if replay else '')
        slot = tool_report.new()
        with run_context.bind_run(ctx):
            token = agent._TOOL_EXECUTION.set(execution)
            route = agent._TURN_CHANNEL.set(chan)
            report = tool_report.attach(slot)
            try:
                value = agent.tool_reply(**args)
                return slot['outcome'], value
            finally:
                tool_report.detach(report)
                agent._TURN_CHANNEL.reset(route)
                agent._TOOL_EXECUTION.reset(token)

    p.setattr(agent.llm, 'chat', model)
    fixture = SimpleNamespace(win=window, chan=chan, frames=frames, diary=diary, voice=voice,
                              restart=restart, invoke=invoke, tick=lambda: case_dispatch.tick(window.adapter))
    return fixture


def end():
    return _tool('end_turn', 'close', outcome='done', note='I will check it later')


def settle(turn):
    assert not turn.failed and not turn.deferred
    assert agent.run_delivery_completed(turn.run_id, silent=True)


def test_plain_reply_and_note_never_open_a_case(io):
    io.step = lambda n: _tool('reply', 'say', text=SAY) if n == 1 else end()
    settle(io.voice())
    io.restart()
    assert not io.tick() and not store.task_ids(include_cases=True)
    assert [r['text'] for r in io.win.outgoing()] == [SAY]
    hint = language.text('work.reply.after')
    assert hint in feedback(io.frames[1][1], 'say') and hint not in str(io.diary)


@pytest.mark.parametrize('repair', [False, True])
def test_separate_registration_before_or_after_speaking_keeps_one_return(io, repair):
    unrelated = cases.execute(io.win.ctx, 'accept', wait_for='manual', reason='Later', **JOB)
    def respond(n):
        if n == (1 if repair else 2):
            return _tool('reply', 'say', text=SAY)
        if n <= 2:
            return _tool('work', 'save', action='accept', **dict(JOB, report_required=False))
        if n == 4:
            ctx = run_context.current_run()
            return _tool('work', 'resolve', work_id=ctx.work_id, revision=store.card(ctx.work_id)['revision'],
                         action='finish', evidence='verified')
        return end()
    io.step = respond
    turn = io.voice()
    row, = cases.rows(source_run=turn.run_id)
    receipt = feedback(io.frames[1 if repair else 2][1], 'say')
    assert language.text('work.reply.after') in receipt and unrelated['id'] not in receipt
    assert row['id'] in feedback(io.frames[2 if repair else 1][1], 'save')
    assert not io.tick()
    settle(turn)
    io.restart()
    assert io.tick() and not io.tick() and not io.win.tick()
    assert len(io.frames) == 5 and language.text('work.reply.before') not in io.frames[3][3]
    assert store.card(row['id'])['status'] == 'done' and store.card(unrelated['id'])['status'] == 'waiting'
    assert [r['text'] for r in io.win.outgoing()] == [SAY]


def test_commitment_before_send_then_private_return_and_one_report(io, monkeypatch):
    def respond(n):
        if n == 1:
            return _tool('reply', 'say', text=SAY, commitment=dict(JOB, slot=None, when=None, wait_for=None))
        if n == 3:
            ctx = run_context.current_run()
            return _tool('work', 'resolve', work_id=ctx.work_id, revision=store.card(ctx.work_id)['revision'],
                         action='finish', evidence='verified', report_text=TEXT)
        return end()
    io.step = respond
    monkeypatch.setenv('PRAXIS_TOOLS_POINTERS', 'on')
    original = io.win.desk.deliver_once
    seen = []

    def send(text, **kw):
        row, = cases.rows()
        seen.append((text, row['revision'], row['continuity']['source']['call_id']))
        return original(text, **kw)

    with patch.object(io.win.desk, 'deliver_once', send):
        turn = io.voice()
    assert seen == [(SAY, 1, 'say')], io.frames[-1][1][-2:]
    wid, = store.task_ids(include_cases=True)
    assert len(io.frames) == 2 and language.text('work.reply.before') in io.frames[0][3]
    assert 'commitment' in io.frames[0][2]['reply']['input_schema']['properties']
    receipt = feedback(io.frames[1][1], 'say')
    assert wid in receipt and language.text('work.reply.after') in receipt
    assert not io.tick() and not store.card(wid)['run_ids']
    settle(turn)
    io.restart()
    assert io.tick() and not io.tick()
    assert 'reply' not in io.frames[2][2] and language.text('work.reply.report') in str(io.frames[2][1])
    assert len(io.frames) == 4 and store.card(wid)['status'] == 'verifying'
    assert io.win.tick() == 1 and not io.win.tick()
    io.restart()
    assert not io.tick() and not io.win.tick()
    first, final = io.win.outgoing()
    assert first['text'] == SAY and first['delivery_key'] == f'telegram-outbox:{turn.run_id}:tool:say'
    assert first['message_id'] in receipt and final['text'] == TEXT
    row = store.card(wid)
    assert row['status'] == 'done' and row['run_ids'] == [io.frames[2][0].run_id]
    assert row['continuity']['report']['receipt'] == dict(chat_id=io.win.room, message_id=final['message_id'],
                                                       delivery_key='continuity-report:' + wid)
    assert not io.win.adapter.desks.default.rows()

    # Prove the documented Activity join against the actual Window writer and
    # run log, not a reconstruction made by the indexer's own fixtures.
    import activity_ram
    history = activity_ram.History(io.win.cfg.parent)
    try:
        list(history.walk())
        page = history.ask('sql', '''SELECT c.task_id, c.source_run, p.state, r.interim,
                                     r.card_state, r.state, r.message_id
                              FROM window_commitment AS c
                              LEFT JOIN window_reply_receipt AS p USING(record_id)
                              LEFT JOIN window_report_receipt AS r USING(record_id)
                              ORDER BY c.task_id, r.revision''')
        assert page['ok'], page
        assert page['rows'] == [[wid, turn.run_id, 'accepted', 0, 'accepted', 'accepted', final['message_id']]], page
    finally:
        history.close()


def test_localized_offer_is_a_per_turn_copy_with_strict_optional_fields(io, monkeypatch):
    ctx = chat(io.win, 2)
    with run_context.bind_run(ctx):
        def props(channel):
            tool = next(t for t in agent.catalog_tools_for(channel) if t.get('name') == 'reply')
            return tool['input_schema']['properties']
        for lang in language.LANGUAGES:
            with language.use(lang):
                offered = props(io.chan)
                local = language.catalog(lang)
                assert offered['linked_task_id']['description'] == local['work.reply.linked']
                choice = offered['commitment']
                assert choice['description'] == local['work.reply.commitment']
                assert choice['required'] == ['goal', 'next_move', 'report_required']
                assert choice['properties']['wait_for']['enum'] == ['ready', 'time']
                assert choice['properties']['wait_for']['description'] == local['work.reply.wait']
                strict = agent.llm._openai_strict_schema(choice)
                assert set(strict['required']) == set(choice['properties'])
                assert strict['properties']['report_required']['type'] == 'boolean'
                assert strict['properties']['when']['anyOf'][-1] == {'type': 'null'}
                assert language.text('work.reply.before') in work_exit.guide(ctx, io.chan)
                assert language.text('work.reply.after') == work_exit.after_reply(ctx, io.chan)
        assert 'commitment' not in props(agent.ChannelContext(owner=True, chat_id='window'))
        monkeypatch.delenv('PRAXIS_LINKED_WORK')
        assert 'linked_task_id' not in props(io.chan) and 'commitment' in props(io.chan)
        monkeypatch.delenv('PRAXIS_WORK_EXIT')
        assert 'commitment' not in props(io.chan) and not work_exit.after_reply(ctx, io.chan)
        assert io.invoke(ctx, commitment=JOB)[0] == 'refused'
    assert not io.win.outgoing() and not cases.rows()


def test_bad_choices_redirect_pause_and_guard_cannot_register_or_send(io, monkeypatch):
    ctx = chat(io.win, 2)
    for i, bad in enumerate(({}, False, dict(JOB, wait_for='manual'), dict(JOB, wait_for='time'),
                             dict(JOB, when='invalid'), dict(JOB, wait_for='forge'),
                             dict(JOB, action='finish'), dict(JOB, report_required=1),
                             dict(JOB, report_required=None), dict(JOB, next_move=None))):
        result, msg = io.invoke(ctx, 'bad-' + str(i), commitment=bad)
        assert result == 'refused' and '[work]' in msg
    assert io.invoke(ctx, 'both', commitment=JOB, linked_task_id=ROOT)[0] == 'refused'
    assert io.invoke(ctx, 'foreign', commitment=JOB, reply_to='42/9')[0] == 'refused'
    token = agent._OWNER_REPLY_ROUTE.set({'owner:window': ('window', '')})
    try:
        assert io.invoke(ctx, 'route', commitment=JOB, reply_route='owner:window')[0] == 'refused'
    finally:
        agent._OWNER_REPLY_ROUTE.reset(token)
    with patch.object(agent, 'guard_outbound_reply', return_value=''):
        assert io.invoke(ctx, 'held', commitment=JOB)[0] == 'refused'
    owner_stop.pause()
    assert io.invoke(ctx, 'pause', commitment=JOB)[0] == 'refused'
    assert not cases.rows() and not io.win.outgoing()
    assert io.invoke(ctx, 'plain')[0] == 'ok' and len(io.win.outgoing()) == 1


def test_failed_registration_is_not_failed_delivery(io):
    ctx = chat(io.win, 2)
    with patch.object(cases, '_save', side_effect=OSError('unavailable')):
        assert io.invoke(ctx, 'no-store', commitment=JOB)[0] == 'failed'
    assert not io.win.outgoing() and not cases.rows()
    with patch.object(io.win.desk, 'deliver_once', side_effect=OSError('disk error')):
        result, msg = io.invoke(ctx, 'no-archive', commitment=JOB)
    row, = cases.rows()
    assert result == 'failed' and row['id'] in msg and row['revision'] == 1
    assert io.invoke(ctx, 'duplicate', commitment=JOB)[0] == 'refused'
    assert not io.win.outgoing() and cases.rows() == [row]


def test_timed_case_and_duplicate_reply_cannot_accept_another_slot(io):
    ctx = chat(io.win, 2)
    timed = dict(JOB, wait_for='time', when='2099-12-29T13:00:00+04:00', slot='later', report_required=False)
    outcome, result = io.invoke(ctx, commitment=timed)
    assert outcome == 'ok' and 'wait_for=time' in result and 'report_required=false' in result
    row, = cases.rows()
    assert row['status'] == 'waiting' and not case_dispatch._due(row, row['continuity']['when'] - 1)
    assert case_dispatch._due(row, row['continuity']['when'])
    assert language.text('work.reply.no_report') in case_dispatch.render(row)
    assert io.invoke(ctx, 'copy', commitment=dict(JOB, slot='another'))[0] == 'refused'
    assert cases.rows() == [row] and len(io.win.outgoing()) == 1


@pytest.mark.parametrize('point', ['before', 'after', 'truncated', 'duplicate'])
def test_cancel_at_write_or_before_late_receipt(io, point):
    ctx = chat(io.win, 2)
    job = dict(JOB, report_required=False)
    def cancel():
        row, = cases.rows()
        cases.execute(ctx, 'cancel', work_id=row['id'], revision=1, reason='Superseded')
    manager = agent._runs()
    save = manager.store_result
    def written(*a, **k):
        ref = save(*a, **k)
        if k.get('event_kind') == 'window_reply_intent' and point == 'before':
            cancel()
        return ref
    if point == 'before':
        with patch.object(manager, 'store_result', written):
            outcome, msg = io.invoke(ctx, commitment=job)
        assert outcome == 'refused' and not io.win.outgoing()
        assert language.text('work.local.error.reply_changed') in msg
    else:
        with patch.object(transport, '_registry', side_effect=Crash):
            with pytest.raises(Crash):
                io.invoke(ctx, commitment=job)
        cancel()
        first, = io.win.outgoing()
        io.restart()
        if point == 'truncated':
            io.win.archive.write_bytes(io.win.archive.read_bytes()[:-2])
        elif point == 'duplicate':
            data = io.win.archive.read_bytes()
            io.win.archive.write_bytes(data + data.splitlines(keepends=True)[-1])
        before = io.win.archive.read_bytes()
        with patch.object(agent, 'guard_outbound_reply', side_effect=AssertionError('replayed cleanup')):
            outcome, msg = io.invoke(ctx, commitment=job, replay=True)
        assert before == io.win.archive.read_bytes()
        if point in ('truncated', 'duplicate'):
            assert outcome == 'in_doubt' and first['message_id'] not in msg
        else:
            assert outcome == 'ok' and first['message_id'] in msg
    wid, = store.task_ids(include_cases=True)
    assert store.card(wid)['status'] == 'cancelled'


def test_reset_wins_while_case_write_is_waiting(io):
    from deskd import run_control
    ctx = chat(io.win, 2)
    save = cases._save
    def interrupt(*a, **k):
        row = save(*a, **k)
        run_control.request(store.BASE, ctx.run_id, 'Stop')
        return row
    with patch.object(cases, '_save', interrupt):
        assert io.invoke(ctx, commitment=JOB)[0] == 'refused'
    assert not io.win.outgoing() and len(cases.rows()) == 1


def test_owner_change_after_intent_never_transfers_the_promise(io):
    ctx = chat(io.win, 2)
    record = agent._runs().store_result
    def interrupt(*args, **kw):
        result = record(*args, **kw)
        if kw.get('event_kind') == 'window_reply_intent':
            raise Crash
        return result
    with patch.object(agent._runs(), 'store_result', interrupt), pytest.raises(Crash):
        io.invoke(ctx, commitment=JOB)
    io.restart()
    with patch.object(io.win.adapter, 'owner_stamp', return_value='different profile'):
        assert io.invoke(ctx, commitment=JOB, replay=True)[0] == 'in_doubt'
        assert not cases.rows() and not io.win.outgoing()
    assert len(cases.rows()) == 1


@pytest.mark.parametrize('stage', ['case', 'intent', 'flush', 'receipt', 'result'])
def test_restart_during_voice_after_case_before_or_after_append(io, stage):
    io.step = lambda n: _tool('reply', 'say', text=SAY, commitment=JOB) if n == 1 else end()
    save = cases._save
    def accept_then_crash(*args, **kw):
        save(*args, **kw)
        raise Crash
    record = agent._runs().store_result
    def record_then_crash(*args, **kw):
        result = record(*args, **kw)
        if ((stage == 'intent' and kw.get('event_kind') == 'window_reply_intent')
                or (stage == 'result' and kw.get('name') == 'reply' and kw.get('call_id') == 'say')):
            raise Crash
        return result
    sync = transport.os.fsync
    def flush_then_crash(fd):
        if transport.os.path.samestat(transport.os.fstat(fd), io.win.archive.stat()):
            raise Crash
        sync(fd)
    wal = patch.object(agent._runs(), 'store_result', record_then_crash)
    fault = {'case': patch.object(cases, '_save', accept_then_crash),
             'intent': wal, 'result': wal, 'flush': patch.object(transport.os, 'fsync', flush_then_crash),
             'receipt': patch.object(transport, '_registry', side_effect=Crash)}[stage]
    with fault, pytest.raises(Crash):
        io.voice()
    row, = cases.rows()
    rid = row['continuity']['source']['run_id']
    assert len(io.win.outgoing()) == int(stage in ('flush', 'receipt', 'result'))
    work_loop.release(rid)
    manager = io.restart()
    manager.recover(run_ids=[rid])
    plan = run_resume.plan_resume(manager, rid)
    assert plan.auto_resume, plan.reason
    report = agent.resume_durable_run(rid)
    assert len(io.frames) == 2 and row['id'] in feedback(io.frames[1][1], 'say'), report
    assert [r['text'] for r in io.win.outgoing()] == [SAY] and cases.rows() == [row]
    results = [e for e in manager.iter_events(rid) if e['kind'] == 'tool_result' and e['call_id'] == 'say']
    assert len(results) == 1 and results[0]['metadata']['outcome'] == 'ok'


@pytest.fixture
def linked_turn(io, monkeypatch, tmp_path):
    clock = AlarmClock(io.win.adapter, tasks)
    clock.install()
    def start(goal, _linked, **kw):
        source = run_context.current_run()
        proof, issued = _linked
        task = dict(id=ROOT, root=str(tmp_path), status='active', goal=goal, success_criteria=['proof'],
                    origin_chat=io.win.room, run_context={**source.to_dict(), 'forge_task_id': ROOT})
        linked.stamp(task, proof)
        folder = forge.TASKS_DIR / ROOT
        folder.mkdir(parents=True)
        (folder / 'task.json').write_text(json.dumps(task), encoding='utf8')
        issued['root'] = ROOT
        return ROOT
    monkeypatch.setattr(forge, 'start', start)
    def model(n):
        if n == 1:
            return _tool('coding_session', 'start', action='start', goal='Compare', success_criteria=['proof'],
                         work=dict(action='accept', bounds='offline', next_move='Check input', report_required=True))
        if n in (2, 4):
            return _tool('reply', 'say-' + str(n), text=SAY, linked_task_id=ROOT)
        if n == 3:
            return _tool('remind_self', 'alarm', kind='linked_window', target=ROOT, when='now', goal='Check input')
        if n == 6:
            return _tool('coding_session', 'status', action='status', task_id=ROOT)
        if n == 7:
            return _tool('coding_session', 'notice', action='work', task_id=ROOT,
                         work=dict(action='block', revision=linked.read(tmp_path, ROOT)['revision'],
                                   next_move='Wait', blocked_by='Sender', reason='No second archive',
                                   results=[], report_text=TEXT))
        return end()
    io.step = model
    turn = io.voice()
    assert len(io.frames) == 5, io.frames[-1][1][-2:]
    assert language.text('work.local.error.reply_route') in feedback(io.frames[2][1], 'say-2')
    assert language.text('work.reply.checked', wid=ROOT) in feedback(io.frames[4][1], 'say-4')
    assert [r['text'] for r in io.win.outgoing()] == [SAY] and not cases.rows()
    return turn, clock


@pytest.mark.parametrize('state', ['failed', 'cancelled'])
def test_linked_promise_cannot_start_after_source_failure(io, linked_turn, tmp_path, state):
    import work_return
    from deskd import work_status
    turn, clock = linked_turn
    manager = agent._runs()
    manager.transition(turn.run_id, state, reason='interrupted source')
    alarm, = tasks.due()
    if state == 'failed':
        assert not work_return.reserve(tmp_path, ROOT, manager, agent.forge_wake_key)
    assert not clock.fire_linked(alarm, transport_status='disconnected')
    assert not work_return.reserve(tmp_path, ROOT, manager, agent.forge_wake_key)
    row = linked.read(tmp_path, ROOT)
    assert row['phase'] == 'uncertain' and row['reconciliation']['reason'] == 'linked_source_' + state
    card, = work_status.snapshot(tmp_path, {'cards': (0, '')}, 1)['cards']['items']
    assert card['status'] == 'uncertain' and card['attention'] and card['report'] == 'owed'
    assert row['report']['delivery']['state'] == 'owed' and not row['claim']
    assert len(io.frames) == 5 and not linked_delivery.tick(io.win.adapter)


@pytest.mark.parametrize('state', ['failed', 'cancelled'])
def test_linked_report_held_after_alarm_author_stops(io, linked_turn, tmp_path, state):
    from deskd import work_status
    turn, clock = linked_turn
    settle(turn)
    alarm, = tasks.due()
    model = io.step
    def interrupt(n):
        if n == 8:  # the blocker notice is durable, the author hasn't closed yet
            raise Crash
        return model(n)
    io.step = interrupt
    with pytest.raises(Crash):
        clock.fire_linked(alarm, transport_status='disconnected')
    row = linked.read(tmp_path, ROOT)
    rid = row['history'][row['report']['decision_revision'] - 1]['origin']['run_id']
    assert rid != turn.run_id and rid == io.frames[-1][0].run_id
    work_loop.release(rid)
    manager = agent._runs()
    manager.transition(rid, state, reason='interrupted author')
    assert not linked_delivery.tick(io.win.adapter)
    page = work_status.snapshot(tmp_path, {'cards': (0, '')}, 1)['cards']
    card, = page['items']
    assert (card['status'], card['report'], card['notice']) == ('reporting', 'ready', True)
    assert card['attention'] and not page['incomplete'], page
    assert rid not in str(card) and TEXT not in str(card)
    assert linked.read(tmp_path, ROOT) == row and [r['text'] for r in io.win.outgoing()] == [SAY]


@pytest.mark.parametrize('owner_stop', [False, True])
def test_restart_after_linked_creation_before_checkpoint(io, linked_turn, owner_stop):
    turn, clock = linked_turn
    settle(turn)
    alarm, = tasks.due()
    with patch.object(agent, '_voice', side_effect=Crash), pytest.raises(Crash):
        clock.fire_linked(alarm, transport_status='disconnected')
    held, = tasks.open_claims()
    rid = held['claim']['run_id']
    assert len(io.frames) == 5 and not tasks.due()
    manager = io.restart()
    manager.recover(run_ids=[rid])
    clock.reconcile_claims()
    assert tasks.open_claims() == [held]
    if owner_stop:
        manager.request_cancel(rid, actor='owner')
    else:
        assert agent.resume_durable_run(rid)['status'] == 'cancelled'
    clock.reconcile_claims()
    if owner_stop:
        assert not tasks.list_open() and len(io.frames) == 5
        return
    assert tasks.due() == [alarm]
    assert clock.fire_linked(alarm, transport_status='disconnected')
    assert len(io.frames) == 8 and io.frames[-1][0].run_id != rid and not tasks.list_open()
    assert linked_delivery.tick(io.win.adapter) == 1 and not linked_delivery.tick(io.win.adapter)


def test_linked_alarm_receipt_before_tools_is_recovered_after_restart(io, linked_turn):
    turn, clock = linked_turn
    settle(turn)
    alarm, = tasks.due()
    with patch.object(tasks, 'confirm_work_run', side_effect=Crash), pytest.raises(Crash):
        clock.fire_linked(alarm, transport_status='disconnected')
    held, = tasks.open_claims()
    rid = held['claim']['run_id']
    assert not tasks.due() and len(io.frames) == 6 and io.frames[-1][0].run_id == rid
    work_loop.release(rid)
    manager = io.restart()
    manager.recover(run_ids=[rid])
    report = agent.resume_durable_run(rid)
    assert len(io.frames) == 8 and io.frames[-1][0].run_id == rid, report
    assert manager.manifest(rid)['status'] == 'done'
    clock.reconcile_claims()
    assert not tasks.list_open() and linked_delivery.tick(io.win.adapter) == 1
    assert [r['text'] for r in io.win.outgoing()] == [SAY, TEXT]


def test_linked_return_needs_its_own_alarm_and_preserves_final_debt(io, linked_turn, tmp_path):
    turn, clock = linked_turn
    ctx = io.frames[0][0]
    planned, = tasks.list_open()
    for changed in (dict(helene_origin={}), dict(helene_origin=dict(planned['helene_origin'], room='window')),
                    dict(linked=dict(planned['linked'], seal='not the same root')), dict(when='damaged'),
                    dict(author='app'), dict(after_run='missing')):
        with patch.object(tasks, 'list_open', return_value=[dict(planned, **changed)]), pytest.raises(
                ValueError, match='reply_route'):
            work_hand.check_reply(tmp_path, ctx, 'say-4', dict(linked_task_id=ROOT))
    read = type(tasks.TASKS).read_text
    for failure in (FileNotFoundError, OSError):
        def unavailable(path, *args, **kw):
            if path == tasks.TASKS:
                raise failure('schedule temporarily unavailable')
            return read(path, *args, **kw)
        with patch.object(type(tasks.TASKS), 'read_text', unavailable), pytest.raises(failure):
            work_hand.check_reply(tmp_path, ctx, 'say-4', dict(linked_task_id=ROOT))
    settle(turn)
    io.restart()
    alarm, = tasks.due()
    assert clock.fire_linked(alarm, transport_status='disconnected')
    assert not tasks.list_open() and len(io.frames) == 8
    assert linked_delivery.tick(io.win.adapter) == 1 and not linked_delivery.tick(io.win.adapter)
    assert [r['text'] for r in io.win.outgoing()] == [SAY, TEXT]
    assert linked.view(linked.read(tmp_path, ROOT))['final_report_due'] and not cases.rows()
