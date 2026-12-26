"""Installed alarm and reflection adapters against a synthetic composed edition core."""
import copy
import json
from types import SimpleNamespace

import pytest

import agent
import forge
import frame_language
import run_context
import run_manager
import tasks
import tool_offerings
import work_lifecycle as work
import work_store
from core import events, notices, subagents
from localharness.alarm_clock import AlarmClock
from localharness.continuity import Continuity
from localharness.forge_events import ForgeEvents
from localharness.reflection import Reflection
import owner_stop
import runner


TASK = 'code-cafe1234'
UNIT = 'agent-00fe3344'
KEY = subagents.event_key(TASK, UNIT)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    import edition_tools
    base = tmp_path
    memory = base / 'memory'
    manager = run_manager.RunManager(base)
    config = base / 'fixture.json'
    config.write_text('{"lang":"en","agent":{"frame_language":"fr"}}', encoding='utf-8')
    monkeypatch.setenv('HELENE_CONFIG', str(config))
    monkeypatch.setenv('PRAXIS_BASE', str(base))
    monkeypatch.setenv('PRAXIS_WORK_LOOP', 'on')
    monkeypatch.setenv('PRAXIS_LINKED_WORK', 'pilot-v2')
    monkeypatch.setenv('PRAXIS_FORGE_EVENTS', '1')
    for target, name, value in (
        (agent, 'BASE', base), (agent, '_RUN_MANAGER', manager), (owner_stop, '_tree', base),
        (agent.turns, 'PATH', memory / 'turns.jsonl'), (agent.turns, 'ARCHIVE_DIR', memory / 'self'),
        (work_store, 'BASE', base), (tasks, 'TASKS', memory / 'tasks.json'),
        (events, 'JOURNAL', memory / 'events.jsonl'), (events, 'DELIVERED', memory / 'delivery.json'),
        (forge, 'BASE', base), (forge, 'TASKS_DIR', memory / '.forge/tasks'),
        (forge, 'STATE_DIR', memory / '.forge'), (forge, '_WAKE_SEEN', memory / 'wake_seen.json'),
        (owner_stop, 'stopped', lambda: False), (notices, 'bind_alarm_run', lambda *_: 0),
        (runner, '_agent', agent), (runner, '_bot', None), (runner, '_desk', object()),
        (runner, '_life', object()), (runner, '_ALARM_FIRED', []), (runner, '_busy', {'busy': False}),
        (runner, '_brain_ready', lambda: True), (runner, '_set_busy', lambda *_: None),
        (agent.llm, 'configured', lambda: True), (agent, '_self_intent_eligible', lambda _: False),
        (agent, '_mailbox_evidence', lambda: ''), (agent, '_mailbox_frame_block', lambda: ''),
    ):
        monkeypatch.setattr(target, name, value)
    for target, name in ((tasks, 'add'), (tasks, '_save'), (agent, '_create_durable_run'),
                         (agent, 'resume_durable_run'), (agent.run_snapshot, 'write'),
                         (agent._AgentResumeRuntime, '_validate_current_authority')):
        monkeypatch.setattr(target, name, getattr(target, name))
    monkeypatch.setattr(agent, '_helene_continuity', None, raising=False)
    monkeypatch.setattr(agent, '_helene_reflection_original',
                        (agent.tool_remind_self, agent.tool_my_agenda), raising=False)
    for name in (*edition_tools.TOOL_LISTS, 'REMIND_SELF_TOOL', 'HAND_PURPOSE'):
        if hasattr(agent, name):
            monkeypatch.setattr(agent, name, copy.deepcopy(getattr(agent, name)))
    monkeypatch.setattr(agent, 'TOOL_IMPL', dict(agent.TOOL_IMPL))
    for name in ('EN', 'POINTER_PURPOSE'):
        monkeypatch.setattr(agent.tool_text_en, name, copy.deepcopy(getattr(agent.tool_text_en, name)))
    installed = [(target, attr, getattr(target, attr)) for target, attr in (
        (agent, '_create_durable_run'), (agent, 'resume_durable_run'), (agent, '_helene_continuity'),
        (agent._AgentResumeRuntime, '_validate_current_authority'), (agent.run_snapshot, 'write'),
        (tasks, 'add'), (tasks, '_save'))]
    desk = SimpleNamespace(config=config, seen=[])

    def restart():
        for target, attr, initial in installed:
            monkeypatch.setattr(target, attr, initial)
        desk.manager = run_manager.RunManager(base)
        monkeypatch.setattr(agent, '_RUN_MANAGER', desk.manager)
        desk.continuity = Continuity(agent, SimpleNamespace(tree=base), config, lambda *_: None)
        desk.continuity.install()
        desk.clock = AlarmClock(desk.continuity, tasks)
        desk.clock.install()
        desk.pump = ForgeEvents(desk.continuity, events, forge, SimpleNamespace(value=lambda _: 0))
        monkeypatch.setattr(runner, '_alarms', desk.clock)

    desk.restart = restart
    restart()
    Reflection(base).install(agent)
    seen = desk.seen

    def model(*args, **kwargs):
        seen.append((run_context.current_run(required=True), json.dumps(kwargs['messages'], ensure_ascii=False)))
        if seen[-1][0].work_alarm_id:
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[{
                'type': 'tool_use', 'id': 'close', 'name': 'task_control',
                'input': {'action': 'done', 'evidence': 'Named receipt checked.'},
            }])
        return agent.llm.LLMResponse(stop_reason='end_turn', blocks=[{'type':'text', 'text':'Checked.'}])

    monkeypatch.setattr(agent.llm, 'chat', model)
    desk.remind = agent.TOOL_IMPL['remind_self']
    return desk


def source(linked=False):
    channel = (agent.ChannelContext(owner=True, known=True, is_dm=True, chat_id='window', addressed=True)
               if linked else agent.ChannelContext(principal_id='praxis:self', is_dm=True, known=True, _scope_override='owner'))
    ctx = agent._create_durable_run(ctx=channel, kind='chat_turn' if linked else 'task_window',
                                    goal='Inspect', conversation='Fixture')
    meta = dict(id=TASK, root='/offline', run_context={**ctx.to_dict(), 'forge_task_id': TASK},
                goal='Inspect', success_criteria=['receipt'])
    if linked:
        choice = dict(action='accept', bounds='offline', next_move='read')
        args = dict(action='start', goal='Inspect', success_criteria=['receipt'], work=choice)
        request = dict(tool='coding_session', args=args)
        call = dict(request, model_request=request, run_id=ctx.run_id, call_id='start')
        work.stamp(meta, work.accept(call, ctx, channel, goal='Inspect', criteria=['receipt'], choice=choice))
    unit = forge.TASKS_DIR / TASK / 'agents' / UNIT
    unit.mkdir(parents=True)
    forge._atomic_json(unit.parent.parent / 'task.json', meta)
    forge._atomic_json(unit / 'request.json', dict(task_id=TASK, id=UNIT, role='worker', root='/offline', created='T0'))
    return channel, ctx, unit


def publish(unit):
    import hashlib
    from forge_runtime import request_identity
    request = json.loads((unit / 'request.json').read_bytes())
    result = dict(status='done', generation='e' * 32, result='checked', finished='T1', role='worker')
    forge._atomic_json(unit / 'result.json', result)
    digest = hashlib.sha256((unit / 'result.json').read_bytes()).hexdigest()
    forge._atomic_json(unit / 'checkpoint.json', dict(next_boundary='settled', task_id=TASK, unit_id=UNIT,
        generation=result['generation'], request_sha256=request_identity(request), result_sha256=digest))
    events.emit('subagent_result', 'forge', subagents.normalize(TASK, UNIT, result, request, result_sha256=digest), dedup_key=KEY)
    return digest


def register(desk, channel, ctx, **options):
    schema = agent.llm._openai_strict_schema(agent.REMIND_SELF_TOOL['input_schema'])
    raw = dict.fromkeys(schema['required']) | dict(kind='wake', goal='Vérifier / Проверить', **options)
    args = tool_offerings.dispatch_input('remind_self', raw)
    request = dict(tool='remind_self', args=raw)
    call = dict(tool='remind_self', args=args, model_request=request, run_id=ctx.run_id, call_id='wait')
    with run_context.bind_run(ctx):
        turn = agent._TURN_CHANNEL.set(channel)
        execution = agent._TOOL_EXECUTION.set(call)
        try:
            return desk.remind(**args)
        finally:
            agent._TOOL_EXECUTION.reset(execution)
            agent._TURN_CHANNEL.reset(turn)


def test_linked_wait_strict_installed_tool_enters_one_event_turn(desk):
    channel, ctx, unit = source(linked=True)
    receipt = json.loads(register(desk, channel, ctx, after_forge_task=TASK, after_forge_agent=UNIT))
    assert receipt['route'] == 'forge_event' and receipt['timer_created'] is False
    agent._finish_durable_run(ctx.run_id, 'done', reason='end turn', strict=True)
    publish(unit)
    import work_receipts
    fact = work_receipts.resolve(agent.BASE, events.undelivered()[0])
    assert fact['verified'] and fact['terminal'], fact
    desk.pump.tick()
    desk.restart()
    publish(unit)
    for _ in range(3):
        desk.pump.tick()
        runner._fire_due_tasks()
    assert len({context.run_id for context, _ in desk.seen}) == 1
    assert not tasks._load(strict=True) and not events.undelivered()
    result, = work.read(agent.BASE, TASK)['results'].values()
    assert result['settled'] == result['shown']['run_id'] == desk.seen[0][0].run_id


def test_batch_does_not_offer_or_admit_single_only_fields(desk):
    [reminder] = agent.tool_language.apply([agent.REMIND_SELF_TOOL])
    props = reminder['input_schema']['properties']
    assert {'work_id', 'after_forge_task', 'after_forge_agent', 'focus_note_id'} <= set(props)
    batch = props['alarms']['items']
    assert set(batch['properties']) == {'kind','goal','when','target','after_run'}
    assert batch['additionalProperties'] is False
    row = {'kind':'wake', 'goal':'Ждать / attendre'}
    assert not json.loads(desk.remind(alarms=[row, dict(row, work_id='bad')]))['ok']
    assert not json.loads(desk.remind(reflection='on', focus_note_id=''))['ok']
    assert not tasks.list_open()
    strict = dict(row, target=None, after_run=None, when=None)
    got = json.loads(desk.remind(alarms=[strict]))
    assert got['ok'] and got['results'][0]['ids'] == [tasks.list_open()[0]['id']]
    assert tasks.list_open()[0]['goal'] == row['goal']
    assert frame_language.language() == 'fr' and 'réflexion' in reminder['description']


def test_selected_child_waits_for_exact_result_and_source_then_runs_once(desk, monkeypatch):
    import authored_notes
    channel, ctx, unit = source()
    card = work_store.open_card(goal='Selected', origin='praxis:self', run_id=ctx.run_id)
    note = authored_notes.AuthoredNoteLedger(agent.BASE).write('Check the receipt for fixture 4269.')
    register(desk, channel, ctx, work_id=card['id'], after_forge_task=TASK, after_forge_agent=UNIT,
             focus_note_id=note['id'])
    alarm, = tasks.list_open()
    runner._fire_due_tasks()
    assert not desk.seen and not tasks.due()
    digest = publish(unit)
    desk.pump.tick()
    runner._fire_due_tasks()
    assert not desk.seen and tasks.list_open()[0]['forge_result']['result_sha256'] == digest
    assert {event['dedup_key'] for event in events.undelivered()} == {KEY}
    agent._finish_durable_run(ctx.run_id, 'done', reason='end turn', strict=True)
    raw = (unit / 'result.json').read_bytes()
    (unit / 'result.json').write_bytes(raw + b' ')
    runner._fire_due_tasks()
    assert not desk.seen
    (unit / 'result.json').write_bytes(raw)
    cfg = desk.config.read_bytes()
    desk.config.write_text('{"owner":{"name":"Other"}}', encoding='utf-8')
    runner._fire_due_tasks()
    assert not desk.seen and tasks.list_open()
    desk.config.write_bytes(cfg)
    for _ in range(2):
        runner._fire_due_tasks()
        desk.pump.tick()
    assert len(desk.seen) == 1, [ctx.run_id for ctx, _ in desk.seen]
    (current, frame), = desk.seen
    assert current.work_id == card['id'] and current.work_alarm_id == alarm['id']
    assert current.kind == 'task_window' and current.principal_id == 'praxis:self'
    assert current.delivery_chat_id is None and current.origin_chat_id is None
    assert digest in frame and UNIT in frame and note['text'] in frame
    assert current.run_id in work_store.card(card['id'])['run_ids']
    assert tasks._load(strict=True)[0]['opened_run_id'] == current.run_id
    assert not tasks.list_open() and not events.undelivered()


def test_restart_resumes_the_same_private_checkpoint_not_a_second_wake(desk, monkeypatch):
    import run_patience
    from test_road_wait_0612 import APIConnectionError

    channel, ctx, unit = source()
    card = work_store.open_card(goal='Private', origin='praxis:self', run_id=ctx.run_id)
    register(desk, channel, ctx, work_id=card['id'], after_forge_task=TASK, after_forge_agent=UNIT)
    digest = publish(unit)
    agent._finish_durable_run(ctx.run_id, 'done', reason='end turn', strict=True)
    attempts = []
    road = run_patience.road_wait_state

    def offline(*args, **kwargs):
        attempts.append((run_context.current_run(required=True).run_id, copy.deepcopy(kwargs['messages'])))
        raise APIConnectionError('temporary outage')

    def immediate(*args, **kwargs):
        first, next_step, data = road(*args, **kwargs)
        data['road_wait']['not_before'] = '2000-01-01T00:00:00+00:00'
        return first, next_step, data

    with monkeypatch.context() as local:
        local.setattr(agent.llm, 'chat', offline)
        local.setattr(run_patience, 'road_wait_state', immediate)
        runner._fire_due_tasks()
    held, = tasks.open_claims()
    rid = held['claim']['run_id']
    assert desk.manager.manifest(rid)['status'] == 'paused'
    assert events.undelivered() and not tasks.due()
    desk.restart()
    cfg = desk.config.read_bytes()
    desk.config.write_text('{"owner":{"name":"Other"}}', encoding='utf-8')
    assert agent.resume_durable_run(rid)['status'] == 'invalid_context'
    assert not desk.seen and events.undelivered()
    desk.config.write_bytes(cfg)
    with monkeypatch.context() as disabled:
        disabled.setenv('PRAXIS_FORGE_EVENTS', '0')
        assert agent.resume_durable_run(rid)['status'] == 'invalid_context'
    saved = (unit / 'result.json').read_bytes()
    (unit / 'result.json').write_bytes(saved + b' ')
    assert agent.resume_durable_run(rid)['status'] == 'invalid_context'
    (unit / 'result.json').write_bytes(saved)
    desk.pump.tick()
    runner._fire_due_tasks()
    assert not desk.seen
    desk.continuity.resume_due()
    desk.pump.tick()
    runner._fire_due_tasks()
    (current, frame), = desk.seen
    assert current.run_id == attempts[0][0] == rid and current.work_id == card['id']
    assert digest in frame and json.loads(frame) == attempts[0][1]
    assert not tasks.list_open() and not events.undelivered()
    assert desk.manager.manifest(rid)['status'] == 'done'


@pytest.mark.parametrize('partial', [True, False])
def test_claim_recovered_only_when_creation_is_proven_absent(desk, partial):
    channel, ctx, _ = source()
    card = work_store.open_card(goal='Private', origin='praxis:self', run_id=ctx.run_id)
    register(desk, channel, ctx, work_id=card['id'], after_run=ctx.run_id)
    agent._finish_durable_run(ctx.run_id, 'done', reason='end turn', strict=True)
    alarm, = tasks.after_run_holds()
    assert not tasks.due()
    tasks.clear_after_run(alarm['id'])
    rid = run_context.new_run_id()
    assert tasks.claim_open(alarm['id'], 'wake', run_id=rid, work_id=card['id'])
    if partial:
        (desk.manager.root / desk.manager._month(ctx.created_at) / rid).mkdir(parents=True)
    desk.restart()
    desk.clock.reconcile_claims()
    assert bool(tasks.due()) is not partial
    assert bool(tasks.open_claims()) is partial
    assert not desk.seen


def test_interrupted_ack_reconciles_before_ordinary_pump(desk, monkeypatch):
    channel, ctx, unit = source()
    card = work_store.open_card(goal='Private', origin='praxis:self', run_id=ctx.run_id)
    register(desk, channel, ctx, work_id=card['id'], after_forge_task=TASK, after_forge_agent=UNIT)
    agent._finish_durable_run(ctx.run_id, 'done', reason='end turn', strict=True)
    publish(unit)
    original = tasks._save

    def interrupt(rows):
        if rows[0].get('opened_run_id'):
            raise OSError('unavailable after Forge ack')
        return original(rows)

    with monkeypatch.context() as local:
        local.setattr(tasks, '_save', interrupt)
        runner._fire_due_tasks()
    assert len(desk.seen) == 1 and tasks.open_claims() and not events.undelivered()
    desk.restart()
    desk.continuity.resume_due()
    desk.pump.tick()
    runner._fire_due_tasks()
    assert not tasks.list_open() and not events.undelivered() and len(desk.seen) == 1
    assert tasks._load(strict=True)[0]['opened_run_id'] == desk.seen[0][0].run_id


@pytest.mark.parametrize('telegram', [False, True])
def test_only_the_bound_owner_dm_can_schedule_a_personal_card(desk, monkeypatch, telegram):
    import owner_circle
    monkeypatch.delenv('PRAXIS_OWNER_ID', raising=False)
    monkeypatch.setattr(agent, '_is_human_owner', agent._is_human_owner)
    speaking = [True]
    assert owner_circle.install_owner_identity(agent, owner_spoke=lambda: speaking[0])
    cfg = dict(owner={'name': 'Initial'}, telegram={'owner_id': '42', 'bot_token': 'synthetic'})
    desk.config.write_text(json.dumps(cfg), encoding='utf-8')
    room = '42' if telegram else 'window'
    channel = agent.ChannelContext(chat_id=room, owner=True, known=True, addressed=True, is_dm=True,
                                   principal_id='42' if telegram else None)
    ctx = agent._create_durable_run(ctx=channel, kind='chat_turn', goal='Inspect', conversation='Fixture')
    card = work_store.open_card(goal='Private', origin='praxis:self', run_id=ctx.run_id)
    desk.config.write_text('{"owner":{"name":"Other"}}', encoding='utf-8')
    register(desk, channel, ctx, work_id=card['id'])
    assert not tasks.list_open()
    desk.config.write_text(json.dumps(cfg), encoding='utf-8')
    register(desk, agent.ChannelContext(chat_id=room, owner=False, is_dm=True), ctx, work_id=card['id'])
    assert not tasks.list_open()
    speaking[0] = False  # a synthetic alarm in an owner window
    register(desk, channel, ctx, work_id=card['id'])
    assert not tasks.list_open()
    speaking[0] = True
    result = register(desk, channel, ctx, work_id=card['id'], after_run=ctx.run_id)
    alarm, = tasks.after_run_holds()
    assert alarm['helene_origin']['room'] == room and alarm['id'] in result
    runner._fire_due_tasks()
    assert not desk.seen
    agent._finish_durable_run(ctx.run_id, 'done', reason='end turn', strict=True)
    runner._fire_due_tasks()
    assert len(desk.seen) == 1 and desk.seen[0][0].work_id == card['id']
    assert not tasks.list_open()


@pytest.mark.parametrize('dispatched', [False, True])
def test_terminal_failure_without_output_never_strands_the_selected_child(desk, monkeypatch, dispatched):
    channel, ctx, unit = source()
    card = work_store.open_card(goal='Private', origin='praxis:self', run_id=ctx.run_id)
    register(desk, channel, ctx, work_id=card['id'], after_forge_task=TASK, after_forge_agent=UNIT)
    agent._finish_durable_run(ctx.run_id, 'done', reason='end turn', strict=True)
    publish(unit)

    def fail(*args, **kwargs):
        raise RuntimeError('hard failure')

    with monkeypatch.context() as local:
        local.setattr(agent.llm if dispatched else agent, 'chat' if dispatched else '_voice', fail)
        runner._fire_due_tasks()
    failed = work_store.card(card['id'])['run_ids'][-1]
    assert desk.manager.manifest(failed)['status'] == 'failed'
    assert not desk.seen and events.undelivered()
    if not dispatched:
        assert tasks.due(), [(e.get('kind'), e.get('to_status')) for e in desk.manager.iter_events(failed, strict=True)]
    desk.restart()
    desk.pump.tick()
    runner._fire_due_tasks()
    if dispatched:
        assert not desk.seen and events.undelivered()
        held, = tasks.open_claims()
        assert held['claim']['failed_without_output']
        assert tasks.cancel(held['id'])
        assert not tasks.list_open()
    else:
        assert len(desk.seen) == 1 and desk.seen[0][0].run_id != failed
        assert not tasks.list_open() and not events.undelivered()


def test_continue_does_not_clone_a_failed_focus_run_without_its_claim(desk):
    from test_road_wait_0612 import RoadWaitBase
    channel, _, _ = source()
    card = work_store.open_card(goal='Private', origin='praxis:self')
    alarm = tasks.add('window', 'Selected', work_id=card['id'])
    rid = run_context.new_run_id()
    assert tasks.claim_open(alarm['id'], 'window', run_id=rid, work_id=card['id'])
    run = agent._create_durable_run(ctx=channel, kind='task_window', goal='Selected', conversation='Fixture',
                                    work_id=card['id'], work_alarm_id=alarm['id'], run_id=rid)
    work_store.attach_run(card['id'], rid)
    checkpoint = RoadWaitBase._checkpoint(desk, run)
    desk.manager.transition(rid, 'failed', expected='running', reason='fixture',
                            details={'failure_kind': 'road_wait_exhausted', 'checkpoint': checkpoint})
    before = desk.manager.run_ids()
    with pytest.raises(ValueError, match='focused_alarm_requires_original_run'):
        agent.continue_failed_run(rid, actor='owner:window')
    assert desk.manager.run_ids() == before and not desk.seen
