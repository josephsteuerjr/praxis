"""Offline desk dispatch: actual adapter, card CAS, run manifests and WAL."""
from dataclasses import replace
from types import SimpleNamespace
import time

import pytest

import agent
from localharness import desk_dispatch as dispatch
from localharness.continuity import Continuity
import owner_stop
import run_context
import run_manager
import work_desk as desk
import work_store


@pytest.fixture
def home(tmp_path, monkeypatch):
    config = tmp_path / 'fixture.json'
    config.write_text('{"lang":"en","agent":{"frame_language":"fr"}}', encoding='utf-8')
    for name, value in [('HELENE_CONFIG', config), ('PRAXIS_BASE', tmp_path), ('PRAXIS_CONTINUITY', '1')]:
        monkeypatch.setenv(name, str(value))
    for target, name, value in (
        (agent, 'BASE', tmp_path), (agent, '_RUN_MANAGER', run_manager.RunManager(tmp_path)),
        (owner_stop, '_tree', tmp_path), (owner_stop, 'stopped', lambda: False),
        (agent.turns, 'PATH', tmp_path / 'memory/turns.jsonl'),
        (agent.turns, 'ARCHIVE_DIR', tmp_path / 'memory/self'), (work_store, 'BASE', tmp_path),
        (agent.llm, 'configured', lambda: True), (agent, '_mailbox_evidence', lambda: ''),
        (agent, '_mailbox_frame_block', lambda: ''),
    ):
        monkeypatch.setattr(target, name, value)
    monkeypatch.setattr(agent, '_helene_continuity', None, raising=False)
    original = [(target, name, getattr(target, name)) for target, name in (
        (agent, '_create_durable_run'), (agent, 'resume_durable_run'), (agent, '_helene_continuity'),
        (agent.run_snapshot, 'write'), (agent._AgentResumeRuntime, '_validate_current_authority'))]
    fixture = SimpleNamespace(turns=[], ready=True, decide=True, tree=tmp_path)

    def restart():
        for target, name, value in original:
            monkeypatch.setattr(target, name, value)
        fixture.manager = run_manager.RunManager(tmp_path)
        monkeypatch.setattr(agent, '_RUN_MANAGER', fixture.manager)
        fixture.local = Continuity(agent, SimpleNamespace(tree=tmp_path), config, lambda *_: None)
        fixture.local.install()
        fixture.local.desk_ready = lambda: fixture.ready

    def voice(*args, **kwargs):
        ctx = run_context.current_run(required=True)
        fixture.turns.append(ctx)
        if fixture.decide:
            change(ctx, ctx.work_id, 'finish', evidence='checked')
        return ''

    monkeypatch.setattr(agent, '_voice', voice)
    fixture.restart = restart
    restart()
    return fixture


def window(wid='', rid=''):
    channel = agent.ChannelContext(principal_id='praxis:self', is_dm=True, known=True, _scope_override='owner')
    return agent._create_durable_run(ctx=channel, kind='task_window', goal='case:' + wid if wid else 'Hour',
                                     conversation='fixture', run_id=rid, work_id=wid,
                                     hourly_pulse_id='' if wid else 'pulse_0123456789ab')


def leave(home, ctx=None, mode='ready', **kwargs):
    origin = ctx or window()
    row = desk.invoke(origin, 'leave', label='private selection', wait_for=mode, **kwargs)
    if not ctx:
        home.manager.transition(origin.run_id, 'done')
    return row['id']


def change(ctx, wid, action, **kwargs):
    return desk.invoke(ctx, action, work_id=wid, revision=desk.card(wid)['revision'], **kwargs)


def claim(wid):
    rid = run_context.new_run_id()
    desk.claim(wid, desk.card(wid)['revision'], rid, time.time())
    return rid


def opened(wid):
    ctx = window(wid, claim(wid))
    desk.opened(wid, ctx.run_id)
    return ctx


def test_no_decision_never_implies_finish_or_replay(home):
    wid = leave(home)
    home.decide = False
    assert dispatch.tick(home.local)
    ctx, = home.turns
    assert ctx.goal == 'case:' + wid and ctx.work_id == wid and desk.private(ctx)
    assert home.manager.manifest(ctx.run_id)['status'] == 'done'
    assert desk.card(wid)['blocker'] == 'desk_without_decision'
    for _ in range(2):
        home.restart()
        assert not dispatch.tick(home.local)
    assert home.turns == [ctx]


def test_manual_future_and_changed_deadline_before_claim(home, monkeypatch):
    leave(home, mode='manual')
    wid = leave(home, mode='time', when='2100-01-01T00:00:00Z')
    assert not dispatch.tick(home.local)
    edit = window()
    change(edit, wid, 'defer', wait_for='time', when='2001-01-01T00:00:00Z')
    home.manager.transition(edit.run_id, 'done')
    original = desk.claim

    def race(*args):
        later = window()
        change(later, wid, 'defer', wait_for='manual')
        home.manager.transition(later.run_id, 'done')
        return original(*args)

    with monkeypatch.context() as patch:
        patch.setattr(desk, 'claim', race)
        assert not dispatch.tick(home.local)
    assert not desk.card(wid)['run_ids'] and not dispatch.tick(home.local)
    later = window()
    change(later, wid, 'revise', wait_for='ready')
    home.manager.transition(later.run_id, 'done')
    assert dispatch.tick(home.local) and not dispatch.tick(home.local)
    assert [ctx.work_id for ctx in home.turns] == [wid] and desk.card(wid)['status'] == 'done'


@pytest.mark.parametrize('issuer', ['hour', 'return'])
def test_replaced_wait_does_not_release_paused_issuer(home, issuer):
    if issuer == 'hour':
        ctx = window()
        wid = leave(home, ctx)
    else:
        wid = leave(home)
        ctx = opened(wid)
        change(ctx, wid, 'defer', wait_for='ready')
    home.manager.request_pause(ctx.run_id, actor='owner')
    for action, kwargs in [('defer', dict(wait_for='ready')), ('revise', dict(label='new'))]:
        later = window()
        change(later, wid, action, **kwargs)
        home.manager.transition(later.run_id, 'done')
    home.restart()
    assert not dispatch.tick(home.local)
    if issuer == 'return':
        dispatch.verify_resume(home.local, ctx)  # may still finish, but not re-decide
        with pytest.raises(ValueError):
            change(ctx, wid, 'cancel')
    home.manager.resume(ctx.run_id, actor='owner')
    assert not dispatch.tick(home.local)
    home.manager.transition(ctx.run_id, 'done')
    assert dispatch.tick(home.local) and not dispatch.tick(home.local)
    assert [run.work_id for run in home.turns] == [wid]
    assert desk.card(wid)['status'] == 'done'


def test_rename_cannot_revive_a_cancelled_deadline(home):
    ctx = window()
    wid = leave(home, ctx)
    home.manager.request_cancel(ctx.run_id, actor='owner')
    editor = window()
    change(editor, wid, 'revise', label='new')
    home.manager.transition(editor.run_id, 'done')
    assert not dispatch.tick(home.local)
    assert desk.card(wid)['blocker'] == 'desk_run_cancelled'
    new = window()
    change(new, wid, 'defer', wait_for='ready')
    home.manager.transition(new.run_id, 'done')
    assert dispatch.tick(home.local) and len(home.turns) == 1


@pytest.mark.parametrize('status', ['paused', 'in_doubt', 'blocked', 'failed', 'cancelled'])
def test_uncertain_or_stopped_claim_never_restarts_or_starves_another(home, status):
    wid = leave(home)
    ctx = opened(wid)
    home.manager.append_event(ctx.run_id, 'model_started')
    home.manager.transition(ctx.run_id, status)
    if status == 'in_doubt':
        home.manager.request_cancel(ctx.run_id, actor='owner')
    for _ in range(2):
        home.restart()
        assert not dispatch.tick(home.local)
    assert home.manager.manifest(ctx.run_id)['status'] == status
    row = desk.card(wid)
    if status in run_manager.TERMINAL_STATUSES:
        assert row['status'] == 'blocked'
    else:
        assert row['continuity']['claim']['run_id'] == ctx.run_id
    other = leave(home)
    assert dispatch.tick(home.local) and not dispatch.tick(home.local)
    assert [r.work_id for r in home.turns] == [other]


@pytest.mark.parametrize('stage', ['absent', 'partial', 'interrupted', 'lost_after_open', 'started'])
def test_crash_recovery_requires_positive_pre_voice_proof(home, stage):
    wid = leave(home)
    rid = claim(wid)
    if stage == 'partial':
        (home.manager.root / '2026-12' / rid).mkdir(parents=True)
    elif stage != 'absent':
        window(wid, rid)
        if stage == 'lost_after_open':
            desk.opened(wid, rid)
            home.manager.path(rid).rename(home.tree / 'moved')
        if stage == 'started':
            home.manager.append_event(rid, 'model_started')
            home.manager.transition(rid, 'failed')
    home.restart()
    retry = stage in ('absent', 'interrupted')
    assert dispatch.tick(home.local) is retry
    home.restart()
    assert not dispatch.tick(home.local)
    assert len(home.turns) == int(retry)
    if retry:
        assert home.turns[0].run_id != rid and desk.card(wid)['status'] == 'done'
    if stage == 'interrupted':
        assert home.manager.manifest(rid)['status'] == 'failed'
        assert desk.card(wid)['run_ids'] == [rid, home.turns[0].run_id]


def test_stop_pause_admission_and_lock_do_not_consume_the_return(home, monkeypatch):
    wid = leave(home)
    home.ready = False
    assert not dispatch.tick(home.local)
    home.ready = True
    with monkeypatch.context() as patch:
        patch.setattr(owner_stop, 'stopped', lambda: True)
        assert not dispatch.tick(home.local)
    owner_stop.pause()
    assert not dispatch.tick(home.local)
    owner_stop.resume()
    with (desk._root() / '.dispatch').open('a+b') as guard:
        assert run_manager._try_advisory_lock(guard.fileno())
        assert not dispatch.tick(home.local)
    assert desk.card(wid)['revision'] == 1
    home.local.activity = lambda *_: owner_stop.pause()
    assert not dispatch.tick(home.local) and not home.turns
    owner_stop.resume()
    home.restart()
    assert dispatch.tick(home.local) and not dispatch.tick(home.local)
    assert [ctx.work_id for ctx in home.turns] == [wid]


def test_paused_while_disabled_does_not_accrue_idle_attempts(home):
    wid = leave(home)
    ctx = opened(wid)
    rid = ctx.run_id
    home.manager.append_event(rid, 'model_started')
    before = home.manager.transition(rid, 'paused')
    home.ready = False
    for _ in range(2):
        home.restart()
        assert agent.resume_durable_run(rid)['reason'] == 'desk_hold'
        assert not agent.resume_durable_runs(limit=1)
        assert not dispatch.tick(home.local)
        assert home.manager.manifest(rid) == before
    # An input can arrive between selection and the second admission check.
    from unittest.mock import patch
    with patch.object(home.local, 'desk_ready', side_effect=[True, False]):
        reports = agent.resume_durable_runs(limit=1)
        assert len(reports) == 1 and reports[0]['reason'] == 'desk_hold'
        assert home.manager.manifest(rid) == before
    home.ready = True
    dispatch.verify_resume(home.local, ctx)
    home.manager.resume(rid, actor='owner')
    change(ctx, wid, 'finish', evidence='checked')
    home.manager.transition(rid, 'done')
    assert not dispatch.tick(home.local) and not home.turns


def test_guard_closed_claim_is_reversible(home):
    wid = leave(home)
    ctx = opened(wid)
    rid = ctx.run_id
    paused = home.manager.transition(rid, 'paused')
    warned = home.manager.mark_resume_stale(rid, expected_revision=paused['revision'],
                                             progress=[1], previous_status='paused')
    closed = home.manager.close_resume_stale(rid, expected_revision=warned['revision'], progress=[1])
    assert closed['status'] == 'cancelled'
    home.restart()
    assert not dispatch.tick(home.local)
    home.manager.authorize_resume(rid, actor='owner')
    dispatch.verify_resume(home.local, ctx)
    assert not dispatch.tick(home.local) and not home.turns


def test_resume_has_no_authority_before_open_or_after_supersession(home):
    wid = leave(home)
    ctx = window(wid, claim(wid))
    with pytest.raises(ValueError):
        dispatch.verify_resume(home.local, ctx)
    desk.opened(wid, ctx.run_id)
    for foreign in (replace(ctx, goal='wrong'), replace(ctx, origin_chat_id='window'),
                    replace(ctx, run_id=run_context.new_run_id())):
        with pytest.raises(ValueError):
            dispatch.verify_resume(home.local, foreign)
    owner_stop.pause()
    with pytest.raises(ValueError):
        dispatch.verify_resume(home.local, ctx)
    owner_stop.resume()
    dispatch.verify_resume(home.local, ctx)
    change(ctx, wid, 'defer', wait_for='ready')
    home.ready = False  # owner note arrives while closing an already admitted turn
    dispatch.verify_resume(home.local, ctx)
    home.manager.transition(ctx.run_id, 'done')
    assert not dispatch.tick(home.local)
    home.ready = True
    assert dispatch.tick(home.local)
    with pytest.raises(ValueError):
        dispatch.verify_resume(home.local, ctx)


def test_continue_selects_chat_not_private_failure(home, monkeypatch):
    manager = home.manager
    monkeypatch.setattr(manager, 'list_runs', lambda **kw: [{'run_id': i} for i in ('desk', 'hour', 'chat')])
    contexts = {'desk': {'work_id': 'case-desk-' + 'a'*32}, 'hour': {'hourly_pulse_id': 'p'},
                'chat': {'delivery_chat_id': 'window'}}
    monkeypatch.setattr(manager, 'manifest', lambda rid: {'context': contexts[rid]})
    monkeypatch.setattr(agent, '_desk_history', lambda rid: rid == 'hour')
    monkeypatch.setattr(manager, 'iter_events', lambda *a, **kw: iter([{
        'kind': 'status_changed', 'to_status': 'failed', 'details': {'failure_kind': 'road_wait_exhausted'}}]))
    assert agent.latest_continuable_failed_run(chat_id='window') == 'chat'
