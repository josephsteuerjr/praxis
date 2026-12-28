"""Decision-v1: cancelling an intermediate DM is not cancelling the promise."""
import asyncio
from unittest.mock import patch

import pytest

import test_work_delivery as delivery
import step_control
import telegram_outbox
import work_cases as cases
import work_delivery
import work_dispatch
import work_store
from run_context import RunContext

runner = delivery.runner


@pytest.fixture
def fx(monkeypatch):
    monkeypatch.setenv('PRAXIS_WORK_EXIT', 'decision-v1')
    case = delivery.WorkDelivery()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def start(fx):
    ctx = RunContext.create(kind='chat_turn', goal='Compare', principal_id='42', scope='owner',
                            origin_chat_id=42, delivery_chat_id=42, origin_message_ids=[9])
    fx.manager.create(ctx, 'DM')
    fx.manager.transition(ctx.run_id, 'running')
    row = cases.execute(ctx, 'accept', goal='Compare', next_move='Check both', report_required=True)
    fx.manager.transition(ctx.run_id, 'done')
    return ctx, row


@pytest.mark.parametrize('prepared', [False, True])
def test_notice_withdrawal_preserves_wait_and_final_delivery(fx, prepared):
    ctx, row = start(fx)
    notice = cases.execute(ctx, 'defer', work_id=row['id'], revision=row['revision'], wait_for='message',
                           reason='Need another draft', report_text='Please attach it.', reply_to=9)
    key = fx.key(row) + ':notice:' + str(notice['revision'])
    if prepared:
        work_delivery._prepare(notice, fx.box, runner)
        stale = fx.box.begin_attempt(key)
        work_dispatch.observe(42, 10, sender_id=42, reply_to=9, text='Here it is')
    args = dict(work_id=row['id'], revision=fx.card(row)['revision'], reason='Already asked', _call_id='withdraw')
    current = cases.execute(ctx, 'cancel', **args)
    assert cases.execute(ctx, 'cancel', **args) == current
    c = current['continuity']
    assert (current['status'], current['phase']) == ('waiting', 'execute')
    assert c['report_required'] and not c['report']
    assert (c['wait_for'], c['reply_to'], c['reason']) == ('message', 9, 'Need another draft')
    assert c['notices'][key]['state'] == 'withdrawn' and c['notices'][key]['reason'] == 'Already asked'
    assert work_dispatch._due(current) is prepared
    if prepared:
        with pytest.raises(ValueError):
            work_delivery.claim_transport(stale, runner, outbox=fx.box)
    asyncio.run(runner._direct_outbox_once())
    fx.drive()
    assert not fx.wire
    cases.execute(ctx, 'finish', work_id=row['id'], revision=current['revision'], evidence='Compared',
                  report_text='Done.')
    fx.drive()
    fx.drive()
    assert fx.wire == [(42, 9, 'Done.')] and fx.card(row)['status'] == 'done'


def authored(fx):
    _, row = start(fx)
    wid = row['id']
    author = RunContext.create(kind='task_window', goal='Check', principal_id='praxis:self', scope='owner', work_id=wid)
    fx.manager.create(author, 'Return')
    fx.manager.transition(author.run_id, 'running')
    def reserve(current):
        current['status'] = 'running'
        current['continuity']['claim'] = {'run_id': author.run_id}
    cases.update(wid, reserve)
    current = work_store.attach_run(wid, author.run_id)
    return author.run_id, cases.execute(author, 'finish', work_id=wid, revision=current['revision'],
                                        evidence='Compared', report_text='Done.')


@pytest.mark.parametrize('rollback', [False, True])
@pytest.mark.parametrize('control', ['pause', 'cancel', 'reset'])
def test_control_during_resolution_holds_the_actual_author(fx, monkeypatch, control, rollback):
    rid, row = authored(fx)
    async def stop(peer):
        if control == 'reset':
            step_control.publish_cancel(rid, 'Stop', base=fx.manager.base)
        elif control == 'cancel':
            fx.manager.request_cancel(rid, actor='owner')
        else:
            fx.manager.request_pause(rid, actor='owner')
        return peer
    with monkeypatch.context() as m:
        m.setattr(runner, '_resolve_entity', stop)
        fx.drive()
    entry = fx.box.get(fx.key(row))
    assert not fx.wire and fx.report(row)['state'] == 'queued'
    assert (entry['state'], entry['attempts']) == ('pending', 0)
    if rollback:
        monkeypatch.delenv('PRAXIS_WORK_EXIT')
        assert cases.enabled()
        fx.box = telegram_outbox.TelegramOutbox(fx.box.root)
        fx.enterContext(patch.object(runner, '_DIRECT_OUTBOX', fx.box))
        asyncio.run(runner._direct_outbox_once())
    fx.drive()
    assert not fx.wire and fx.report(row)['state'] == 'queued'
    assert fx.box.get(fx.key(row)) == entry
    if control == 'pause':
        fx.manager.resume(rid, actor='owner')
        fx.drive()
        fx.drive()
        assert fx.wire == [(42, 9, 'Done.')] and fx.card(row)['status'] == 'done'


@pytest.mark.parametrize('prepared', [False, True])
def test_exit_rollback_cannot_release_cancelled_draft_or_block_another_case(fx, monkeypatch, prepared):
    rid, row = authored(fx)
    key = fx.key(row)
    marker = None
    if prepared:
        work_delivery._prepare(row, fx.box, runner)
        marker = fx.box.begin_attempt(key)  # Stopped before wire admission.
    fx.manager.request_cancel(rid, actor='owner')
    snapshot = fx.card(row)
    monkeypatch.delenv('PRAXIS_WORK_EXIT')
    box = telegram_outbox.TelegramOutbox(fx.box.root)
    fx.enterContext(patch.object(runner, '_DIRECT_OUTBOX', box))
    other = fx.prepare_case(slot='good')
    asyncio.run(runner._direct_outbox_once())
    fx.drive()
    fx.drive()
    assert fx.card(row) == snapshot and box.get(key) == marker
    assert fx.wire == [(42, 9, 'Draft checks passed.')] and fx.card(other)['status'] == 'done'


@pytest.mark.parametrize('rollback', [False, True])
def test_pause_before_prepare_and_inside_final_claim(fx, monkeypatch, rollback):
    rid, row = authored(fx)
    fx.manager.request_pause(rid, actor='owner')
    fx.drive()
    if rollback:
        monkeypatch.delenv('PRAXIS_WORK_EXIT')
        fx.drive()
    assert fx.box.get(fx.key(row)) is None and fx.report(row)['state'] == 'ready'
    fx.manager.resume(rid, actor='owner')
    work_delivery._prepare(row, fx.box, runner)
    entry = fx.box.begin_attempt(fx.key(row))
    get = fx.box.get
    def pause_after_read(*args, **kwargs):
        value = get(*args, **kwargs)
        fx.manager.request_pause(rid, actor='owner')
        return value
    monkeypatch.setattr(fx.box, 'get', pause_after_read)
    with pytest.raises(ValueError, match='author'):
        work_delivery.claim_transport(entry, runner, outbox=fx.box)
    assert fx.report(row)['state'] == 'queued' and not fx.wire


@pytest.mark.parametrize('rollback', [False, True])
def test_old_card_without_author_cannot_borrow_source_or_block_exact_receipt(fx, monkeypatch, rollback):
    row = fx.prepare_case()
    cases.update(row['id'], lambda r: r['continuity'].pop('decided_by'))
    if rollback:
        monkeypatch.delenv('PRAXIS_WORK_EXIT')
    fx.drive()
    assert fx.report(row)['state'] == 'ready' and not fx.wire
    other = fx.prepare_case(slot='ack')
    fx.timeout = True
    fx.drive()
    assert fx.report(other)['state'] == 'unknown'
    cases.update(other['id'], lambda r: r['continuity'].pop('decided_by'))
    fx.box.mark_accepted(fx.key(other), message_id=702)
    fx.drive()
    assert fx.card(other)['status'] == 'done' and len(fx.wire) == 1
