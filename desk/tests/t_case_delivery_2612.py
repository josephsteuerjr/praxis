"""Real local cards, run snapshots, freeze controls, archive receipts; no provider."""
import json
from types import SimpleNamespace

import pytest

import agent
import owner_stop
import run_context
import run_manager
import transport
import work_cases as cases
import work_delivery
import work_store as store
from deskd import freeze, rooms
from localharness import case_delivery, case_dispatch
from localharness.continuity import Continuity


TEXT = '  Été\nПроверено 🐍 / 测试 (id 666)  '


@pytest.fixture
def window(tmp_path, monkeypatch):
    cfg = tmp_path / 'helene.json'
    cfg.write_text('{"lang":"en","agent":{"frame_language":"fr"}}', encoding='utf-8')
    monkeypatch.setenv('HELENE_CONFIG', str(cfg))
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    monkeypatch.setenv('PRAXIS_BASE', str(tmp_path))
    manager = run_manager.RunManager(tmp_path)
    monkeypatch.setattr(agent, 'BASE', tmp_path)
    monkeypatch.setattr(store, 'BASE', tmp_path)
    monkeypatch.setattr(agent, '_RUN_MANAGER', manager)
    monkeypatch.setattr(agent, '_helene_continuity', None, raising=False)
    monkeypatch.setattr(owner_stop, '_tree', tmp_path)
    monkeypatch.setattr(owner_stop, 'stopped', lambda: False)
    for module, attr in ((agent, '_create_durable_run'), (agent, 'resume_durable_run'),
                         (agent._AgentResumeRuntime, '_validate_current_authority'),
                         (agent.run_snapshot, 'write')):
        monkeypatch.setattr(module, attr, getattr(module, attr))
    desks = transport.Desks(tmp_path, 'Owner', 'Hélène')
    adapter = Continuity(agent, desks, cfg, lambda *_: None)
    adapter.install()
    room = rooms.create(tmp_path, 'Origin')['peer_id']
    desk = desks.get(room)
    origin = 'note:20261226T101102000001Z__to__' + room
    desk.archive('Original input', outgoing=False, source_id=origin)
    channel = agent.ChannelContext(owner=True, known=True, addressed=True, is_dm=True, chat_id=room)
    with adapter.owner_note(room, origin):
        ctx = agent._create_durable_run(ctx=channel, kind='chat_turn', goal='Offline', conversation='Fixture')
    manager.transition(ctx.run_id, 'done', expected='running')

    def prepare(slot='', *, notice=False):
        row = cases.execute(ctx, 'accept', goal='Check', slot=slot, next_move='Read',
                            report_required=True, wait_for='manual')
        args = dict(reason='Need input', wait_for='message') if notice else dict(evidence='Checked')
        return cases.execute(ctx, 'defer' if notice else 'finish', work_id=row['id'],
                             revision=row['revision'], report_text=TEXT, **args)

    def answer():
        ingress = 'note:20261226T101102000002Z__to__' + room
        case_dispatch.observe(adapter, room, ingress, 'Here it is', [])
        return ingress

    return SimpleNamespace(adapter=adapter, desk=desk, cfg=cfg, room=room, ctx=ctx,
        answer=answer, prepare=prepare, tick=lambda: case_delivery.tick(adapter),
        archive=rooms.archive_path(tmp_path, room),
        outgoing=lambda: [r for r in desk.rows() if r['outgoing']])


def card(row):
    return store.card(row['id'], include_body=False)


def chat(window, number):
    ingress = f'note:20261226T101102{number:06d}Z__to__' + window.room
    channel = agent.ChannelContext(owner=True, known=True, addressed=True, is_dm=True, chat_id=window.room)
    with window.adapter.owner_note(window.room, ingress):
        return agent._create_durable_run(ctx=channel, kind='chat_turn', goal='Offline', conversation='Fixture')


def private_return(row):
    rid, wid = run_context.new_run_id(), row['id']

    def reserve(current):
        current['status'] = 'running'
        current['continuity']['claim'] = dict(run_id=rid, revision=current['revision'] + 1)

    cases.update(wid, reserve)
    channel = agent.ChannelContext(principal_id='praxis:self', is_dm=True, known=True, _scope_override='owner')
    ctx = agent._create_durable_run(ctx=channel, kind='task_window', goal='case:' + wid,
                                    run_id=rid, work_id=wid, conversation='Report')
    store.attach_run(wid, rid)
    return ctx


@pytest.mark.parametrize('notice', [False, True])
@pytest.mark.parametrize('issuer', ['source', 'return'])
def test_cancel_before_close_withdraws_only_draft_and_allows_new_authorized_report(window, notice, issuer):
    manager = agent._runs()
    origin = chat(window, 2) if issuer == 'source' else window.ctx
    row = cases.execute(origin, 'accept', goal='Check', next_move='Read', report_required=True)
    ctx = private_return(row) if issuer == 'return' else origin
    args = dict(reason='Need input', wait_for='message') if notice else dict(evidence='Checked')
    draft = cases.execute(ctx, 'defer' if notice else 'finish', work_id=row['id'],
                          revision=card(row)['revision'], report_text=TEXT, **args)
    manager.request_cancel(ctx.run_id, actor='owner')
    if notice and issuer == 'return':
        window.answer()  # a late answer must not turn cancellation into another activation
    assert window.tick() == 0 and not window.outgoing()
    blocked = card(row)
    c = blocked['continuity']
    assert blocked['status'] == 'blocked' and blocked['blocker'] == 'case_run_cancelled'
    assert not c['report'] and c['report_required'] and not c.get('notices')
    old, = c['withdrawn_reports'].values()
    assert old == dict(draft['continuity']['report'], state='withdrawn', cancelled_run=ctx.run_id)
    fresh = chat(window, 3)
    cases.execute(fresh, 'revise', work_id=row['id'], revision=blocked['revision'], wait_for='ready')
    manager.transition(fresh.run_id, 'done')
    ctx = private_return(row)
    cases.execute(ctx, 'finish', work_id=row['id'], revision=card(row)['revision'],
                  evidence='Checked again', report_text='New report')
    manager.request_pause(ctx.run_id, actor='owner')
    paused = card(row)
    assert window.tick() == 0 and not window.outgoing() and card(row) == paused
    manager.resume(ctx.run_id, actor='owner')
    assert window.tick() == 0 and not window.outgoing()
    manager.transition(ctx.run_id, 'done')
    assert window.tick() == 1 and window.tick() == 0
    assert [item['text'] for item in window.outgoing()] == ['New report']
    assert card(row)['continuity']['report']['receipt']['chat_id'] == window.room


def test_literal_notice_does_not_buy_a_final_receipt(window):
    row = window.prepare(notice=True)
    assert window.tick() == 1
    current = card(row)
    c = current['continuity']
    assert current['status'] == 'waiting' and c['report_required'] and not c['report']
    notice, = c['notices'].values()
    assert notice['state'] == 'accepted' and notice['notice_revision'] == row['revision']
    assert notice['receipt']['message_id'] == window.outgoing()[0]['message_id']
    cases.execute(window.ctx, 'finish', work_id=row['id'], revision=current['revision'],
                  evidence='Checked again', report_text=TEXT)
    assert window.tick() == 1 and window.tick() == 0
    current = card(row)
    first, last = window.outgoing()
    assert first['text'] == last['text'] == TEXT and first['delivery_key'] != last['delivery_key']
    assert current['status'] == 'done' and current['continuity']['report']['state'] == 'accepted'
    assert current['continuity']['report']['receipt'] == dict(message_id=last['message_id'],
        delivery_key=last['delivery_key'], chat_id=window.room)
    assert not window.adapter.desks.default.rows()


def test_new_input_and_withdrawal_win_before_admission(window):
    notice = window.prepare('notice', notice=True)
    final = window.prepare('final')
    cases.execute(window.ctx, 'cancel', work_id=final['id'], revision=final['revision'])
    ingress = window.answer()
    assert window.tick() == 0 and not window.outgoing()
    current = card(notice)
    old, = current['continuity']['notices'].values()
    assert current['status'] == 'waiting' and old['state'] == 'not_sent'
    assert old['input_ingress_id'] == current['continuity']['event']['ingress_id'] == ingress
    assert card(final)['continuity']['report']['state'] == 'withdrawn'


@pytest.mark.parametrize('notice', [True, False])
def test_restart_after_fsync_late_answer_cannot_erase_receipt(window, monkeypatch, notice):
    row = window.prepare(notice=notice)
    with monkeypatch.context() as m:
        def crash(*args):
            raise OSError('interrupted after append')
        m.setattr(transport, '_registry', crash)
        assert window.tick() == 0
    unknown = card(row)
    assert unknown['continuity']['report']['state'] == 'unknown'
    with pytest.raises(ValueError):
        cases.execute(window.ctx, 'cancel', work_id=row['id'], revision=unknown['revision'])
    window.answer()
    window.adapter.desks = transport.Desks(store.BASE, 'Owner', 'Hélène')
    assert window.tick() == 1 and window.tick() == 0
    current = card(row)
    c = current['continuity']
    report = next(iter(c['notices'].values())) if notice else c['report']
    assert current['status'] == ('waiting' if notice else 'done')
    assert report['state'] == 'accepted' and len(window.outgoing()) == 1
    assert report['receipt']['message_id'] == window.outgoing()[0]['message_id']


def test_restart_after_marker_before_append_recovers_if_archive_unchanged(window, monkeypatch):
    row = window.prepare()
    save = cases.update

    def crash_after_save(*args):
        save(*args)
        raise OSError('interrupted before append')

    with monkeypatch.context() as m:
        m.setattr(cases, 'update', crash_after_save)
        assert window.tick() == 0
    assert not window.outgoing() and card(row)['continuity']['report']['state'] == 'unknown'
    assert window.tick() == 1 and len(window.outgoing()) == 1
    assert card(row)['status'] == 'done'


@pytest.mark.parametrize('edit', ['wrong_id', 'wrong_room', 'wrong_text', 'missing', 'duplicate'])
def test_damaged_or_missing_receipt_is_not_retried_and_does_not_starve_neighbor(window, monkeypatch, edit):
    bad = window.prepare()
    with monkeypatch.context() as m:
        def crash(*args):
            raise OSError('interrupted')
        m.setattr(transport, '_registry', crash)
        assert window.tick() == 0
    incoming, outgoing = window.desk.rows()
    rows = [incoming, outgoing]
    if edit == 'wrong_id':
        outgoing['message_id'] = 'helene-' + '5' * 24
    elif edit == 'wrong_room':
        outgoing['source_audience']['chat'] = 'window'
    elif edit == 'wrong_text':
        outgoing['text'] += ' changed'
    elif edit == 'missing':
        rows.pop()
    else:
        rows.append(outgoing)
    window.archive.write_text(''.join(json.dumps(item) + '\n' for item in rows), encoding='utf-8')
    good = window.prepare('independent')
    assert window.tick() == 1 and window.tick() == 0
    assert card(bad)['continuity']['report']['state'] == 'unknown'
    assert card(good)['status'] == 'done' and len(window.outgoing()) == len(rows)


@pytest.mark.parametrize('action', ['pause', 'stop', 'freeze', 'input', 'owner'])
def test_last_check_after_persisting_the_attempt(window, monkeypatch, action):
    row = window.prepare()
    save = cases.update
    inbox = store.BASE / 'memory/.control/desk_inbox'
    path = inbox / ('20261226T111100000000Z__to__' + window.room + '.md')
    original = window.cfg.read_bytes()
    stopped = []
    monkeypatch.setattr(owner_stop, 'stopped', lambda: bool(stopped))

    def change_control(*args):
        new = save(*args)
        if new['continuity']['report']['state'] == 'unknown':
            if action == 'pause':
                owner_stop.pause()
            elif action == 'stop':
                stopped.append(True)
            elif action == 'input':
                inbox.mkdir(parents=True, exist_ok=True)
                path.touch()
            elif action == 'owner':
                window.cfg.write_text('{"owner":{"name":"Other"}}', encoding='utf-8')
            else:
                state = freeze.state(store.BASE, window.room)
                freeze.state(store.BASE, window.room, dict(state, frozen=True, id='freeze-case-2612'))
        return new

    with monkeypatch.context() as m:
        m.setattr(cases, 'update', change_control)
        assert window.tick() == 0 and not window.outgoing()
    assert card(row)['status'] == 'verifying'
    window.cfg.write_bytes(original)
    stopped.clear()
    path.unlink(missing_ok=True)
    if action == 'pause':
        owner_stop.resume()
    if action == 'freeze':
        state = freeze.state(store.BASE, window.room)
        freeze.state(store.BASE, window.room, dict(state, frozen=False, id='unfreeze-case-2612'))
    assert window.tick() == 1 and len(window.outgoing()) == 1


def test_intervening_append_does_not_authorize_resending_an_uncertain_report(window, monkeypatch):
    row = window.prepare()
    save = cases.update

    def crash_after_marker(*args):
        save(*args)
        raise OSError('simulated crash')

    with monkeypatch.context() as m:
        m.setattr(cases, 'update', crash_after_marker)
        assert window.tick() == 0
    window.desk.archive('New topic', outgoing=False, source_id='next-ingress')
    assert window.tick() == 0 and not window.outgoing()
    assert card(row)['continuity']['report']['state'] == 'unknown'


def test_no_fallback_or_recreation_after_room_deletion(window):
    row = window.prepare()
    rooms.delete(store.BASE, window.room)
    assert window.tick() == 0 and not window.archive.exists()
    assert card(row)['status'] == 'verifying' and not window.adapter.desks.default.rows()


def test_second_runner_cannot_recover_an_active_attempt(window, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    row = window.prepare()
    save = cases.update
    entered, release = Event(), Event()

    def hold(*args):
        current = save(*args)
        if current['continuity']['report']['state'] == 'unknown':
            entered.set()
            assert release.wait(8)
        return current

    monkeypatch.setattr(cases, 'update', hold)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(window.tick)
        try:
            assert entered.wait(8)
            assert window.tick() == 0 and not window.outgoing()
        finally:
            release.set()
        assert first.result() == 1
    assert card(row)['status'] == 'done' and len(window.outgoing()) == 1


def test_answer_between_claim_and_append_releases_the_notice(window, monkeypatch):
    row = window.prepare(notice=True)
    save = cases.update

    def answer_after_commit(*args):
        current = save(*args)
        c = current['continuity']
        if c['report'].get('state') == 'unknown' and not c['event']:
            window.answer()
        return current

    with monkeypatch.context() as m:
        m.setattr(cases, 'update', answer_after_commit)
        assert window.tick() == 0
    assert window.tick() == 0 and not window.outgoing()
    c = card(row)['continuity']
    notice, = c['notices'].values()
    assert notice['state'] == 'not_sent' and notice['input_ingress_id'] == c['event']['ingress_id']


def test_wrong_owner_binding_and_same_key_orphan_do_not_grant_delivery(window):
    row = window.prepare()
    key = case_delivery._key(row)
    window.desk.deliver_once(TEXT, key=key)
    assert window.tick() == 0 and len(window.outgoing()) == 1
    assert card(row)['continuity']['report']['state'] == 'ready'
    other = window.prepare('other')
    window.cfg.write_text('{"owner":{"name":"Rebound"}}', encoding='utf-8')
    assert window.tick() == 0 and len(window.outgoing()) == 1
    assert card(other)['continuity']['report']['state'] == 'ready'


def test_config_move_during_acceptance_requires_original_owner_and_does_not_resend(window,monkeypatch,tmp_path):
    row = window.prepare()
    saved = window.desk.deliver_once
    moved = tmp_path / 'moved' / 'helene.json'
    moved.parent.mkdir()
    moved.write_bytes(window.cfg.read_bytes())

    def after_append(*args, **kwargs):
        mid = saved(*args, **kwargs)
        window.adapter.config_path = moved
        return mid

    with monkeypatch.context() as m:
        m.setattr(window.desk, 'deliver_once', after_append)
        assert window.tick() == 0
    assert window.tick() == 0 and len(window.outgoing()) == 1
    assert card(row)['continuity']['report']['state'] == 'unknown'
    window.adapter.config_path = window.cfg
    assert window.tick() == 1 and len(window.outgoing()) == 1
    assert card(row)['status'] == 'done'


def test_report_text_validation_preserves_authored_payload():
    work_delivery.validate_text('🐍' * 1900)
    for invalid in (1, None, '', '\t', 'bad\0text', '\ud888', '🐍' * 1901, 'sk-' + 'Z' * 24):
        with pytest.raises(ValueError, match='invalid_report_text'):
            work_delivery.validate_text(invalid)
