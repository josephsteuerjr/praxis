"""Local return tests: real runner adapter, durable starts, WAL and card writes; offline voice."""
import hashlib
import json
from types import SimpleNamespace

import pytest

import agent
from deskd import freeze, rooms
from localharness import case_dispatch as dispatch
from localharness.continuity import Continuity
import owner_stop
import run_context
import run_manager
import work_cases as cases
import work_store as store


FIRST = 'note:20261226T110000000001Z'
SECOND = 'note:20261226T110000000002Z'
THIRD = 'note:20261226T110000000003Z'


@pytest.fixture
def desk(tmp_path, monkeypatch):
    config = tmp_path / 'fixture.json'
    config.write_text('{"lang":"en"}', encoding='utf-8')
    monkeypatch.setenv('HELENE_CONFIG', str(config))
    monkeypatch.setenv('PRAXIS_BASE', str(tmp_path))
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    manager = run_manager.RunManager(tmp_path)
    for target, name, value in (
        (agent, 'BASE', tmp_path), (agent, '_RUN_MANAGER', manager), (owner_stop, '_tree', tmp_path),
        (agent.turns, 'PATH', tmp_path / 'memory/turns.jsonl'),
        (agent.turns, 'ARCHIVE_DIR', tmp_path / 'memory/self'), (store, 'BASE', tmp_path),
        (owner_stop, 'stopped', lambda: False), (agent.llm, 'configured', lambda: True),
        (agent, '_mailbox_evidence', lambda: ''), (agent, '_mailbox_frame_block', lambda: ''),
    ):
        monkeypatch.setattr(target, name, value)
    for target, name in ((agent, '_create_durable_run'), (agent, 'resume_durable_run'),
                         (agent.run_snapshot, 'write'), (agent._AgentResumeRuntime, '_validate_current_authority')):
        monkeypatch.setattr(target, name, getattr(target, name))
    monkeypatch.setattr(agent, '_helene_continuity', None, raising=False)
    local = Continuity(agent, SimpleNamespace(tree=tmp_path), config, lambda *_: None)
    local.install()
    fixture = SimpleNamespace(local=local, manager=manager, tree=tmp_path, turns=[], decide=True)

    def voice(*args, **kwargs):
        ctx = run_context.current_run(required=True)
        facts = json.loads(kwargs['extra_evidence'].split('\n')[-1])
        fixture.turns.append((ctx, facts))
        if fixture.decide:
            cases.execute(ctx, 'finish', work_id=ctx.work_id, revision=facts['revision'], evidence='seen')
        return ''

    monkeypatch.setattr(agent, '_voice', voice)
    return fixture


def source(desk, room='window', ingress=FIRST):
    with desk.local.owner_note(room, ingress + ('' if room == 'window' else '__to__' + room)):
        channel = agent.ChannelContext(owner=True, known=True, is_dm=True, chat_id=room, addressed=True)
        return agent._create_durable_run(ctx=channel, kind='chat_turn', goal='Inspect', conversation='Fixture')


def accept(desk, ctx=None, mode='ready', **kwargs):
    source_ctx = ctx or source(desk)
    row = cases.execute(source_ctx, 'accept', goal='код: not a coding order', next_move='Read it',
                        wait_for=mode, report_required=False, **kwargs)
    if ctx is None:
        desk.manager.transition(source_ctx.run_id, 'done')
    return row['id']


def test_wait_for_this_source_single_return_and_own_decision(desk):
    ctx = source(desk)
    first, second = (accept(desk, ctx, slot=slot) for slot in ('a', 'b'))
    assert not dispatch.tick(desk.local)
    desk.manager.transition(ctx.run_id, 'done')
    assert dispatch.tick(desk.local)
    assert len(desk.turns) == 1
    run, frame = desk.turns[0]
    assert run.work_id == frame['work_id'] and not run.work_alarm_id
    assert run.goal == 'case:' + run.work_id and run.kind == 'task_window'
    assert frame['revision'] == 3 and frame['source']['run_id'] == ctx.run_id
    assert store.card(run.work_id)['status'] == 'done'
    dispatch.verify_resume(desk.local, run)  # a decision does not prohibit end_turn
    assert dispatch.tick(desk.local)
    assert {t.work_id for t, _ in desk.turns} == {first, second}
    assert not dispatch.tick(desk.local)


def test_ordinary_end_is_not_finish_and_no_replay(desk):
    desk.decide = False
    wid = accept(desk)
    assert dispatch.tick(desk.local)
    assert not dispatch.tick(desk.local)
    assert len(desk.turns) == 1
    assert store.card(wid)['blocker'] == 'case_without_decision'


def test_unclaimed_and_processed_input_stop_pause_freeze_and_changed_owner(desk, monkeypatch):
    wid = accept(desk)
    folder = desk.tree / 'memory/.control/desk_inbox'
    (folder / 'processed').mkdir(parents=True)
    note = folder / (SECOND[5:] + '.md')
    note.write_text('wait')
    assert not dispatch.tick(desk.local)
    note = note.rename(folder / 'processed' / note.name)
    assert not dispatch.tick(desk.local)
    note.with_suffix('.md.done').touch()
    with monkeypatch.context() as patch:
        patch.setattr(owner_stop, 'stopped', lambda: True)
        assert not dispatch.tick(desk.local)
    owner_stop.pause()
    assert not dispatch.tick(desk.local)
    owner_stop.resume()
    key = freeze.state(desk.tree, 'window')['key']
    assert freeze.state(desk.tree, 'window', dict(key=key, rev=0, id='pausefixture', frozen=True))['ok']
    assert not dispatch.tick(desk.local)
    assert freeze.state(desk.tree, 'window', dict(key=key, rev=1, id='resumefixture', frozen=False))['ok']
    old = desk.local.config_path.read_bytes()
    desk.local.config_path.write_text('{"owner":{"name":"different"}}')
    assert not dispatch.tick(desk.local)
    desk.local.config_path.write_bytes(old)
    assert store.card(wid)['revision'] == 1
    unrelated = source(desk, ingress=THIRD)
    desk.manager.transition(unrelated.run_id, 'paused')
    assert dispatch.tick(desk.local)


def test_exact_room_first_message_and_cursor(desk):
    room = rooms.create(desk.tree, 'Two')['peer_id']
    ctx = source(desk, room)
    wid = accept(desk, ctx, 'message')
    desk.manager.transition(ctx.run_id, 'done')
    suffix = '__to__' + room
    for target, note in [('window', SECOND), (room, FIRST + suffix), (room, SECOND), (room, 'alarm:1')]:
        dispatch.observe(desk.local, target, note, 'not here', [])
    assert not dispatch.tick(desk.local)
    for note in (SECOND, SECOND, THIRD):
        dispatch.observe(desk.local, room, note + suffix, note, [])
    assert dispatch.tick(desk.local)
    ctx, frame = desk.turns[0]
    assert ctx.work_id == wid and frame['revision'] == 4 and frame['event']['text'] == SECOND
    assert frame['event']['ingress_id'] == SECOND + suffix


def file_input(desk):
    rel = 'memory/.control/desk_inbox/attachments/' + SECOND[5:] + '/table.csv'
    src = desk.tree / rel
    src.parent.mkdir(parents=True)
    data = b'office,count\nStockholm,72'
    src.write_bytes(data)
    doc = dict(path=rel, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    dispatch.observe(desk.local, 'window', SECOND, 'Read it.', [doc])
    return src, doc


def test_document_requires_admitted_bytes_and_private_fs_read_path(desk, monkeypatch):
    import fence
    import workshop
    monkeypatch.setattr(workshop, 'BASE', desk.tree)
    wid = accept(desk, mode='document')
    dispatch.observe(desk.local, 'window', SECOND, 'table.csv', [])
    assert not dispatch.tick(desk.local)
    src, doc = file_input(desk)
    row = store.card(wid)
    snapshot = dispatch.render(row)
    assert not (store._dir(wid) / 'files').exists()
    assert row['continuity']['event']['documents'] == [doc]
    assert dispatch.tick(desk.local)
    event = desk.turns[0][1]['event']
    path = event['documents'][0]['path']
    assert event['document_reader'] == 'fs_read' and event['documents'][0]['expected_sha256'] == doc['sha256']
    assert path in snapshot and (desk.tree / path).read_bytes() == src.read_bytes()
    denied = fence.secret_paths(desk.tree.parent, desk.tree)
    assert fence._inside(doc['path'], denied, desk.tree)
    assert not fence._inside(path, denied, desk.tree) and fence._inside(path, [desk.tree], desk.tree)
    assert 'Stockholm,72' in str(agent.tool_fs_read(path, expected_sha256=doc['sha256']))


def test_pause_after_attachment_keeps_material_without_a_second_wake(desk):
    wid = accept(desk, mode='document')
    src, doc = file_input(desk)
    pause = source(desk, ingress=SECOND)
    row = cases.execute(pause, 'defer', work_id=wid, revision=2, wait_for='manual')
    desk.manager.transition(pause.run_id, 'done')
    assert row['continuity']['material']['documents'] == [doc] and not row['continuity']['event']
    assert not dispatch.tick(desk.local)
    resume = source(desk, ingress=THIRD)
    cases.execute(resume, 'revise', work_id=wid, revision=row['revision'], wait_for='ready')
    desk.manager.transition(resume.run_id, 'done')
    assert dispatch.tick(desk.local) and not dispatch.tick(desk.local)
    frame = desk.turns[0][1]
    assert not frame['event'] and frame['material']['ingress_id'] == SECOND
    supplied, = frame['material']['documents']
    assert supplied['expected_sha256'] == doc['sha256']
    assert (desk.tree / supplied['path']).read_bytes() == src.read_bytes()


def test_acceptance_owns_wake_not_outbound_wording(desk, monkeypatch):
    origin = source(desk)
    accept(desk, origin, mode='manual')
    reminders = []
    monkeypatch.setattr(agent.turns, 'update_delivery', lambda *a, **kw: {'kind': 'chat'})
    monkeypatch.setattr(agent.notes, 'append', lambda *a: None)
    monkeypatch.setattr(agent.promises, 'note_outbound', lambda *a, **kw: reminders.append(a))
    for run in (origin, source(desk, ingress=SECOND)):
        agent.project_delivery_outcome(run.run_id, agent._DELIVERY_SPOKEN, text='I will reply', chat_id='window')
        assert len(reminders) == int(run is not origin)


def test_changed_document_never_reaches_voice(desk):
    wid = accept(desk, mode='document')
    src, _ = file_input(desk)
    src.write_bytes(src.read_bytes().replace(b'72', b'73'))
    assert not dispatch.tick(desk.local)
    assert store.card(wid)['blocker'] == 'case_document_changed'
    assert not desk.turns


def test_deadline_and_input_are_distinct(desk):
    for slot, rule in [('a', 'both'), ('b', 'either')]:
        accept(desk, mode='message', time_rule=rule, when='2001-01-01T00:00:00Z', slot=slot)
    assert dispatch.tick(desk.local)
    assert not dispatch.tick(desk.local)
    dispatch.observe(desk.local, 'window', SECOND, 'now', [])
    assert dispatch.tick(desk.local)
    first, second = [facts for _, facts in desk.turns]
    assert first['time_rule'] == 'either' and first['timed_return']['received'] is False
    assert second['time_rule'] == 'both' and second['timed_return']['received'] is True


def interrupted(desk, wid, stage):
    rid = run_context.new_run_id()

    def reserve(row):
        row.update(status='running')
        row['continuity']['claim'] = dict(run_id=rid, revision=row['revision'] + 1)

    cases.update(wid, reserve)
    if stage == 'absent':
        return rid
    channel = agent.ChannelContext(principal_id='praxis:self', is_dm=True, known=True, _scope_override='owner')
    ctx = agent._create_durable_run(ctx=channel, kind='task_window', goal='case:' + wid,
                                    run_id=rid, work_id=wid, conversation='recover')
    if stage != 'unattached':
        store.attach_run(wid, ctx.run_id)
    if stage in ('paused', 'in_doubt'):
        desk.manager.transition(rid, stage)
    if stage == 'possibly_started':
        desk.manager.append_event(rid, 'model_started')
        desk.manager.transition(rid, 'failed')
    return rid


@pytest.mark.parametrize('stage', ['absent', 'unattached', 'attached'])
def test_clean_handoff_recovered_only_before_dispatch(desk, stage):
    wid = accept(desk)
    rid = interrupted(desk, wid, stage)
    assert dispatch.tick(desk.local)
    assert desk.turns[0][0].run_id != rid
    if stage != 'absent':
        assert desk.manager.manifest(rid)['status'] == 'failed'
    assert not dispatch.tick(desk.local)


@pytest.mark.parametrize('stage', ['paused', 'in_doubt', 'possibly_started'])
def test_held_or_uncertain_run_does_not_replay_or_starve_another_card(desk, stage):
    wid = accept(desk)
    rid = interrupted(desk, wid, stage)
    assert not dispatch.tick(desk.local)
    assert not desk.turns
    row = store.card(wid)
    if stage == 'possibly_started':
        assert row['status'] == 'blocked'
    else:
        assert row['continuity']['claim']['run_id'] == rid and desk.manager.manifest(rid)['status'] == stage
    second = accept(desk, slot='other')
    assert dispatch.tick(desk.local)
    assert [ctx.work_id for ctx, _ in desk.turns] == [second]


def test_operator_cancel_is_not_an_orphan_cancel(desk):
    for actor, retry in [('owner', False), ('resume:evidence-free-orphan', True)]:
        wid = accept(desk, slot=actor)
        rid = interrupted(desk, wid, 'attached')
        desk.manager.request_cancel(rid, actor=actor)
        assert dispatch.tick(desk.local) is retry
        assert store.card(wid)['status'] == ('done' if retry else 'blocked')


@pytest.mark.parametrize('mode', ['ready', 'message'])
def test_cancelled_source_visible_even_before_input_and_rearmed_only_by_new_instruction(desk, mode):
    ctx = source(desk)
    wid = accept(desk, ctx, mode=mode)
    desk.manager.request_cancel(ctx.run_id, actor='owner')
    assert not dispatch.tick(desk.local) and not desk.turns
    row = store.card(wid)
    assert row['status'] == 'blocked' and row['blocker'] == 'case_run_cancelled'
    assert not row['run_ids']
    replay = source(desk, ingress=FIRST)
    assert accept(desk, replay, mode=mode) == wid
    with pytest.raises(ValueError, match='stale'):
        cases.execute(replay, 'revise', work_id=wid, revision=row['revision'], wait_for='ready')
    desk.manager.transition(replay.run_id, 'done')
    assert store.card(wid) == row and not dispatch.tick(desk.local)
    dispatch.observe(desk.local, 'window', SECOND, 'No authorization', [])
    assert not dispatch.tick(desk.local) and store.card(wid) == row
    new = source(desk, ingress=THIRD)
    cases.execute(new, 'revise', work_id=wid, revision=row['revision'], wait_for='ready')
    assert not dispatch.tick(desk.local)
    desk.manager.transition(new.run_id, 'done')
    assert dispatch.tick(desk.local) and len(desk.turns) == 1
    assert desk.turns[0][1]['source']['run_id'] == ctx.run_id


@pytest.mark.parametrize('issuer', ['source', 'chat', 'return', 'edit'])
def test_pause_blocks_until_resume_and_completion(desk, issuer):
    ctx = source(desk)
    wid = accept(desk, ctx)
    if issuer != 'source':
        desk.manager.transition(ctx.run_id, 'done')
        if issuer == 'return':
            ctx = desk.manager.context(interrupted(desk, wid, 'attached'))
        else:
            ctx = source(desk, ingress=SECOND)
        decision = dict(action='revise', goal='New title') if issuer == 'edit' else dict(action='defer', wait_for='ready')
        cases.execute(ctx, work_id=wid, revision=store.card(wid)['revision'], **decision)
    desk.manager.request_pause(ctx.run_id, actor='owner')
    before = store.card(wid)
    assert not dispatch.tick(desk.local) and not desk.turns and store.card(wid) == before
    desk.manager.resume(ctx.run_id, actor='owner')
    assert not dispatch.tick(desk.local)
    desk.manager.transition(ctx.run_id, 'done')
    assert dispatch.tick(desk.local) and len(desk.turns) == 1


def test_pending_cancel_is_not_a_terminal_outcome_even_after_rearm(desk):
    ctx = source(desk)
    wid = accept(desk, ctx)
    desk.manager.transition(ctx.run_id, 'in_doubt')
    pending = desk.manager.request_cancel(ctx.run_id, actor='owner')
    assert pending['status'] == 'in_doubt' and pending['control']['action'] == 'cancel'
    assert not dispatch.tick(desk.local) and not desk.turns
    fresh = source(desk, ingress=SECOND)
    cases.execute(fresh, 'revise', work_id=wid, revision=1, wait_for='ready')
    independent = accept(desk, fresh, slot='other')
    desk.manager.transition(fresh.run_id, 'done')
    assert dispatch.tick(desk.local) and [ctx.work_id for ctx, _ in desk.turns] == [independent]
    assert not dispatch.tick(desk.local) and not store.card(wid)['run_ids']


@pytest.mark.parametrize('issuer', ['source', 'chat', 'return'])
def test_rename_before_scan_does_not_erase_cancelled_instruction(desk, issuer):
    ctx = source(desk)
    wid = accept(desk, ctx)
    if issuer != 'source':
        desk.manager.transition(ctx.run_id, 'done')
        ctx = (desk.manager.context(interrupted(desk, wid, 'attached'))
               if issuer == 'return' else source(desk, ingress=SECOND))
        cases.execute(ctx, 'defer', work_id=wid, wait_for='ready', revision=store.card(wid)['revision'])
    desk.manager.request_cancel(ctx.run_id, actor='owner')
    editor = source(desk, ingress=THIRD)
    cases.execute(editor, 'revise', work_id=wid, revision=store.card(wid)['revision'], goal='New title')
    desk.manager.transition(editor.run_id, 'done')
    assert not dispatch.tick(desk.local) and not desk.turns
    assert store.card(wid)['blocker'] == 'case_run_cancelled'
    fresh = source(desk, ingress='note:20261226T110000000004Z')
    cases.execute(fresh, 'defer', work_id=wid, revision=store.card(wid)['revision'], wait_for='ready')
    desk.manager.transition(fresh.run_id, 'done')
    assert dispatch.tick(desk.local) and desk.turns[0][1]['goal'] == 'New title'


def test_cancel_after_defer_without_rename_and_orphan_after_second_defer(desk):
    wid = accept(desk)
    ctx = desk.manager.context(interrupted(desk, wid, 'attached'))
    cases.execute(ctx, 'defer', work_id=wid, revision=3, wait_for='ready')
    desk.manager.request_cancel(ctx.run_id, actor='owner')
    assert not dispatch.tick(desk.local) and not desk.turns
    assert store.card(wid)['status'] == 'blocked'
    fresh = source(desk, ingress=SECOND)
    cases.execute(fresh, 'revise', work_id=wid, revision=store.card(wid)['revision'], wait_for='ready')
    desk.manager.transition(fresh.run_id, 'done')
    prior = desk.manager.context(interrupted(desk, wid, 'attached'))
    cases.execute(prior, 'defer', work_id=wid, revision=store.card(wid)['revision'], wait_for='ready')
    desk.manager.transition(prior.run_id, 'done')
    orphan = interrupted(desk, wid, 'attached')
    desk.manager.request_cancel(orphan, actor='resume:evidence-free-orphan')
    assert dispatch.tick(desk.local) and len(desk.turns) == 1
    assert not dispatch.tick(desk.local)


def test_pause_after_attach_prevents_voice_and_keeps_clean_retry(desk, monkeypatch):
    wid = accept(desk)
    original = store.attach_run

    def pause_after(wid, rid):
        row = original(wid, rid)
        owner_stop.pause()
        return row

    with monkeypatch.context() as patch:
        patch.setattr(store, 'attach_run', pause_after)
        assert not dispatch.tick(desk.local)
    assert not desk.turns
    owner_stop.resume()
    assert dispatch.tick(desk.local)
    assert len(desk.turns) == 1 and len(store.card(wid)['run_ids']) == 2


def test_manual_wait_rearmed_only_by_explicit_decision_after_issuer_finishes(desk):
    wid = accept(desk, mode='manual')
    ctx = source(desk, ingress=SECOND)
    row = cases.execute(ctx, 'revise', work_id=wid, revision=1, goal='New name')
    assert not dispatch.tick(desk.local)
    cases.execute(ctx, 'revise', work_id=wid, revision=row['revision'], wait_for='ready')
    assert not dispatch.tick(desk.local)
    desk.manager.transition(ctx.run_id, 'done')
    assert dispatch.tick(desk.local)
    assert desk.turns[0][1]['goal'] == 'New name'


def test_resume_requires_live_ownership_and_matching_claim(desk):
    wid = accept(desk)
    ctx = desk.manager.context(interrupted(desk, wid, 'paused'))
    dispatch.verify_resume(desk.local, ctx)
    owner_stop.pause()
    with pytest.raises(ValueError):
        dispatch.verify_resume(desk.local, ctx)
    owner_stop.resume()
    desk.local.config_path.write_text('{"owner":{"name":"different"}}')
    with pytest.raises(ValueError):
        dispatch.verify_resume(desk.local, ctx)
