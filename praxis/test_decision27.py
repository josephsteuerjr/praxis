"""Continuity decision: scripted model, real dispatch, tools, journal and cards."""
import asyncio
import json

import pytest
import agent
import run_manager
import tasks
import work_lifecycle as life
import work_store
import work_exit
import test_work_exit as ex
from test_bound_work_return import bench
from test_work_continuation_1912 import _status, _tool
from test_work_poll_history_2012 import Worker
from test_work_pump_1612 import ROOT, _tick

QUESTION = 'Что критик не смог подтвердить?'


@pytest.fixture
def linked(monkeypatch):
    ex.configure(monkeypatch)
    case = ex.Linked()
    case.setUp()
    try:
        yield case.h
    finally:
        case.doCleanups()


def clock(when='in 1h'):
    return _tool('remind_self', 'clock', kind='linked_window', target=ROOT, when=when, goal=QUESTION)


def later(h, cid='decision'):
    result = h.renewed('continue', results=[], next_move=QUESTION)
    result.blocks[0]['id'] = cid
    return result


def read_a(cid):
    return _tool('coding_agent', cid, action='poll', task_id=ROOT, agent_id='agent-000001f5')


@pytest.mark.parametrize('mode', ['same', 'first_full', 'other', 'same_after_other'])
def test_read_boundary(linked, mode):
    h = linked
    b = Worker(ROOT)
    b.commit()
    steps = [lambda: read_a('first') if mode != 'first_full' else _status(),
             lambda: _status('latest'), lambda: later(h), clock]
    if mode in ('other', 'same_after_other'):
        steps.append(b.poll)
    if mode != 'other':
        steps.append(lambda: read_a('again'))
    n = len(steps)
    h.run_steps(*steps, h.end, lambda: _status('fresh'), lambda: later(h, 'revised'),
                lambda: _tool('end_turn', 'closed', outcome='done'))
    row = h.card()
    assert agent._runs().manifest(h.rid)['status'] == 'done'
    assert len(h.calls) == n + (1 if mode == 'same' else 4)
    assert ('После решения' in str(h.calls[n][-1])) == (mode != 'same')
    assert len(row['results'][h.fact['key']]['polls']) == (2 if mode in ('same', 'same_after_other') else 1)
    assert ('untrusted-body-agent-000001f5' in str(h.calls[2])) == (mode != 'first_full')
    assert not h.wire and row['report']['delivery']['state'] == 'owed'


def test_question_after_plain_alarm(linked):
    h = linked
    tasks.add('wake', 'Different conversation', 'in 3h')
    h.run_steps(_status, lambda: later(h),
                lambda: _tool('remind_self', 'plain', kind='wake', when='in 3h', goal='Other subject'),
                lambda: _tool('end_turn', 'early', outcome='done'), lambda: clock('in 0m'), h.end)
    ordinary = next(t for t in tasks.list_open() if t['goal'] == 'Other subject')
    note = 'Обычный будильник #' + ordinary['id']
    assert note in str(h.calls[3][-1]) and 'не открывает' in str(h.calls[3][-1])
    assert 'Обычный будильник #' not in str(h.calls[2][-1])
    assert 'Ход не закрыт' in str(h.calls[4]) and note in str(h.calls[4][-1])
    assert 'возврат не назначен' not in str(h.calls[5][-1])
    assert h.card()['next_move'] == QUESTION and len(tasks.due()) == 1
    assert agent._runs().manifest(h.rid)['status'] == 'done'
    h.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
    h.patch.setattr(ex.runner, '_self_id', None)
    h.patch.setattr(ex.runner, '_EXPECT_DISCONNECT', asyncio.Event())
    h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
    h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
    h.calls = []
    h.steps = (_status, lambda: h.choose('finish', body=ex.reports.BODY), h.report, h.end)
    asyncio.run(ex.runner._fire_due_tasks())
    asyncio.run(ex.runner._fire_due_tasks())
    assert QUESTION in str(h.calls[0]) and note not in str(h.calls[0][-1])
    assert h.card()['phase'] == 'done' and len(h.wire) == 1


@pytest.mark.parametrize('extra_read', [False, True])
def test_manual_then_report(linked, extra_read):
    h = linked
    b = Worker(ROOT)
    b.commit()
    def pause():
        return h.renewed('defer', automatic_return=False, next_move=QUESTION, results=[])
    h.run_steps(b.poll if extra_read else _status, lambda: _status('latest'), pause, h.end)
    row = h.card()
    assert row['author_phase'] == 'deferred', str(h.calls[-1])[-1700:]
    assert life.last_decision(row)['condition'] == 'manual'
    assert life.view(row)['automatic_return'] is False
    assert agent._runs().manifest(h.rid)['status'] == 'done'
    assert work_exit.WARNING in str(h.calls[-1]) and 'отчёт' in str(h.calls[-1][-1])
    assert not row['claim'] and not row['results'][h.keys[0]]['decision']
    assert row['report']['delivery']['state'] == 'owed' and not row['report']['decision_revision']
    h.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
    _tick()
    assert not h.wire and not tasks.due() and len(h.calls) == 4
    receipt = h.window_steps(lambda: h.choose('resume'), lambda: h.choose('finish', body=ex.reports.BODY), h.report)
    assert json.loads(receipt['report-3'])['state'] == 'accepted'
    _tick()
    assert [w[:3] for w in h.wire] == [(42, 14026, ex.reports.BODY)]


def test_ordinary_manual(bench, monkeypatch):
    wid = ex.ordinary(monkeypatch, bench)
    calls = []
    def model(*a, **kw):
        calls.append(str(kw['messages'][-1]))
        if len(calls) == 1:
            return _tool('work', 'defer', action='defer', work_id=wid, revision=work_store.card(wid)['revision'],
                         wait_for='manual', next_move=QUESTION, reason='Только по запросу')
        return _tool('end_turn', 'close', outcome='done')
    monkeypatch.setattr(agent.llm, 'chat', model)
    ex.tick()
    monkeypatch.setattr(agent, '_runs', lambda: run_manager.RunManager(bench.base))
    ex.tick()
    row = work_store.card(wid)
    assert row['status'] == 'waiting' and row['continuity']['report_required']
    assert row['continuity']['next_move'] == QUESTION and len(calls) == 2
    assert 'отчёт' in calls[-1] and work_exit.WARNING in calls[-1]
    assert bench.manifest(row['run_ids'][-1])['status'] == 'done'


def test_preview_then_full_same_version(linked):
    import forge_runtime
    h = linked
    # Large live diagnostics trigger the real 20k poll limit. The result file stays fixed.
    original = forge_runtime.read_progress
    h.patch.setattr(forge_runtime, 'read_progress', lambda *a, **kw: 'z' * 21000)
    def restore():
        h.patch.setattr(forge_runtime, 'read_progress', original)
        return _status('latest')
    h.run_steps(lambda: read_a('summary'), restore, lambda: later(h), clock, lambda: read_a('full'),
                h.end, lambda: _status('fresh'), lambda: later(h, 'revised'),
                lambda: _tool('end_turn', 'closed', outcome='done'))
    polls = h.card()['results'][h.fact['key']]['polls']
    assert [bool(p.get('preview_only')) for p in polls] == [True, False]
    # Selfdev now preserves the short answer ahead of long diagnostics. It
    # still labels the incomplete record and cannot issue a full receipt.
    assert 'view_truncated' in str(h.calls[2]) and 'untrusted-body-agent-000001f5' in str(h.calls[2])
    assert not polls[0]['marker'] and polls[1]['marker'].startswith('linked-result:')
    assert 'untrusted-body-agent-000001f5' in str(h.calls[5])
    assert 'После решения' in str(h.calls[5][-1]) and 'Ход не закрыт' in str(h.calls[6])
    assert len(h.calls) == 9 and agent._runs().manifest(h.rid)['status'] == 'done'


def test_replaced_result_is_not_a_reread(linked):
    h = linked
    b = Worker(ROOT)
    b.commit()
    first = b.fact['key']
    def changed():
        b.result.update(result='EDITED-B')
        b.commit()
        return b.poll('new-edition')
    h.run_steps(b.poll, lambda: _status('latest'), lambda: later(h), clock, changed, h.end)
    row = h.card()
    assert first != b.fact['key'] and {first, b.fact['key']} <= row['results'].keys()
    assert row.get('reconciliation') and not h.wire
    assert agent._runs().manifest(h.rid)['status'] != 'done'


def test_strict_manual_schema(linked):
    import copy
    import llm
    import work_bridge
    session = next(t for t in agent.FORGE_TOOLS if t['name'] == 'coding_session')
    fresh = copy.deepcopy(session)
    props = fresh['input_schema']['properties']
    props.pop('work', None)
    props['action']['enum'].remove('work')
    work_bridge.describe_pilot([fresh], copy.deepcopy(agent.REMIND_SELF_TOOL), copy.deepcopy(agent.MY_AGENDA_TOOL))
    variants = llm._openai_strict_schema(fresh['input_schema'])['properties']['work']['anyOf']
    form, = [v for v in variants if 'automatic_return' in v.get('properties', {})]
    assert 'defer' in form['properties']['action']['enum']
    padded = dict.fromkeys(form['required']) | dict(action='defer', automatic_return=False, reason='Later',
                                                   revision=2, next_move=QUESTION, results=[])
    assert life._choice(padded)['automatic_return'] is False
    assert set(form['required']) == set(form['properties']) and not form['additionalProperties']
    h = linked
    def pause():
        schema = llm._openai_strict_schema(session['input_schema'])
        assert any('automatic_return' in v.get('required', []) for v in schema['properties']['work']['anyOf'])
        padded['revision'] = h.card()['revision']
        args = dict.fromkeys(schema['required']) | dict(action='work', task_id=ROOT, work=padded)
        return _tool('coding_session', 'direct', **args)
    h.run_steps(_status, clock, pause, h.end)
    alarm, = tasks.list_open()
    assert f"окно #{alarm['id']} не отменено" in str(h.calls[-1][-1])
    assert life.last_decision(h.card())['condition'] == 'manual'
    assert agent._runs().manifest(h.rid)['status'] == 'done' and not h.wire


@pytest.mark.parametrize('prior_full', [False, True])
def test_settled_bundle_in_later_window(linked, prior_full):
    h = linked
    h.run_steps(_status, lambda: later(h), lambda: clock('in 0m'), h.end)
    assert h.card()['results'][h.keys[0]]['settled'] == h.rid
    h.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
    h.patch.setattr(ex.runner, '_self_id', None)
    h.patch.setattr(ex.runner, '_EXPECT_DISCONNECT', asyncio.Event())
    h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
    h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
    h.calls = []
    h.steps = (lambda: read_a('first') if prior_full else _status(), lambda: _status('latest'),
               lambda: later(h), clock, lambda: read_a('full'), h.end, lambda: _status('fix'),
               lambda: later(h, 'new-decision'), lambda: _tool('end_turn', 'last', outcome='done'))
    asyncio.run(ex.runner._fire_due_tasks())
    assert 'untrusted-body-agent-000001f5' in str(h.calls[5])
    assert ('После решения' in str(h.calls[5][-1])) == (not prior_full)
    assert agent._runs().manifest(h.rid)['status'] == 'done' and len(h.calls) == (6 if prior_full else 9)
    assert not h.wire


def test_other_card_pause_cannot_break_this_turn(linked):
    from test_work_pump_1612 import OTHER, _root
    h = linked
    _root(OTHER, linked=True)
    life.materialize(agent.BASE, OTHER)
    b = Worker(OTHER)
    b.commit()
    def choose(action):
        opts = {'automatic_return': False} if action == 'defer' else {}
        return _tool('coding_session', 'other-' + action, action='work', task_id=OTHER,
                     work=dict(action=action, revision=life.read(agent.BASE, OTHER)['revision'],
                               reason='Another case', next_move=QUESTION, results=[], **opts))
    h.run_steps(b.poll, lambda: _tool('coding_session', 'other-status', action='status', task_id=OTHER),
                lambda: choose('defer'), lambda: choose('continue'),
                lambda: _tool('remind_self', 'other-window', kind='linked_window', target=OTHER,
                              when='in 2h', goal=QUESTION), _status, lambda: later(h), clock, h.end)
    assert life.read(agent.BASE, OTHER)['author_phase'] == 'active'
    assert 'другого дела' in str(h.calls[3])
    assert agent._runs().manifest(h.rid)['status'] == 'done' and len(h.calls) == 9
    assert {t['target'] for t in tasks.list_open()} == {ROOT, OTHER}


@pytest.mark.parametrize('already_read', [False, True])
def test_paged_result_after_preview(linked, already_read):
    h = linked
    b = Worker(ROOT, preview=True)
    b.commit()
    def page(offset, cid, limit=8000):
        return lambda: _tool('coding_agent', cid, action='payload', kind='result', task_id=ROOT,
                             agent_id=b.uid, payload_sha256=b.sha, offset=offset, limit=limit)
    reads = [page(i, f'p{i}', 3000) for i in range(0, 22000, 3000)]
    before = reads if already_read else []
    after = [page(5200, 'repeat')] if already_read else reads
    steps = [b.poll, *before, lambda: _status('latest'), lambda: later(h), clock, *after]
    h.run_steps(*steps, h.end, lambda: _status('fix'), lambda: later(h, 'revised'),
                lambda: _tool('end_turn', 'last', outcome='done'))
    assert 'view_truncated' in str(h.calls[1]) and 'FINAL-B' not in str(h.calls[1])
    assert 'FINAL-B' in str(h.calls[len(steps)])
    if already_read:
        assert '"next_offset": 7200' in str(h.calls[len(steps)][-2:])
    assert not any('chars externalized' in str(c) for c in h.calls if 'FINAL-B' in str(c))
    assert ('После решения' in str(h.calls[len(steps)][-1])) == (not already_read)
    assert len(h.calls) == len(steps) + (1 if already_read else 4)
    assert agent._runs().manifest(h.rid)['status'] == 'done'
