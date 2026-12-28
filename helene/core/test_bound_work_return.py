"""Follow a named work return through the real scheduler and durable run stores."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import agent
import authored_notes
import forge
import owner_stop
from localharness.alarm_clock import AlarmClock
from localharness.continuity import Continuity
from localharness.forge_events import ForgeEvents
import run_context
import run_manager
import tasks
import work_focus
import work_store
from core import events, notices, subagents


@pytest.fixture
def bench(tmp_path, monkeypatch):
    manager = run_manager.RunManager(tmp_path)
    config = tmp_path / 'fixture.json'
    config.write_text('{"agent":{"frame_language":"ru"}}', encoding='utf8')
    monkeypatch.setenv('HELENE_CONFIG', str(config))
    monkeypatch.setenv('PRAXIS_BASE', str(tmp_path))
    monkeypatch.setenv('PRAXIS_FORGE_EVENTS', '1')
    monkeypatch.setattr(agent, '_helene_continuity', None, raising=False)
    # Undo the installed adapters after each test, even when dispatch fails.
    for target, name in ((tasks, 'add'), (tasks, '_save'), (agent, '_create_durable_run'),
                         (agent, 'resume_durable_run'), (agent.run_snapshot, 'write'),
                         (agent._AgentResumeRuntime, '_validate_current_authority')):
        monkeypatch.setattr(target, name, getattr(target, name))
    for target, attr, value in (
        (tasks, 'TASKS', tmp_path / 'memory' / 'tasks.json'),
        (forge, 'TASKS_DIR', tmp_path / 'forge'),
        (events, 'JOURNAL', tmp_path / 'events.jsonl'),
        (events, 'DELIVERED', tmp_path / 'delivered.json'),
        (forge, '_wake_load_seen', lambda: set()),
        (forge, 'mark_seen', lambda keys: None),
        (work_store, 'BASE', tmp_path),
        (agent, 'BASE', tmp_path), (agent, '_runs', lambda: manager),
        (owner_stop, '_tree', tmp_path), (owner_stop, 'stopped', lambda: False),
        (forge, 'BASE', tmp_path), (forge, 'STATE_DIR', tmp_path / 'memory/.forge'),
        (agent.llm, 'configured', lambda: True),
        (agent.turns, 'record', lambda turn: None),
        (agent, '_self_intent_eligible', lambda goal: False),
        (agent, '_mailbox_evidence', lambda: ''),
        (agent, '_mailbox_frame_block', lambda: ''),
        (notices, 'bind_alarm_run', lambda *args: 0),
    ):
        monkeypatch.setattr(target, attr, value)
    monkeypatch.setenv('PRAXIS_WORK_LOOP', 'on')
    continuity = Continuity(agent, SimpleNamespace(tree=tmp_path), config, lambda *_: None)
    continuity.install()
    manager.clock = AlarmClock(continuity, tasks)
    manager.clock.install()
    manager.pump = ForgeEvents(continuity, events, forge, SimpleNamespace(value=lambda _: 0))
    return manager


@pytest.mark.parametrize('order_prefix', [False, True])
def test_bound_live_wake_first_model_input_and_stale_scheduler_row(bench, tmp_path, monkeypatch, order_prefix):
    selected = work_store.open_card(goal='Identical title', origin='praxis:self')
    other = work_store.open_card(goal='Identical title', origin='praxis:self')
    ledger = authored_notes.AuthoredNoteLedger(tmp_path)
    a = ledger.write('Selected next step: verify the packaging receipt.')
    b = ledger.write('Unrelated note must not be carried by title collision.')
    work_focus.bind_note(tmp_path, selected['id'], a['id'])
    work_focus.bind_note(tmp_path, other['id'], b['id'])
    goal = (agent.CODING_PREFIX + ' ' if order_prefix else '') + 'Return to the exact work'
    event = tasks.add('wake', goal, work_id=selected['id'])
    seen = []

    def dispatch(role, *, system, messages, **kwargs):
        run = run_context.current_run(required=True)
        frame = json.dumps(messages, ensure_ascii=False)
        seen.append((run, frame))
        assert run.work_id == selected['id'] and run.kind == 'task_window'
        assert run.principal_id == 'praxis:self' and run.scope == 'owner'
        assert run.origin_chat_id is None and run.delivery_chat_id is None
        assert 'связь открыта' in frame and 'Telethon закрыт на окно' not in frame
        assert 'Заказ владельца: Return to the exact work' not in frame
        assert a['text'] in frame and b['text'] not in frame
        # Until the first model output the alarm is claimed, not delivered.
        assert tasks.due() == []
        assert tasks.open_claims()[0]['claim']['run_id'] == run.run_id
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[{
            'type': 'tool_use', 'id': 'close', 'name': 'task_control',
            'input': {'action': 'done', 'evidence': 'Packaging receipt was verified.'},
        }])

    with monkeypatch.context() as patch:
        patch.setattr(agent, '_pre_model_timing_enabled', lambda: False, raising=False)
        patch.setattr(agent.llm, 'chat', dispatch)
        assert bench.clock.fire_focus(event, transport_status='connected') is True
        assert bench.clock.fire_focus(event, transport_status='connected') is False
    assert len(seen) == 1
    run, _ = seen[0]
    forensic = run_context.RunContext.from_dict(bench.manifest(run.run_id)['context'])
    assert forensic.work_id == selected['id']
    assert work_store.card(selected['id'])['status'] == 'done'
    assert work_store.card(other['id'])['status'] == 'running'


@pytest.mark.parametrize('edge', ['absent', 'bound', 'unknown'])
def test_crash_between_claim_and_ack_does_not_redial_known_or_partial_work(bench, edge):
    row = work_store.open_card(goal='Return after restart', origin='praxis:self')
    event = tasks.add('window', 'Resume exact work', work_id=row['id'])
    run = run_context.RunContext.create(kind='task_window', goal='Resume exact work',
                                        principal_id='praxis:self', scope='owner', work_id=row['id'],
                                        work_alarm_id=event['id'])
    assert tasks.claim_open(event['id'], 'window', run_id=run.run_id, work_id=row['id'])
    if edge == 'bound':
        bench.create(run, 'owned work snapshot')
        work_store.attach_run(row['id'], run.run_id)
        bench.transition(run.run_id, 'running', expected='pending')
        bench.transition(run.run_id, 'cancelled', expected='running')
    elif edge == 'unknown':
        (bench.root / bench._month(run.created_at) / run.run_id).mkdir(parents=True)
    bench.clock.reconcile_claims()
    if edge == 'absent':
        assert [t['id'] for t in tasks.due()] == [event['id']]
    else:
        assert tasks.due() == []
        assert bool(tasks.open_claims()) is (edge == 'unknown')


def _forge_child(row, prior, *, task_id='code-f00d1234', child_id='agent-011eabcd'):
    task_dir = forge._task_dir(task_id)
    unit = forge._unit_dir(task_id, 'agents', child_id)
    unit.mkdir(parents=True)
    forge._atomic_json(task_dir / 'task.json', {'id': task_id, 'run_context': {
        'scope': 'owner', 'run_id': prior, 'work_id': row['id'], 'forge_task_id': task_id,
    }})
    forge._atomic_json(unit / 'request.json', {'id': child_id})
    return task_id, child_id, unit


def test_selected_forge_completion_returns_only_through_its_alarm(bench, tmp_path, monkeypatch):
    row = work_store.open_card(goal='My selected work', origin='praxis:self', run_id='prior-run')
    task_id, child_id, unit = _forge_child(row, 'prior-run')
    alarm = tasks.add('wake', 'Return after the chosen result', work_id=row['id'],
                      after_forge=(task_id, child_id))
    monkeypatch.setattr(agent, 'run_is_terminal', lambda run_id: run_id == 'prior-run')
    seen = []
    generic = []
    def generic_dispatch(batch):
        generic.extend(batch)
        events.mark_delivered([event['dedup_key'] for event in batch])
    monkeypatch.setattr(agent, 'forge_event_turn', generic_dispatch)
    def tick():
        bench.clock.release_focus_waits()
        for due in tasks.due():
            bench.clock.fire_focus(due, transport_status='connected')
    key = subagents.event_key(task_id, child_id)
    foreign = subagents.event_key(task_id, 'agent-beefabcd')

    def dispatch(role, *, system, messages, **kwargs):
        run = run_context.current_run(required=True)
        frame = json.dumps(messages, ensure_ascii=False)
        receipt = forge.observe_focus_child(row, task_id, child_id)
        assert run.work_id == row['id'] and receipt['result_sha256'] in frame
        assert child_id in frame and task_id in frame
        seen.append(run.run_id)
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[{
            'type': 'tool_use', 'id': 'close', 'name': 'task_control',
            'input': {'action': 'done', 'evidence': 'Named receipt checked.'},
        }])

    monkeypatch.setattr(agent.llm, 'chat', dispatch)
    monkeypatch.setattr(agent, '_pre_model_timing_enabled', lambda: False, raising=False)
    assert tasks.due() == []
    events.emit('subagent_result', 'forge', {'task_id': task_id, 'agent_id': child_id}, dedup_key=key)
    events.emit('subagent_result', 'forge', {'task_id': task_id, 'agent_id': 'agent-beefabcd'}, dedup_key=foreign)
    bench.pump.tick()
    assert [e['dedup_key'] for e in generic] == [foreign]
    tick()
    assert not seen and tasks.list_open()[0]['id'] == alarm['id']
    forge._atomic_json(unit / 'result.json', {'status': 'done', 'summary': 'needle'})
    forge._atomic_json(unit / 'stop.json', {'state': 'unresolved'})
    tick()
    assert not seen
    (unit / 'stop.json').unlink()
    tick()
    bench.pump.tick()
    tick()
    assert len(seen) == 1 and [e['dedup_key'] for e in generic] == [foreign]
    assert events.undelivered() == [] and tasks.list_open() == []


def test_bound_return_does_not_start_over_a_paused_run_or_cancelled_alarm(bench, monkeypatch):
    row = work_store.open_card(goal='Waiting at a checkpoint', run_id='paused-run')
    alarm = tasks.add('wake', 'Return when I can', work_id=row['id'])
    calls = []
    monkeypatch.setattr(agent, 'run_is_terminal', lambda run_id: False)
    monkeypatch.setattr(agent, 'task_window', lambda *args, **kwargs: calls.append(args))
    assert bench.clock.fire_focus(alarm, transport_status='connected') is False
    assert tasks.list_open()[0]['id'] == alarm['id'] and not calls
    assert tasks.cancel(alarm['id'])
    monkeypatch.setattr(agent, 'run_is_terminal', lambda run_id: True)
    assert bench.clock.fire_focus(alarm, transport_status='connected') is False and not calls


def test_pausing_during_model_does_not_become_failed(bench, monkeypatch):
    row = work_store.open_card(goal='Hold the current work')
    alarm = tasks.add('wake', 'Return to the exact work', work_id=row['id'])
    seen = []

    def pause_inside_model(*args, **kwargs):
        run = run_context.current_run(required=True)
        seen.append(run.run_id)
        bench.request_pause(run.run_id, actor='desk:owner', reason='Keep this checkpoint')
        agent._run_status_gate(phase='test pause boundary')

    monkeypatch.setattr(agent.llm, 'chat', pause_inside_model)
    monkeypatch.setattr(agent, '_pre_model_timing_enabled', lambda: False, raising=False)
    bench.clock.fire_focus(alarm, transport_status='connected')
    assert len(seen) == 1
    manifest = bench.manifest(seen[0])
    assert manifest['status'] == 'paused' and manifest['control']['action'] == 'pause'
    assert manifest['context']['work_alarm_id'] == alarm['id']


def test_bound_alarm_rollback_status_preserves_ordinary_pending(bench):
    row = work_store.open_card(goal='Keep this saved work across versions')
    focus = tasks.add('wake', 'Return to the exact work', work_id=row['id'])
    generic = tasks.add('wake', 'Regular alarm')
    saved = json.loads(tasks.TASKS.read_text('utf-8'))
    assert [entry['id'] for entry in saved if entry.get('status') == 'pending'] == [generic['id']]
    assert {entry['id'] for entry in tasks.due()} == {generic['id'], focus['id']}
    assert tasks.cancel(focus['id'])
    assert {entry['id'] for entry in tasks.due()} == {generic['id']}
