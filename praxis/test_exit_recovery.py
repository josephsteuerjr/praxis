"""Reopen the stores, dispatch one task, lose the ACK, reconcile it later."""
import asyncio
import json
import pytest
import agent
import mtproto_runner as runner
import run_manager
import telegram_outbox
import work_cases
import work_delivery
import work_store
import test_work_exit as ex
from test_bound_work_return import bench
from test_decision27 import linked, read_a, clock, later
from test_two_clocks import add_a, A, B, choose, read, status, receipts, sealed
from test_work_continuation_1912 import _tool, _status
from test_work_pump_1612 import _tick


def reopen(p, root, box):
    manager = run_manager.RunManager(root)
    p.setattr(agent, '_runs', lambda: manager)
    box = telegram_outbox.TelegramOutbox(box.root)
    p.setattr(runner, '_DIRECT_OUTBOX', box)
    p.setattr(runner, '_DIRECT_OUTBOX_RECOVERY', {})
    p.setattr(runner, '_DIRECT_OUTBOX_RECONCILED', set())
    box.recover()
    return box


def drive():
    asyncio.run(runner._fire_due_tasks())
    asyncio.run(runner._continuity_reports_once())
    asyncio.run(runner._direct_outbox_once())


def test_ordinary_restart(bench, monkeypatch):
    p = monkeypatch
    wid = ex.ordinary(p, bench)
    wire = []
    box = reopen(p, bench.base, telegram_outbox.TelegramOutbox(bench.base / 'box'))
    async def resolve(peer):
        return peer
    async def send(peer, text, *, reply_to):
        wire.append((peer, reply_to, text))
        raise TimeoutError('ACK lost')
    p.setattr(runner, '_resolve_entity', resolve)
    p.setattr(runner.client, 'send_message', send, raising=False)
    p.setattr(runner, '_owner_dm', lambda: (42, 'test'))
    p.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
    p.setattr(runner, '_SHUTDOWN', asyncio.Event())
    p.setattr(runner.rooms, 'is_frozen', lambda *a, **kw: False)
    def card():
        return work_store.card(wid)
    def action(act, **kw):
        return _tool('work', act, action=act, work_id=wid, revision=card()['revision'], **kw)
    steps = iter([lambda: action('defer', wait_for='manual', reason='Later'),
                  lambda: _tool('end_turn','close',outcome='done'),
                  lambda: action('finish', evidence='Checked', report_text='Result'),
                  lambda: _tool('end_turn','close',outcome='done')])
    p.setattr(agent.llm, 'chat', lambda *a, **kw: next(steps)())
    drive()
    paused = card()
    assert paused['status'] == 'waiting' and paused['continuity']['report_required']
    first, = paused['run_ids']
    sealed(first)
    box = reopen(p, bench.base, box)
    drive()
    assert card() == paused and not wire
    owner = agent._runs().context(paused['continuity']['source']['run_id'])
    work_cases.execute(owner, 'revise', revision=paused['revision'], work_id=wid,
                       wait_for='ready', next_move='Review saved result', _call_id='resume')
    assert not wire and card()['continuity']['report_required']
    drive()
    sealed(card()['run_ids'][-1])
    assert card()['run_ids'][0] == first and len(card()['run_ids']) == 2
    key = work_delivery.PREFIX + wid
    assert wire == [(42,501,'Result')]
    box = reopen(p, bench.base, box)
    drive(); drive()
    assert card()['status'] == 'verifying' and card()['continuity']['report']['state'] == 'unknown'
    assert len(wire) == 1
    box.mark_accepted(key, message_id=711)
    drive(); drive()
    assert card()['status'] == 'done' and card()['continuity']['report']['receipt']['message_id'] == 711
    assert len(wire) == 1


def test_no_early_finish_or_report(linked):
    h = linked
    h.run_steps(lambda:read_a('b1'), _status, lambda:choose(B,'defer',automatic_return=False),h.end)
    sealed(h.rid)
    before = h.card()
    fa = add_a(h)
    h.calls = []
    h.run_steps(lambda:read(A,fa,'a1'),lambda:status(A,'a0'),lambda:choose(A,'continue'),
                lambda:_tool('remind_self','clock',kind='linked_window',when='in 1h',target=A,goal='Question A'),
                lambda:read(B,h.fact,'b2'), lambda:h.choose('finish',body='Too soon'), h.end)
    assert h.card() == before and not h.wire
    assert 'resume explicitly' in receipts(h.rid)['later-finish']
    sealed(h.rid)
    h.window_steps(h.report)
    assert h.card() == before and not h.wire


@pytest.mark.parametrize('ack', ['late', 'absent', 'other'])
def test_linked_restart_late_ack(linked, ack):
    h = linked
    p = h.patch
    p.setattr(runner, '_self_id', None)
    p.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
    p.setattr(agent, '_mailbox_evidence', lambda: '')
    p.setattr(agent, '_mailbox_frame_block', lambda: '')
    h.run_steps(lambda:read_a('b1'), _status, lambda:choose(B,'defer',automatic_return=False),h.end)
    sealed(h.rid)
    before = h.card()
    h.box = reopen(p, agent.BASE, h.box)
    drive(); _tick()
    assert h.card() == before and not h.wire
    # A real private window, with the production closing loop (no forced done).
    h.calls = []
    h.steps = (lambda:h.choose('resume'), lambda:later(h), lambda:clock('in 0m'), h.end)
    asyncio.run(runner._task_window('Resume saved case',keep_transport=True))
    sealed(h.rid)
    assert h.card()['report'] == before['report'] and not h.wire
    h.stage = 'timeout'
    h.calls = []
    h.steps = (_status, lambda:h.choose('finish',body='Done'), h.report, h.end, h.end, h.end, h.end)
    drive()
    assert [w[:3] for w in h.wire] == [(42,14026,'Done')]
    d = h.card()['report']['delivery']
    assert d['state'] == 'unknown' and not d['receipt']
    assert agent._runs().manifest(h.rid)['status'] != 'done'
    assert 'Решение finish принято' in str(h.calls[3][-1])
    key = d['idempotency_key']
    h.box = reopen(p, agent.BASE, h.box)
    h.stage = ''
    drive(); drive(); _tick()
    assert h.card()['report']['delivery'] == d and len(h.wire) == 1
    assert '[linked_window]' in h.window_steps(lambda:clock('in 0m'))['clock']
    def late():
        assert h.card()['report']['delivery'] == d
        if ack == 'late':
            h.box.mark_accepted(key, message_id=700, random_id=telegram_outbox.stable_random_id(key))
        elif ack == 'other':
            other = 'independent-send-27'
            h.box.prepare_text(other, peer_id=42, topic_id=None, reply_to=14026, text='Done',
                               run_id=h.rid, call_id='other', purpose='tool:send_message')
            h.box.begin_attempt(other)
            h.box.mark_accepted(other, message_id=701, random_id=telegram_outbox.stable_random_id(other))
        return h.report()
    h.calls = []
    h.steps = (late,h.end)
    drive(); drive()
    assert len(h.calls) == 2 and len(h.wire) == 1
    assert sum(e['action'] == 'finish' for e in h.card()['history']) == 1
    if ack == 'late':
        assert h.card()['phase'] == 'done'
        assert h.card()['report']['delivery']['receipt']['message_id'] == 700
        assert json.loads(receipts(h.rid)['report-1'])['state'] == 'accepted'
    else:
        assert h.card()['phase'] == 'reporting' and h.card()['report']['delivery'] == d
        assert json.loads(receipts(h.rid)['report-1'])['state'] == 'unknown'
        assert 'долг останется до квитанции' in str(h.calls[-1])
    sealed(h.rid)


@pytest.mark.parametrize('preview', [False, True])
def test_read_before_a_later_pause(linked, preview):
    from test_work_poll_history_2012 import Worker
    h = linked
    h.patch.setattr(runner, '_self_id', None)
    h.patch.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
    h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
    h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
    worker = Worker(B, preview=True)
    worker.commit()
    h.run_steps(worker.poll if preview else lambda:read_a('first'), _status, lambda:later(h),
                lambda:clock('in 0m'), h.end)
    sealed(h.rid)
    h.calls = []
    h.steps = (_status, lambda:choose(B,'defer',automatic_return=False),h.end)
    asyncio.run(runner._fire_due_tasks())
    sealed(h.rid)
    paused = h.card()
    add_a(h)
    h.calls = []
    def page():
        return _tool('coding_agent', 'page', action='payload', kind='result', task_id=B,
                     agent_id=worker.uid, payload_sha256=worker.sha, offset=0, limit=2000)
    h.run_steps(page if preview else lambda:read_a('again'), lambda:status(A,'peek'),
                lambda:choose(A,'defer',automatic_return=False),h.end)
    sealed(h.rid)
    assert paused == h.card() and not h.wire
    if preview:
        assert 'resume' in receipts(h.rid)['page'] and 'FINAL-B' not in str(h.calls)
    else:
        assert 'untrusted-body-agent-000001f5' in str(h.calls[1])
