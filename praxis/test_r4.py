"""Independent private windows; production close loop, scripted I/O only."""
import asyncio
import json

import pytest

import agent
import mtproto_runner as runner
import run_manager
import tasks
import telegram_outbox
import work_exit
import work_lifecycle as life
from test_exit_tools import profile, case
from test_decision27 import linked, read_a, later, clock
from test_two_clocks import B, A, add_a, choose, status, sealed, receipts
from test_work_continuation_1912 import _tool, _status, _say
from test_work_poll_history_2012 import Worker
from test_work_pump_1612 import _tick


def window(h, *steps):
    h.patch.setattr(agent, '_RUN_MANAGER', run_manager.RunManager(agent.BASE))
    h.patch.setattr(runner, '_self_id', None)
    h.patch.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
    h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
    h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
    h.calls = []
    h.steps = steps
    asyncio.run(runner._task_window('Inspect independently', keep_transport=True))
    return list(agent._runs().iter_events(h.rid, strict=True))


@pytest.mark.parametrize('mode', ['summary', 'consumed', 'exhausted', 'late', 'repeat'])
def test_new_read(linked, mode):
    h = linked
    marker = 'untrusted-body-agent-000001f5'
    if mode in ('late', 'exhausted'):
        h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '0')
        steps = [lambda: later(h), clock, lambda: read_a('late')] if mode == 'late' else []
        h.run_steps(_status, *steps, lambda: _say('No decision'))
        assert work_exit.exhausted(list(agent._runs().iter_events(h.rid)))
        _tick()
        h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '4')
    else:
        first = (lambda: read_a('old')) if mode == 'repeat' else _status
        decision = (lambda: h.choose('continue')) if mode == 'consumed' else (lambda: later(h))
        h.run_steps(first, lambda: _status('latest'), decision, clock, h.end)
        sealed(h.rid)
    assert (marker in str(h.calls)) == (mode in ('late', 'repeat'))
    saved = h.card()['results'][h.keys[0]]
    assert saved['settled'] and bool(saved['decision']) == (mode == 'consumed')
    previous = life.last_decision(h.card())
    arm = (clock,) if mode == 'exhausted' else ()
    log = window(h, lambda: read_a('read'), h.end, lambda: _status('updated'), lambda: later(h, 'fix'),
                 *arm, lambda: _tool('end_turn', 'final', outcome='done'))
    assert marker in str(h.calls[1]) and marker in receipts(h.rid)['read']
    assert sum(e['kind'] == 'work_exit_refused' for e in log) == int(mode != 'repeat')
    assert agent._runs().manifest(h.rid)['status'] == 'done'
    assert len(h.calls) == (2 if mode == 'repeat' else 5 + len(arm))
    assert (life.last_decision(h.card()) == previous) == (mode == 'repeat')
    assert h.card()['results'][h.keys[0]]['shown'] == saved['shown']
    assert len(tasks.list_open()) == 1 and h.card()['report']['delivery']['state'] == 'owed'
    assert not h.wire


@pytest.mark.parametrize('lost', [True, False])
def test_later_sender(linked, lost):
    h = linked
    h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '0')
    h.run_steps(_status, lambda: h.choose('finish', body='Final'), h.end, h.end)
    assert h.card()['phase'] == 'reporting' and not h.wire and not h.card()['claim']
    h.stage = 'timeout' if lost else ''
    log = window(h, h.report, h.end)
    sender = h.rid
    delivery = h.card()['report']['delivery']
    assert delivery['run_id'] == sender and len(h.wire) == 1
    if lost:
        # task_window has no Forge claim to release: inspect its own refusal
        # and terminal event, not the forge_event_turn recovery certificate.
        assert delivery['state'] == 'unknown' and agent._runs().manifest(sender)['status'] == 'failed'
        refusal, = [e for e in log if e['kind'] == 'work_exit_refused']
        assert refusal['exhausted'] and 'Доставка не подтверждена' in refusal['missing']
        window(h, h.report, h.end)
        sealed(h.rid)
        assert json.loads(receipts(h.rid)['report-1'])['state'] == 'unknown'
        assert h.card()['report']['delivery'] == delivery
        key = delivery['idempotency_key']
        h.box.mark_accepted(key, message_id=701, random_id=telegram_outbox.stable_random_id(key))
        window(h, h.report, h.end)
        sealed(h.rid)
        assert json.loads(receipts(h.rid)['report-1'])['state'] == 'accepted'
        assert agent._runs().manifest(sender)['status'] != 'done'
    else:
        sealed(sender)
    assert h.card()['phase'] == 'done' and len(h.wire) == 1
    assert sum(e['action'] == 'finish' for e in h.card()['history']) == 1


def test_private_preview_on_pause(linked):
    h = linked
    worker = Worker(B, preview=True)
    worker.commit()
    h.run_steps(_status, lambda: choose(B, 'defer', automatic_return=False), h.end)
    sealed(h.rid)
    paused = h.card()
    window(h, worker.poll, h.end)
    sealed(h.rid)
    assert 'resume' in receipts(h.rid)['read-b'] and 'END-OF-JOURNAL-B' not in str(h.calls)
    assert h.card() == paused and not h.wire


def test_foreign_first_read(linked):
    h = linked
    h.run_steps(_status, lambda: later(h), clock, h.end)
    sealed(h.rid)
    before = h.card()
    add_a(h)
    h.calls = []
    h.run_steps(lambda: read_a('foreign'), lambda: status(A, 'status'),
                lambda: choose(A, 'defer', automatic_return=False), h.end)
    sealed(h.rid)
    assert 'личном окне' in receipts(h.rid)['foreign'] and 'untrusted-body-agent-000001f5' not in str(h.calls)
    assert h.card() == before and not h.wire


@pytest.mark.parametrize('page', [False, True])
def test_private_missing_tools(case, page):
    h = case
    profile(h, 'coding_session', 'remind_self')
    h.run_steps(_status, lambda: later(h), clock, h.end)
    sealed(h.rid)
    before = h.card()
    profile(h, 'coding_agent')
    h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '0')
    def read():
        if not page:
            return read_a('read')
        return _tool('coding_agent', 'read', action='payload', kind='result', task_id=B,
                     agent_id=h.fact['agent_id'], payload_sha256=h.fact['result_sha'], offset=0, limit=2000)
    log = window(h, read, h.end)
    assert 'read' in receipts(h.rid)
    assert 'coding_session' in receipts(h.rid)['read'] and 'untrusted-body' not in receipts(h.rid)['read']
    assert not any(e['kind'] in ('work_exit_subject', 'work_exit_page') for e in log)
    sealed(h.rid)
    assert h.card() == before


def test_conditional_pause(linked):
    h = linked
    h.run_steps(_status, lambda: later(h), clock, h.end)
    sealed(h.rid)
    worker = Worker(B)
    def wait():
        return _tool('remind_self', 'wait', kind='wake', goal='Inspect', after_forge_task=B,
                     after_forge_agent=worker.uid)
    def pause():
        return choose(B, 'defer', resume_on=next(iter(h.card()['waits'])))
    def read():
        assert life.last_decision(h.card())['condition'] == 'pending'
        return read_a('new')
    window(h, wait, pause, read, h.end)
    assert 'resume' in receipts(h.rid)['new'] and 'untrusted-body' not in receipts(h.rid)['new']
    sealed(h.rid)
    assert life.last_decision(h.card())['condition'] == 'pending'


def test_foreign_closed(linked):
    h = linked
    h.run_steps(_status, lambda: h.choose('finish', body='Final'), h.report, h.end)
    sealed(h.rid)
    before = h.card()
    assert before['phase'] == 'done'
    add_a(h)
    h.calls = []
    h.run_steps(lambda: read_a('foreign'), lambda: status(A,'a'),
                lambda: choose(A, 'defer', automatic_return=False), h.end)
    sealed(h.rid)
    assert h.card() == before and 'untrusted-body' not in receipts(h.rid)['foreign']


@pytest.mark.parametrize('read', [False,True])
def test_page_across_windows(linked, read):
    h = linked
    worker = Worker(B, preview=True)
    worker.commit()
    def piece(offset,cid):
        return lambda: _tool('coding_agent',cid,action='payload',kind='result',task_id=B,agent_id=worker.uid,
                             payload_sha256=worker.sha,offset=offset,limit=1200)
    initial = [piece(0,'p0'),piece(1200,'p1')] if read else [piece(0,'p0')]
    h.run_steps(worker.poll,*initial,lambda:_status('updated'),lambda:later(h),clock,h.end)
    sealed(h.rid)
    log=window(h,piece(500,'another'),h.end,lambda:_status('fresh'),lambda:later(h,'fix'),
               lambda:_tool('end_turn','last',outcome='done'))
    assert '"offset": 500' in receipts(h.rid)['another']
    assert agent._runs().manifest(h.rid)['status']=='done'
    assert len(h.calls)==(2 if read else 5)
    assert sum(e['kind']=='work_exit_refused' for e in log)==int(not read)
