"""Local runtime capabilities, cross-room intake and retention; no services or model."""
import json
import os
import sys
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

import agent
import boot
import run_context
import runner
import work_store
from localharness.reflection import Reflection


STAMP = '20261226T110000000002Z'
OTHER = 'window-abcd1234'
CASE = 'case-' + 'a' * 32


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    monkeypatch.setenv('PRAXIS_BASE', str(tmp_path))
    monkeypatch.setattr(runner, '_agent', agent)
    monkeypatch.setattr(runner, '_bot', None)
    monkeypatch.setattr(runner, '_tree', tmp_path)
    monkeypatch.setattr(runner, '_SEALED', False)
    monkeypatch.setattr(runner, '_desks', None)
    monkeypatch.setattr(runner, '_desk', Mock())
    monkeypatch.setattr(runner, '_continuity', None)
    folder = tmp_path / 'memory/.control/desk_inbox'
    (folder / 'processed').mkdir(parents=True)
    return folder


@pytest.mark.parametrize('version', [None, 1, 2])
def test_boot_uses_loaded_protocol_not_an_installed_module(inbox, tmp_path, monkeypatch, caplog, version):
    # A preserved agent can coexist with another edition on the import path.
    core = ModuleType('agent')
    if version is not None:
        core.LOCAL_CASE_PROTOCOL = version
        core.work_cases = agent.work_cases
    core.TOOL_IMPL = dict(remind_self=Mock(), my_agenda=lambda: 'Forge')
    monkeypatch.setitem(sys.modules, 'agent', core)
    monkeypatch.setitem(sys.modules, 'owner_context', SimpleNamespace(configure=Mock()))
    monkeypatch.setitem(sys.modules, 'memory_life', ModuleType('memory_life'))
    monkeypatch.setitem(sys.modules, 'logsink', SimpleNamespace(attach=Mock()))
    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.setattr(runner, '_life', None)
    monkeypatch.setattr(runner, '_CODE_CONTEXT', {})
    monkeypatch.setattr(runner, '_publish_fold_policy', Mock())
    monkeypatch.setattr(runner.boot, 'dotenv_gate', Mock())
    monkeypatch.setenv('PRAXIS_WORKDIR', str(tmp_path))
    monkeypatch.setenv('HELENE_SKILLS_KIT_ROOT', str(tmp_path))
    monkeypatch.setattr(runner.boot, 'env_knobs', lambda cfg, tree: {
        'PRAXIS_CONTINUITY': boot.PORT_DEFAULTS['PRAXIS_CONTINUITY']})
    loaded, _ = runner._load_tree(tmp_path, tmp_path, {})
    assert loaded is core
    if version == 1:
        assert runner._cases_enabled() and os.environ['PRAXIS_CONTINUITY'] == '1'
        monkeypatch.setattr(agent.work_cases, 'PROTOCOL', 2)
        assert not runner._cases_enabled()
        return
    assert 'LOCAL_CASE_PROTOCOL' in caplog.text
    assert os.environ['PRAXIS_CONTINUITY'] == '0'
    # Even a subsequently raised flag cannot retrofit an incompatible core.
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    for name in ('work_cases', 'localharness.case_delivery', 'localharness.case_dispatch'):
        monkeypatch.setitem(sys.modules, name, None)
    adapter = runner.continuity.Continuity(core, Mock(), tmp_path / 'config.json', Mock())
    monkeypatch.setattr(runner, '_continuity', adapter)
    # A successful Window turn now records both sides of durable run creation.
    # A no-op mock would correctly leave the note pending, irrespective of the
    # selected version of the unrelated work-case protocol.
    def open_turn(source_id, *, room, inbox_turn, **kwargs):
        assert inbox_turn and source_id.startswith('note:')
        ctx = run_context.RunContext.create(kind='chat_turn', principal_id='unknown', scope='owner',
            goal='chat', origin_chat_id=room, delivery_chat_id=room)
        activation = adapter._activation
        activation['before'](ctx)
        activation['run_id'] = ctx.run_id
        activation['after'](ctx)
    turn = Mock(side_effect=open_turn)
    monkeypatch.setattr(runner, '_turn_in_window', turn)
    note = inbox / 'processed' / (STAMP + '.md')
    note.write_text('Owner chat')
    runner._handle_note(note, 'Owner chat', note.parent)
    assert note.with_suffix('.md.done').exists() and turn.call_count == 1
    runner._cases_due()
    Reflection(tmp_path).install(core)
    assert core.TOOL_IMPL['my_agenda']().startswith('Forge\nReflection:')
    assert not json.loads(core.TOOL_IMPL['my_agenda'](view='work'))['ok']
    current = SimpleNamespace(kind='task_window', work_id='case-1234abcd', delivery_chat_id=None, goal='legacy')
    assert runner._drain_owner_inputs(current, [])[0] == []

    # A legacy task slug can start with case- too. Keep its normal authority
    # check and refuse the reserved 32-hex namespace without stock imports.
    original = Mock()
    core._AgentResumeRuntime = SimpleNamespace(_validate_current_authority=original)
    core.DurableExecutionError = RuntimeError
    core._create_durable_run = core.resume_durable_run = lambda: None
    core.run_snapshot = SimpleNamespace(write=lambda **kw: None)
    core._runs = lambda: SimpleNamespace(create=lambda *a: None)
    adapter.install()
    current.principal_id = 'praxis:self'
    runtime = SimpleNamespace(plan=SimpleNamespace(context=current))
    core._AgentResumeRuntime._validate_current_authority(runtime)
    original.assert_called_once_with(runtime)
    current.work_id = CASE
    with pytest.raises(RuntimeError, match='case_return_unavailable'):
        core._AgentResumeRuntime._validate_current_authority(runtime)
    assert original.call_count == 1


@pytest.mark.parametrize('work_id,alarm', [(CASE, ''), ('case-abcdef12', 'alarm-focus')])
def test_private_return_and_focused_alarm_leave_owner_command_for_chat(inbox, work_id, alarm):
    note = inbox / (STAMP + '.md')
    note.write_text('/continue')
    current = SimpleNamespace(kind='task_window', run_id='private', work_id=work_id,
                              work_alarm_id=alarm, delivery_chat_id=None)
    additions, ack = runner._drain_owner_inputs(current, [])
    ack()
    assert not additions and note.read_text() == '/continue'
    assert not list((inbox / 'processed').iterdir())


def test_other_window_stays_queued_and_same_room_gets_its_checkpoint(inbox):
    direct = inbox / (STAMP + '.md')
    direct.write_text('Separate request')
    local = inbox / (STAMP + '__to__' + OTHER + '.md')
    local.write_text('Same request')
    current = run_context.RunContext.create(kind='chat_turn', principal_id='unknown', scope='owner',
        goal='chat', origin_chat_id=OTHER, delivery_chat_id=OTHER)
    additions, ack = runner._drain_owner_inputs(current, [])
    assert len(additions) == 1 and 'Same request' in additions[0]['content']
    assert 'Separate request' not in str(additions)
    processed = inbox / 'processed'
    done = processed / (local.name + '.done')
    assert not done.exists()
    ack()
    assert done.exists() and direct.is_file() and not (processed / direct.name).exists()
    # A normal, unaddressed background turn still uses the direct reply route.
    background = run_context.RunContext.create(kind='task_window', goal='personal',
        principal_id='praxis:self', scope='owner')
    late, _ = runner._drain_owner_inputs(background, [])
    assert late[0]['owner_direct']['chat_id'] == 'window'


def test_bound_inputs_replay_but_new_window_and_telegram_wait(inbox, tmp_path, monkeypatch):
    import telegram_inputs
    monkeypatch.setattr(telegram_inputs.owner_stop, 'paused', lambda: False)
    inputs = telegram_inputs.PendingInputs(tmp_path)
    monkeypatch.setattr(runner, '_bot', SimpleNamespace(
        inputs=inputs, owner_id='11', is_allowed=lambda sender: sender == '11'))
    current = run_context.RunContext.create(kind='chat_turn', principal_id='unknown', scope='owner',
        goal='chat', origin_chat_id=OTHER, delivery_chat_id=OTHER)

    def send(number):
        (inbox / f'{number}.md').write_text('owner note')
        publish = inputs.capture({'source_message_id': str(number)}, room='11', sender_id='11',
            owner_id='11', is_dm=True, title='Owner', input_text='owner DM')
        publish()

    monkeypatch.setenv('PRAXIS_CONTINUITY', '0')
    send(1)
    original, _ = runner._drain_owner_inputs(current, [])
    assert {m['owner_direct']['source'] for m in original} == {'window', 'telegram'}
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    send(2)
    replay, _ = runner._drain_owner_inputs(current, [])
    assert replay == original
    additions, ack = runner._drain_owner_inputs(current, original)
    assert not additions
    ack()
    assert (inbox / 'processed/1.md.done').exists() and (inbox / '2.md').is_file()
    assert list(inputs.items) == ['11:2'] and not inputs.get('11:2')['run_id']


@pytest.mark.parametrize('field', ['event', 'material'])
@pytest.mark.parametrize('legacy', [False, True])
def test_sweep_keeps_only_pending_documents_even_when_disabled(inbox, tmp_path, monkeypatch, field, legacy):
    monkeypatch.setenv('PRAXIS_CONTINUITY', '0')
    monkeypatch.setattr(runner, '_continuity', Mock())
    if legacy:
        store = SimpleNamespace(card=work_store.card, STATUSES=work_store.STATUSES,
                                TERMINAL=work_store.TERMINAL, task_ids=lambda: [])
        monkeypatch.setattr(runner, '_agent', SimpleNamespace(work_store=store))
    stale = time.time() - 20 * 86400
    doc = inbox / 'attachments' / STAMP / 'cost.csv'
    other = inbox / 'attachments/expired/unrelated.csv'
    for path in (doc, other):
        path.parent.mkdir(parents=True)
        path.write_bytes(b'13,29')
        os.utime(path.parent, (stale, stale))
    note = inbox / 'processed' / (STAMP + '.md')
    note.write_text('[вложения]\n- attachments/' + STAMP + '/cost.csv · text/csv · 5', encoding='utf-8')
    done = note.with_suffix('.md.done')
    done.touch()
    for path in (done, note):
        os.utime(path, (stale, stale))
    tasks = tmp_path / 'memory/work/tasks'
    empty = tasks / ('case-' + 'b' * 32)
    empty.mkdir(parents=True)
    (empty / '.lock').touch()
    card = tasks / CASE / 'TASK.md'
    card.parent.mkdir()
    c = {'event': {}}
    c[field] = {'documents': [{'path': doc.relative_to(tmp_path).as_posix()}]}
    row = dict(schema=work_store.SCHEMA, id=CASE, kind='continuity', status='waiting', continuity=c)
    card.write_text(work_store._dump(row, ''), encoding='utf-8')
    runner._sweep_processed(note.parent)
    assert not note.exists() and not other.exists() and doc.read_bytes() == b'13,29'
    row['status'] = 'done'
    card.write_text(work_store._dump(row, ''), encoding='utf-8')
    (empty / 'events.jsonl').touch()
    runner._sweep_processed(note.parent)
    assert doc.exists()  # an unreadable card with evidence is not an empty reservation
    (empty / 'events.jsonl').unlink()
    runner._sweep_processed(note.parent)
    assert not doc.exists()
