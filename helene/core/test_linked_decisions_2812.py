"""R6 linked receipts, direct reads and manual decisions on isolated disk stores."""
import copy
import json
from dataclasses import replace

import pytest

import agent
import forge
import frame_language
import llm
import work_bridge as bridge
import work_exit
import work_lifecycle as life
import work_receipts as receipts
import work_return
from test_work_lifecycle_1612 import execution, turn
from test_work_pump_1612 import ROOT, OTHER, _write, _publish, pump
import test_work_receipts_1612 as receipt_fixture
from test_work_receipts_1612 import CHILD, CRITICS

UID = 'agent-00000222'


@pytest.fixture
def linked(pump, monkeypatch):
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    monkeypatch.setenv('PRAXIS_WORK_EXIT', 'decision-v1')
    life.materialize(agent.BASE, ROOT)
    manager = agent._runs()
    ctx = manager.create(turn(None), 'private turn')
    manager.transition(ctx.run_id, 'running')
    return ctx


def _unit(**extra):
    unit = forge.TASKS_DIR / ROOT / 'agents' / UID
    request = dict(task_id=ROOT, id=UID, role='worker', root='/offline', created='T0', **extra)
    return unit, _write(unit / 'request.json', request)


def _choice(ctx, action='defer', *, cid='choose', **extra):
    choice = dict(revision=life.read(agent.BASE, ROOT)['revision'], action=action,
                  reason='fixture', next_move='inspect again', **extra)
    args = dict(action='work', task_id=ROOT, work=choice)
    return json.loads(bridge.decide(agent.BASE, ROOT, execution(ctx, 'coding_session', args, cid),
                                    ctx, choice, agent._runs()))


def _wait(ctx):
    args = dict(kind='wake', goal='receipt', after_forge_task=ROOT, after_forge_agent=UID)
    receipt = bridge.wait(agent.BASE, execution(ctx, 'remind_self', args, 'wait'), ctx, ROOT, UID, 'receipt')
    return json.loads(receipt)['target']


@pytest.mark.parametrize('lang', ['en', 'fr', 'ru', 'zh'])
def test_manual_receipt_and_strict_schema(linked, lang, monkeypatch):
    ctx = linked
    config = agent.BASE / 'config.json'
    config.write_text(json.dumps({'agent': {'frame_language': lang}, 'language': 'en' if lang != 'en' else 'ru'}))
    monkeypatch.setenv('HELENE_CONFIG', str(config))
    tools, reminder = copy.deepcopy((agent.FORGE_TOOLS, agent.REMIND_SELF_TOOL))
    bridge.describe_pilot(tools, reminder, None)
    assert 'linked_window' in reminder['input_schema']['properties']['kind']['enum']
    assert frame_language.text('work.linked.alarm') in reminder['description']
    schema = next(t for t in tools if t['name'] == 'coding_session')['input_schema']
    fields = schema['properties']['work']['properties']
    assert fields['automatic_return'] == dict(type='boolean', description=frame_language.text('work.linked.automatic_return'))
    strict = llm._openai_strict_schema(schema)['properties']['work']['anyOf'][0]
    assert 'automatic_return' in strict['required']
    before = life.read(agent.BASE, ROOT)
    for value in (True, 0, 'false'):
        with pytest.raises(life.Conflict):
            _choice(ctx, automatic_return=value)
    assert life.read(agent.BASE, ROOT) == before
    result = _choice(ctx, automatic_return=False, results=[], resume_on=None, resume_barrier=None)
    assert result['return_warning'] == work_exit.warning() and result['automatic_return'] is False
    assert result['final_report_due'] is False
    row = life.read(agent.BASE, ROOT)
    assert life.view(row)['automatic_return'] is False and life.last_decision(row)['condition'] == 'manual'
    assert row['history'][-1]['return_warning'] == result['return_warning']
    with frame_language.use('ru' if lang != 'ru' else 'fr'):
        assert life.read(agent.BASE, ROOT) == row
    assert _choice(ctx, 'resume', cid='resume')['phase'] == 'active'


@pytest.mark.parametrize('kind', ['stop', 'request', 'lost', 'refused', 'stale_refusal'])
def test_missing_result_does_not_prove_future_wake(linked, kind, monkeypatch):
    unit, _ = _unit()
    target = _wait(linked)
    old = life.read(agent.BASE, ROOT)
    wait = old['waits'][target]
    assert work_exit.viable_wait(agent.BASE, wait)
    if kind in ('refused', 'stale_refusal'):
        _write(unit / 'handoff.json', dict(state='waiting', restart_requested=True, wait_launch_id='current'))
        _write(unit / 'wait-restart-refused.json', dict(wait_launch_id='current' if kind == 'refused' else 'old'))
    elif kind == 'lost':
        _write(unit / 'state.json', dict(status=kind))
    else:
        _write(unit / ('stop-request.json' if kind == 'request' else 'stop.json'), dict(state='pending'))
    assert work_exit.viable_wait(agent.BASE, wait) is (kind == 'stale_refusal')
    monkeypatch.setattr(agent, 'linked_report_available', lambda: True)
    if kind == 'stale_refusal':
        assert _choice(linked, resume_on=target)['resume_on'] == target
        assert life.last_decision(life.read(agent.BASE, ROOT))['condition'] == 'pending'
    else:
        with pytest.raises(life.Conflict, match=frame_language.text('work.linked.no_wake')):
            _choice(linked, resume_on=target)
        assert life.read(agent.BASE, ROOT) == old


def test_all_critics_checked_even_after_pending_sibling():
    fixture = receipt_fixture.ReceiptTest('test_success_and_recovery_agree_without_authority_or_private_data')
    try:
        fixture.setUp()
        fixture.review_event()
        units = [fixture.child / 'agents' / u for u in CRITICS]
        for unit in units:
            (unit / 'result.json').unlink()
        target = receipts.lookup(fixture.base, CHILD, CRITICS[0])
        assert receipts.pending_can_wake(fixture.base, target)
        _write(units[1] / 'result.json', dict(status='stopped'))
        assert not receipts.pending_can_wake(fixture.base, target)
        assert receipts.pending_can_wake(fixture.base, target, pause=False)
        _write(units[1] / 'stop-request.json', dict(state='pending'))
        assert not receipts.pending_can_wake(fixture.base, target, pause=False)
    finally:
        fixture.doCleanups()


def test_failed_launch_needs_exact_release_even_with_prior_checkpoint(linked):
    _unit(status='queued', queued_reason='memory', queued_for_memory=True)
    wait = receipts.lookup(agent.BASE, ROOT, UID)
    unit, request_sha = _unit(status='starting', queued_reason='', supervisor_publication_required=True)
    _write(unit / 'checkpoint.json', dict(generation='a' * 32, next_boundary='waiting'))
    result_sha = _write(unit / 'result.json', dict(status='error', finished='T1', role='worker'))
    release = dict(unit_id=UID, failed_start_for=request_sha, result_sha256=result_sha)
    for changed in (dict(unit_id='agent-deadbeef'), dict(failed_start_for='0'*64), dict(result_sha256='0'*64)):
        _write(unit / 'root-released.json', release | changed)
        assert not receipts.recover(agent.BASE, ROOT, UID)['verified']
    _write(unit / 'root-released.json', release)
    fact = receipts.recover(agent.BASE, ROOT, UID)
    assert fact['verified'] and fact['can_finish_wait'] and fact['status'] == 'failed'
    assert receipts.matches_target(wait, fact)
    assert not fact['can_prove_criterion'] and not fact['reply_complete']
    _unit(status='starting', supervisor_publication_required=True, supervisor_pid=42)
    assert not receipts.recover(agent.BASE, ROOT, UID)['verified']


def test_nested_diagnostic_never_becomes_direct_receipt(linked):
    unit, _ = _unit(parent_unit_id='agent-00000001')
    _write(unit / 'result.json', dict(status='done', result='child-only answer'))
    before = life.read(agent.BASE, ROOT)
    args = dict(action='poll', task_id=ROOT, agent_id=UID)
    body = json.dumps(dict(status='done', result='child-only answer')) + '\n--- worker log ---\n'
    for owner in (ROOT, OTHER):
        ctx = replace(linked, goal='forge-event: ' + owner + ' ' + 'c'*64)
        call = execution(ctx, 'coding_agent', args, 'child')
        out = bridge.poll(agent.BASE, call, ctx, ROOT, UID, lambda: body)
        assert out == (body if owner == ROOT else '[work] ' + frame_language.text('work.linked.nested_other'))
        assert '_linked_poll' not in call
        page = execution(ctx, 'coding_agent', dict(args, action='payload', kind='result'), 'page')
        text = bridge.result_page(agent.BASE, page, ctx, ROOT, UID, '{"text":"child-only answer"}')
        assert ('child-only answer' in text) is (owner == ROOT)
    assert receipts.recover(agent.BASE, ROOT, UID)['reason'] == 'nested_unit'
    assert life.read(agent.BASE, ROOT) == before and not before['results']
    assert not any(e['kind'].startswith('work_exit_') for e in agent._runs().iter_events(linked.run_id))


def test_preview_binds_exact_short_answer_but_not_completion(linked):
    unit, assignment = _unit()
    record = dict(status='done', finished='T1', generation='f'*32, result='literal ⟨二⟩', trace='*'*32000)
    result = _write(unit / 'result.json', record)
    _write(unit / 'checkpoint.json', dict(generation='f'*32, task_id=ROOT, unit_id=UID,
                                          request_sha256=assignment, result_sha256=result, next_boundary='settled'))
    args = dict(action='poll', task_id=ROOT, agent_id=UID)
    out = forge.agent(**args)
    assert '"view_truncated": true' in out and record['result'] in out
    fact, matches = receipts.prepare_poll(agent.BASE, ROOT, UID, 'coding_agent')
    assert not matches(out) and matches(out, preview=True)
    assert not matches(out.replace('literal', 'altered'), preview=True)
    assert bridge.poll(agent.BASE, execution(linked, 'coding_agent', args, 'short'), linked, ROOT, UID, lambda: out) == out
    assert not life.read(agent.BASE, ROOT)['results']
    journal = list(agent._runs().iter_events(linked.run_id))
    assert any(e['kind'] == 'work_exit_answer' and e['result_key'] == fact['key'] for e in journal)
    assert any(e['kind'] == 'work_exit_subject' and e['source'] == 'poll' for e in journal)
    with pytest.raises(life.Conflict, match=frame_language.text('work.linked.poll_first')):
        _choice(linked, automatic_return=False)


def test_paged_read_uses_cursor_not_finish_evidence(linked):
    unit, assignment = _unit()
    result = _write(unit / 'result.json', dict(status='done', generation='e'*32, result='文'*16000, finished='T1'))
    _write(unit / 'checkpoint.json', dict(generation='e'*32, task_id=ROOT, unit_id=UID,
                                          request_sha256=assignment, result_sha256=result, next_boundary='settled'))
    args = dict(action='payload', task_id=ROOT, agent_id=UID, kind='result', payload_sha256=result, offset=0, limit=12000)
    rendered = forge.agent(**args)
    call = execution(linked, 'coding_agent', args, 'page')
    text = bridge.result_page(agent.BASE, call, linked, ROOT, UID, rendered)
    page = json.loads(text)
    assert len(text) <= agent._tool_inline_chars('coding_agent', text)
    assert page['text'] == (unit / 'result.json').read_text('utf8')[:page['next_offset']]
    assert page['sha256'] == result and page['next_offset'] < page['total_chars']
    assert not life.read(agent.BASE, ROOT)['results']
    assert '_linked_poll' not in call
    saved = [e for e in agent._runs().iter_events(linked.run_id) if e['kind'] == 'work_exit_page']
    assert len(saved) == 1 and saved[0]['subject'] == ROOT
    refused = bridge.result_page(agent.BASE, call, linked, ROOT, UID, rendered.replace(result, 'f'*64))
    assert refused.startswith('[work]') and '文' not in refused


def test_new_read_waits_for_direct_tools_and_keeps_existing_claim(linked, monkeypatch):
    _, fact = _publish(ROOT, 56, awaited=True)
    life.observe(agent.BASE, fact)
    manager = agent._runs()
    monkeypatch.setattr(agent, 'linked_report_available', lambda: True)
    claim = work_return.reserve(agent.BASE, ROOT, manager, agent.forge_wake_key)
    assert claim['keys'] == [fact['key']]
    monkeypatch.setattr(agent, 'linked_report_available', lambda: False)
    assert work_return.reserve(agent.BASE, ROOT, manager, agent.forge_wake_key) is None
    assert life.read(agent.BASE, ROOT)['claim'] == claim
    monkeypatch.setattr(agent, 'linked_report_available', lambda: True)
    assert work_return.reserve(agent.BASE, ROOT, manager, agent.forge_wake_key) == claim


def test_forge_turn_nested_poll_then_manual_reread(pump, monkeypatch):
    """The real model boundary sees a diagnostic, then exactly one direct result."""
    from test_work_continuation_1912 import _Model, _tool
    for name in ('PRAXIS_TOOLS_POINTERS', 'PRAXIS_WORK_LOOP'):
        monkeypatch.setenv(name, 'off')
    monkeypatch.setenv('PRAXIS_CHAT_REPLY_HAND', 'on')
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    monkeypatch.setenv('PRAXIS_WORK_EXIT', 'decision-v1')
    _, parent = _publish(ROOT, 101, awaited=True)
    worker = parent['agent_id']
    unit, _ = _unit(parent_unit_id=worker)
    _write(unit / 'result.json', dict(status='done', result='child-only answer'))
    poll = dict(action='poll', task_id=ROOT, agent_id=worker)

    def pause(model):
        row = life.read(agent.BASE, ROOT)
        return _tool('coding_session', 'pause', action='work', task_id=ROOT,
                     work=dict(action='defer', revision=row['revision'], reason='manual',
                               next_move='inspect again', results=[], automatic_return=False))

    model = _Model(lambda _: _tool('coding_agent', 'child', **dict(poll, agent_id=UID)),
                   lambda _: _tool('coding_agent', 'parent', **poll),
                   lambda _: _tool('coding_session', 'state', task_id=ROOT, action='status'),
                   pause, lambda _: _tool('end_turn', 'end', outcome='done'))
    monkeypatch.setattr(agent.llm, 'chat', model)
    work_return.pump(agent.BASE, agent._runs(), set(), agent.forge_event_turn, agent.forge_wake_key)
    assert len(model.requests) == 5
    rid = model.requests[0]['run_id']
    assert agent._runs().manifest(rid)['status'] == 'done'
    events = list(agent._runs().iter_events(rid, strict=True))
    assert not any(e['kind'] in ('tool_uncertain_error', 'work_exit_refused') for e in events)
    assert 'child-only answer' in str(model.requests[1]['messages'])
    assert 'linked-result:' not in str(model.requests[1]['messages'])
    assert 'linked-result:' in str(model.requests[2]['messages'])
    row = life.read(agent.BASE, ROOT)
    assert life.last_decision(row)['condition'] == 'manual' and not row['claim']
    assert list(row['results']) == [parent['key']]
    assert work_return.presentation_valid(agent._runs(), row, parent['key'])
    reader = agent._runs().create(turn(None), 'another turn')
    request = execution(reader, 'coding_agent', poll, 'repeat')
    text = bridge.poll(agent.BASE, request, reader, ROOT, worker, lambda: forge.agent(**poll))
    assert 'linked-result:' in text and request['_linked_poll']['reread']['origin']['run_id'] == reader.run_id
    assert life.read(agent.BASE, ROOT) == row
    (unit.parent / worker / 'supervisor.log').write_text('different log', encoding='utf8')
    changed = execution(reader, 'coding_agent', poll, 'changed')
    refusal = bridge.poll(agent.BASE, changed, reader, ROOT, worker, lambda: forge.agent(**poll))
    assert refusal.startswith('[work]') and '_linked_poll' not in changed
    assert life.read(agent.BASE, ROOT) == row
