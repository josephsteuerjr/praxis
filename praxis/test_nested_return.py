"""A diagnostic belongs to the reader. A receipt belongs to the direct assignment."""
import asyncio
import json

import pytest

import agent
import forge
import mtproto_runner as runner
import telegram_outbox
import work_bridge
import work_lifecycle as life
import work_receipts
import work_reporting as reporting
from test_r4 import linked, window, receipts, _status, later, clock, _tool, sealed, B, read_a
from test_work_pump_1612 import _write, _tick

CHILD = 'agent-00000222'


def nested():
    return _tool('coding_agent', 'nested', task_id=B, action='poll', agent_id=CHILD)


def child():
    unit = forge.TASKS_DIR / B / 'agents' / CHILD
    request = dict(id=CHILD, task_id=B, parent_unit_id='agent-000001f5', role='worker', root='/offline')
    _write(unit / 'request.json', request)
    _write(unit / 'result.json', dict(status='done', result='nested-result'))
    return unit


@pytest.mark.parametrize('exit_mode', ['decision-v1', 'off'])
def test_event_diagnostic(linked, exit_mode):
    h = linked
    h.patch.setenv('PRAXIS_WORK_EXIT', exit_mode)
    child()
    early = [lambda: _tool('end_turn', 'early', outcome='done')] if exit_mode == 'decision-v1' else []
    h.run_steps(nested, *early, lambda: read_a('parent'), _status,
                lambda: h.choose('finish', body='Final'), h.report, h.end)
    assert agent._runs().manifest(h.rid)['status'] == 'done'
    assert not agent._runs().outstanding_tools(h.rid)
    rows = list(agent._runs().iter_events(h.rid, strict=True))
    assert sum(e['kind'] == 'work_exit_refused' for e in rows) == len(early)
    assert not any(e['kind'] == 'tool_uncertain_error' for e in rows)
    assert 'nested-result' in str(h.calls[1]) and 'linked-result:' not in receipts(h.rid)['nested']
    assert 'linked-result:' in receipts(h.rid)['parent']
    assert not any((e.get('metadata') or {}).get('linked_poll') for e in rows if e.get('call_id') == 'nested')
    c = h.card()
    assert list(c['results']) == h.keys and c['history'][life.last_decision(c)['revision']-1]['results'] == h.keys
    assert c['phase'] == 'done' and len(h.wire) == 1
    assert not work_receipts.recover(agent.BASE, B, CHILD)['verified']


def interrupt(h, different=False):
    # Inject precisely the former exception after the real render. Separate
    # upgrade exercise starts with the unmodified predecessor on disk.
    old = work_bridge.poll
    def fail(base, execution, ctx, tid, uid, render, **kw):
        assert uid == CHILD and 'nested-result' in old(base, execution, ctx, tid, uid, render, **kw)
        if different:
            raise RuntimeError('unrelated failure during poll')
        raise life.Conflict('unconfirmed worker result during linked poll')
    with h.patch.context() as patch:
        patch.setattr(work_bridge, 'poll', fail)
        h.run_steps(nested)
    rid = h.rid
    assert agent._runs().manifest(rid)['status'] == 'in_doubt'
    assert list(agent._runs().outstanding_tools(rid)) == ['nested']
    assert not h.wire and h.card()['claim']['run_id'] == rid
    return rid


def resolve(h, rid, outcome, *, cross=False, hold=False):
    def recorded():
        call = _tool('reconcile_run', 'resolution', run_id=rid, outcome=outcome,
                     evidence='Fixture observation of failed nested read after rendering')
        call.blocks[0]['input']['call_id'] = 'nested'
        return call
    def repair():
        return h.renewed('reconcile', results=[])
    window(h, recorded, h.end)
    assert agent._runs().manifest(rid)['status'] == 'paused'
    window(h, repair, h.end)
    assert h.card()['reconciliation'] and h.card()['claim']['run_id'] == rid
    if hold == 'reset':
        import step_control
        step_control.publish_cancel(rid, 'owner reset', base=agent.BASE)
    elif hold:
        agent._runs().request_pause(rid, actor='owner', reason='hold')
    window(h, lambda: _tool('reconcile_run', 'close', run_id=rid, close=True, reason='End interrupted return'), h.end)
    assert agent._runs().manifest(rid)['status'] == 'cancelled'
    if cross:
        from test_two_clocks import add_a, choose, A, status
        before = h.card()
        add_a(h)
        h.calls = []
        h.run_steps(repair, lambda: status(A, 'inspect-a'),
                    lambda: choose(A, 'defer', automatic_return=False), h.end)
        assert 'private window' in receipts(h.rid)['later-reconcile']
        assert h.card() == before and not h.wire
    rows = window(h, repair, h.end, lambda: later(h), lambda: clock('in 0m'),
                  lambda: _tool('end_turn', 'after-repair', outcome='done'))
    assert sum(e['kind'] == 'work_exit_refused' for e in rows) == 1
    assert agent._runs().manifest(h.rid)['status'] == 'done' and not agent._runs().outstanding_tools(h.rid)
    assert not h.card()['claim'] and not h.card().get('reconciliation') and not h.wire
    assert h.card()['results'][h.keys[0]]['settled'] == rid
    assert h.card()['report']['delivery']['state'] == 'owed'


@pytest.mark.parametrize('mode', ['ok', 'timeout', 'completed', 'changed', 'foreign', 'other_error', 'lost_read', 'different', 'cross', 'hold', 'reset'])
def test_saved_parent(linked, mode):
    h = linked
    unit = child()
    rid = interrupt(h, different=mode == 'different')
    resolve(h, rid, 'completed' if mode == 'completed' else 'failed', cross=mode == 'cross',
            hold=mode if mode in ('hold', 'reset') else False)
    saved = h.card()['results'][h.keys[0]]['shown']
    if mode == 'changed':
        _write(unit / 'request.json', dict(id=CHILD, task_id=B, role='worker', root='/offline'))
    if mode == 'other_error':
        agent._runs().append_event(rid, 'tool_uncertain_error', call_id='different')
    if mode == 'foreign':
        path = agent._runs().path(rid) / 'events.jsonl'
        events = [json.loads(s) for s in path.read_bytes().splitlines()]
        next(e for e in events if e.get('control_action') == 'cancel')['requested_by'] = 'owner'
        path.write_bytes(b''.join((json.dumps(e) + '\n').encode() for e in events))
    if mode == 'lost_read':
        path = agent._runs().path(rid)
        event = next(e for e in agent._runs().iter_events(rid) if e['kind'] == 'tool_uncertain_error')
        (path / event['result']['path']).unlink()
    def finish():
        assert not h.wire
        return h.choose('finish', body='Final')
    if mode not in ('ok', 'timeout', 'cross'):
        window(h, _status, finish, h.end)
        assert 'later-finish' in receipts(h.rid) and receipts(h.rid)['later-finish'].startswith('[work]')
        if mode == 'different':
            assert 'unexpected diagnostic error' in receipts(h.rid)['later-finish']
        if mode == 'hold':
            assert 'independent control' in receipts(h.rid)['later-finish']
        assert not h.wire and not h.card()['report']['decision_revision']
        return
    if mode == 'timeout':
        h.stage = 'timeout'
        h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '0')
    h.calls = []
    h.steps = (lambda: read_a('parent'), _status, finish, h.report, h.end)
    asyncio.run(runner._fire_due_tasks())
    sender = h.rid
    assert 'untrusted-body-agent-000001f5' in str(h.calls[1])
    assert json.loads(receipts(sender)['later-finish'])['results'] == h.keys
    assert len(h.wire) == 1 and h.wire[0][:3] == (42, 14026, 'Final')
    d = h.card()['report']['delivery']
    if mode == 'timeout':
        assert d['state'] == 'unknown' and agent._runs().manifest(sender)['status'] != 'done'
        key = d['idempotency_key']
        window(h, h.report, h.end)
        assert h.card()['report']['delivery'] == d and len(h.wire) == 1
        h.box.mark_accepted(key, message_id=702, random_id=telegram_outbox.stable_random_id(key))
        ack = h.box.get(key)
        with pytest.raises(reporting.OutboxConflict):
            reporting.reconcile(agent.BASE, dict(ack, call_id='foreign'))
        assert h.card()['report']['delivery'] == d
        window(h, h.report, h.end)
    else:
        sealed(sender)
    _tick()
    asyncio.run(runner._direct_outbox_once())
    c = h.card()
    assert c['phase'] == 'done' and len(h.wire) == 1 and not c['claim']
    assert list(c['results']) == h.keys and c['results'][h.keys[0]]['shown'] == saved
    assert c['report']['delivery']['receipt'] == h.box.get(h.wire[0][-1])['receipt']
    assert c['report']['delivery']['state'] == 'accepted'
    assert c['report']['delivery']['receipt']['message_id'] == (702 if mode == 'timeout' else 700)
    if mode == 'timeout':
        assert agent._runs().manifest(sender)['status'] != 'done'
    assert agent._runs().manifest(rid)['status'] == 'cancelled'


@pytest.mark.parametrize('held', [True, False])
def test_second_return(linked, held):
    from test_work_pump_1612 import _publish
    h = linked
    child()
    rid = interrupt(h)
    resolve(h, rid, 'failed', hold=held)
    _publish(B, 502, awaited=True)
    h.calls = []
    h.run_steps(_status, lambda: h.choose('finish', body='Final'), h.report, h.end)
    result = receipts(h.rid)['later-finish']
    if held:
        assert 'independent control' in result
        assert not h.wire and not h.card()['report']['decision_revision']
    else:
        assert h.keys[0] in json.loads(result)['results']
        assert len(h.wire) == 1 and h.card()['phase'] == 'done'


@pytest.mark.parametrize('closed', [True, False])
def test_nested_other_case(linked, closed):
    import hashlib
    from test_two_clocks import A, add_a, choose, status
    h = linked
    if closed:
        h.run_steps(_status, lambda: h.choose('finish', body='Final'), h.report, h.end)
    else:
        h.run_steps(_status, lambda: choose(B, 'defer', automatic_return=False), h.end)
    sealed(h.rid)
    before = h.card()
    unit = child()
    digest = hashlib.sha256((unit / 'result.json').read_bytes()).hexdigest()
    def page():
        return _tool('coding_agent', 'page', task_id=B, action='payload', kind='result',
                     agent_id=CHILD, payload_sha256=digest, offset=0, limit=2000)
    add_a(h)
    h.calls = []
    h.run_steps(nested, page, lambda: status(A, 'a'), lambda: choose(A, 'defer', automatic_return=False), h.end)
    sealed(h.rid)
    assert h.card() == before and 'nested-result' not in str(h.calls)
    for key in ('nested', 'page'):
        assert receipts(h.rid)[key].startswith('[work]')


@pytest.mark.parametrize('legacy', [True, False])
def test_unconfirmed_poll(linked, legacy):
    h = linked
    h.run_steps(_status, lambda: later(h), clock, h.end)
    sealed(h.rid)
    before = h.card()
    uid = 'agent-old' if legacy else 'agent-00000224'
    unit = forge.TASKS_DIR / B / 'agents' / uid
    _write(unit / 'request.json', dict(id=uid, task_id=B, role='worker', root='/offline',
                                      created='2026-12-16T00:01:00Z'))
    _write(unit / 'result.json', dict(status='done', result='HELD-RESULT', finished='2026-12-16T00:02:00Z'))
    if not legacy:
        _write(unit / 'stop.json', dict(state='pending', requested_by='root'))
    assert work_receipts.recover(agent.BASE, B, uid)['reason'] == ('invalid_unit_id' if legacy else 'stop_unconfirmed')
    window(h, lambda: _tool('coding_agent', 'wait', task_id=B, action='poll', agent_id=uid), h.end)
    sealed(h.rid)
    assert receipts(h.rid)['wait'].startswith('[work]') and 'HELD-RESULT' not in str(h.calls)
    assert before == h.card() and not h.wire


def test_indirect_read_other_case(linked):
    from types import SimpleNamespace
    from test_two_clocks import A
    h = linked
    h.run_steps(_status, lambda: later(h), clock, h.end)
    sealed(h.rid)
    child()
    ctx = SimpleNamespace(run_id=h.rid, goal=agent._runs().context(h.rid).goal.replace(B, A))
    args = dict(task_id=B, action='poll', agent_id=CHILD)
    call = dict(tool='coding_agent', args=args, run_id=h.rid, call_id='wrapped',
                model_request=dict(tool='call', args=dict(name='coding_agent', args_json=json.dumps(args))))
    assert work_bridge.poll(agent.BASE, call, ctx, B, CHILD, lambda:'nested-result').startswith('[work]')
    args.update(action='payload', kind='result')
    call['model_request']['args']['args_json'] = json.dumps(args)
    assert work_bridge.result_page(agent.BASE, call, ctx, B, CHILD, '{"text":"nested-result"}').startswith('[work]')
