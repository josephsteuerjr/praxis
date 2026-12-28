"""Decision-mode admission against real private offerings, not catalog membership."""
import asyncio
import json

import pytest

import agent
import mtproto_runner as runner
import tasks
import telegram_outbox
import tool_offerings
import tool_profile
import work_lifecycle as life
import work_return
import test_work_reporting_2112 as reports
from test_decision27 import clock, later
from test_two_clocks import receipts, sealed
from test_work_continuation_1912 import _inputs, _status
from test_work_exit import configure
from test_work_pump_1612 import ROOT, _pending, _tick


@pytest.fixture
def case(monkeypatch, request):
    configure(monkeypatch)
    h = reports.Reporting()
    try:
        h.setup_case(profile=True, current_contract=True, promise=getattr(request, 'param', True))
        h.patch.setenv('PRAXIS_TOOLS_POINTERS', 'on')
        h.patch.setenv('PRAXIS_TOOL_PROFILE_OVERRIDE', 'forge')
        h.patch.setattr(runner, '_self_id', None)
        h.patch.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
        h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
        h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
        yield h
    finally:
        h.doCleanups()


def profile(h, *native):
    known = tool_offerings.local_function_names(agent.catalog_tools_for(h.source, include_profile=True))
    pinned = (tool_offerings.PROFILE_CORE | agent.owner_telegram_tools.NAMES) & known
    _, _, ledger = tool_profile.change(
        agent.BASE, action='set', scope='global', room_id='', expected_revision=tool_profile.load(agent.BASE).revision,
        known=known, pinned=pinned, reason='private decision test', run_id='run-profile-test',
        mode='pointers', native=list(native))
    return ledger.raw


def check_native(h, *native):
    expected = set(native)
    inputs = _inputs(h.rid)
    assert len(inputs) == len(h.calls) > 0
    for _, payload in inputs:
        names = tool_offerings.local_function_names(payload['tools'])
        assert 'call' in names and names & {'coding_session', 'remind_self'} == expected


@pytest.mark.parametrize('case', [True, False], indirect=True)
@pytest.mark.parametrize('missing', ['coding_session', 'remind_self'])
def test_hold_until_both_direct_then_protect_one_shot_alarm(case, missing):
    h = case
    remaining = {'coding_session', 'remind_self'} - {missing}
    before = profile(h, *remaining)
    _tick()
    _tick()
    row = h.card()
    assert not h.calls and not row['claim'] and not row['results'][h.keys[0]]['shown']
    assert h.event['dedup_key'] in _pending() and tool_profile.load(agent.BASE).raw == before

    profile(h, 'coding_session', 'remind_self')
    h.run_steps(_status, lambda: later(h), lambda: clock('in 0m'), h.end)
    sealed(h.rid)
    check_native(h, 'coding_session', 'remind_self')
    alarm, = tasks.due()
    assert alarm['kind'] == 'linked_window' and not _pending()

    before = profile(h, *remaining)
    h.calls = []
    asyncio.run(runner._fire_due_tasks())
    assert not h.calls and not h.wire and tasks.due() == [alarm]
    assert tool_profile.load(agent.BASE).raw == before
    profile(h, 'coding_session', 'remind_self')
    promise = bool(row.get('report'))
    def finish():
        return h.choose('finish', body=reports.BODY if promise else None)
    h.steps = (_status, finish, h.report, h.end) if promise else (_status, finish, h.end)
    asyncio.run(runner._fire_due_tasks())
    asyncio.run(runner._fire_due_tasks())
    sealed(h.rid)
    check_native(h, 'coding_session', 'remind_self')
    assert h.card()['phase'] == 'done' and len(h.wire) == int(promise) and not tasks.due()


def test_undispatched_reservation_survives_profile_change(case):
    h = case
    life.observe(agent.BASE, h.fact, publication=h.event['id'], wake=agent.forge_wake_key(h.event))
    claim = work_return.reserve(agent.BASE, ROOT, agent._runs(), agent.forge_wake_key)
    assert claim
    profile(h, 'coding_session')
    _tick()
    assert not h.calls and h.card()['claim'] == claim and h.event['dedup_key'] in _pending()
    profile(h, 'coding_session', 'remind_self')
    h.run_steps(_status, lambda: h.choose('finish', body=reports.BODY), h.report, h.end)
    assert h.rid == claim['run_id']
    h.delivered()


def test_changed_future_profile_does_not_prevent_receipt_read_or_close(case):
    h = case
    profile(h, 'coding_session', 'remind_self')
    def read_again():
        assert h.card()['report']['delivery']['state'] == 'accepted'
        profile(h, 'remind_self')
        assert not agent.linked_report_available()
        return h.report(report_text=reports.BODY)
    h.run_steps(_status, lambda: h.choose('finish', body=reports.BODY), h.report, read_again, h.end)
    sealed(h.rid)
    h.delivered()
    check_native(h, 'coding_session', 'remind_self')
    saved = receipts(h.rid)
    assert json.loads(saved['report-3'])['receipt'] == json.loads(saved['report-4'])['receipt']


def test_off_retains_session_only_reporting(case):
    h = case
    h.patch.setenv('PRAXIS_WORK_EXIT', 'off')
    profile(h, 'coding_session')
    h.run_steps(lambda: h.decision('finish'), h.report, h.end)
    h.delivered()
    check_native(h, 'coding_session')


def test_reporting_alarm_needs_session_but_not_new_reminder(case):
    h = case
    profile(h, 'coding_session', 'remind_self')
    h.stage = 'timeout'
    h.run_steps(_status, lambda: clock('in 0m'), lambda: h.choose('finish', body=reports.BODY),
                h.report, h.end, h.end, h.end, h.end)
    row = h.card()
    assert row['phase'] == 'reporting' and row['report']['delivery']['state'] == 'unknown'
    assert not row['claim'] and len(h.wire) == 1
    alarm, = tasks.due()
    h.calls = []
    h.stage = ''
    profile(h, 'remind_self')
    asyncio.run(runner._fire_due_tasks())
    assert tasks.due() == [alarm] and not h.calls

    def late_ack():
        key = row['report']['delivery']['idempotency_key']
        h.box.mark_accepted(key, message_id=700, random_id=telegram_outbox.stable_random_id(key))
        return h.report()

    profile(h, 'coding_session')
    h.steps = (late_ack, h.end)
    asyncio.run(runner._fire_due_tasks())
    sealed(h.rid)
    check_native(h, 'coding_session')
    assert json.loads(receipts(h.rid)['report-1'])['state'] == 'accepted'
    assert h.card()['phase'] == 'done' and len(h.wire) == 1 and not tasks.due()
