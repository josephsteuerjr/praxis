"""Decision-v1 through the desktop's real case, journal, tool loop and alarms."""
from unittest.mock import patch

import pytest

import agent
import forge
import frame_language as language
import run_context
import run_manager
import tasks
import work_exit
import work_lifecycle as work
import work_loop
import work_store
from t_case_dispatch_2612 import accept, desk, dispatch, source, SECOND
from test_work_continuation_1912 import _tool, _say, _status
from test_work_pump_1612 import pump, ROOT, _publish


VOICE = agent._voice


@pytest.fixture(autouse=True)
def decisions(monkeypatch, tmp_path):
    monkeypatch.setattr(tasks, 'TASKS', tmp_path / 'memory' / 'tasks.json')
    for key, value in dict(CONTINUITY='1', WORK_EXIT='decision-v1', CHAT_REPLY_HAND='on',
                           WORK_CONTINUATIONS='3', WORK_LOOP='off', TOOLS_POINTERS='off').items():
        monkeypatch.setenv('PRAXIS_' + key, value)


def test_ordinary_return_rejects_text_and_early_end(desk, monkeypatch):
    wid = accept(desk)
    frames = []
    def model(*args, messages, **kwargs):
        frames.append(str(messages))
        if len(frames) == 1:
            return _say('Done, without a decision')
        if len(frames) == 2:
            return _tool('end_turn', 'premature', outcome='done')
        if len(frames) == 3:
            return _tool('work', 'decide', action='defer', work_id=wid, revision=3, wait_for='document')
        assert len(frames) == 4
        return _tool('end_turn', 'close', outcome='done')
    monkeypatch.setattr(agent, '_voice', VOICE)
    monkeypatch.setattr(agent.llm, 'chat', model)
    with language.use('fr'):
        assert dispatch.tick(desk.local)
        assert len(frames) == 4 and wid in frames[0] and work_exit.warning() in frames[0]
    row = work_store.card(wid)
    rid, = row['run_ids']
    assert row['status'] == 'waiting' and row['continuity']['wait_for'] == 'document'
    reopened = run_manager.RunManager(desk.tree)
    assert reopened.manifest(rid)['status'] == 'done'
    journal = list(reopened.iter_events(rid, strict=True))
    assert [e['attempt'] for e in journal if e['kind'] == 'work_exit_refused'] == [1, 2]
    assert not any(e['kind'] == 'tool_started' and e['call_id'] == 'premature' for e in journal)
    assert not dispatch.tick(desk.local)


def test_unresolved_case_cannot_land_or_loop_after_exhaustion(desk, monkeypatch):
    wid = accept(desk)
    calls = []
    def model(*a, **kw):
        calls.append(True)
        return _say('Only a note')
    monkeypatch.setattr(agent, '_voice', VOICE)
    monkeypatch.setattr(agent.llm, 'chat', model)
    monkeypatch.setenv('PRAXIS_WORK_CONTINUATIONS', '1')
    assert dispatch.tick(desk.local)
    assert not dispatch.tick(desk.local)
    row = work_store.card(wid)
    rid, = row['run_ids']
    assert desk.manager.manifest(rid)['status'] == 'failed' and len(calls) == 2
    assert row['status'] == 'blocked'
    assert work_exit.exhausted(list(desk.manager.iter_events(rid, strict=True)))


def test_no_obligation_from_agenda_desk_or_another_turn(desk):
    wid = accept(desk)
    unrelated = source(desk, ingress=SECOND)
    assert not work_exit.pending(desk.tree, unrelated, desk.manager)
    assert agent._finish_durable_run(unrelated.run_id, 'done', strict=True)
    assert work_store.card(wid)['status'] == 'ready'
    private = run_context.RunContext.create(kind='task_window', principal_id='praxis:self',
        scope='owner', goal='Private', work_id='case-desk-' + 'a' * 32)
    assert not work_exit.guide(private)
    # A desk entry does not even open the owner's case store or run journal.
    with patch.object(desk.manager, 'iter_events', side_effect=AssertionError), \
            patch.object(work_store, 'card', side_effect=AssertionError):
        assert not work_exit.pending(desk.tree, private, desk.manager)
        assert not work_exit.footer(desk.tree, private, desk.manager, [agent.TASK_CONTROL_TOOL])


def test_legacy_alarm_requires_its_own_word_even_with_work_loop_off(desk, monkeypatch):
    row = work_store.open_card(goal='Inspect', origin='praxis:self')
    alarm = tasks.add('wake', 'Read the file', work_id=row['id'])
    frames = []
    def model(*args, messages, tools, **kwargs):
        frames.append(str(messages[-1]))
        assert any(t.get('name') == 'task_control' for t in tools)
        if len(frames) == 1:
            return _tool('end_turn', 'bypass', outcome='done')
        if len(frames) == 2:
            return _tool('task_control', 'empty', action='wait')
        assert len(frames) == 3
        return _tool('task_control', 'word', action='done', evidence='reviewed')
    monkeypatch.setattr(agent, '_voice', VOICE)
    monkeypatch.setattr(agent.llm, 'chat', model)
    rid = run_context.new_run_id()
    agent.task_window(alarm['goal'], mailbox_index='', work_id=row['id'],
                      assigned_run_id=rid, work_alarm_id=alarm['id'])
    assert len(frames) == 3 and 'task_control' in frames[0]
    saved = work_store.card(row['id'])
    assert saved['status'] == 'done' and saved['decision_run'] == rid
    assert desk.manager.manifest(rid)['status'] == 'done'


def test_unlinked_owner_start_needs_exact_slot_but_proposal_does_not(desk, monkeypatch):
    ctx = source(desk)
    tid = 'code-aabb1122'
    def start(*args, **kw):
        if kw.get('_on_start'):
            kw['_on_start'](tid)
        return 'RAW {未翻译}'
    monkeypatch.setattr(forge, 'start', start)
    with run_context.bind_run(ctx):
        assert agent.tool_start_proposal('Fixture') == 'RAW {未翻译}'
        assert not work_exit.pending(desk.tree, ctx, desk.manager)
        assert agent.tool_coding_session('start', goal='Fixture') == 'RAW {未翻译}'
        accept(desk, ctx, slot='wrong')
        for lang in language.LANGUAGES:
            with language.use(lang):
                refusal = agent.tool_end_turn('done')
                assert tid in refusal and work_exit.warning() in refusal and not work_loop.finished()
        accept(desk, ctx, slot=tid)
        assert not work_exit.pending(desk.tree, ctx, desk.manager)
        agent.tool_end_turn('done')
        assert work_loop.finished()
    assert agent._finish_durable_run(ctx.run_id, 'done', strict=True)


def test_one_shot_claim_is_exact_and_cannot_be_cancelled_under_runner(tmp_path):
    linked = dict(origin=dict(call_key='a', request_sha256='1'), seal='sealed')
    args = ('linked_window', 'linked-window:' + ROOT + ' read', 'in 0m', ROOT)
    alarm = tasks.add(*args, linked=linked)
    assert tasks.add(*args, linked=linked) == alarm
    with pytest.raises(ValueError):
        tasks.add(*args, linked=dict(linked, origin={'call_key': 'b'}))
    assert tasks.due() == [alarm]
    assert not tasks.claim_open(alarm['id'], 'wake')
    assert not tasks.claim_open(alarm['id'], 'linked_window', run_id='r', linked_alarm=dict(alarm, target='x'))
    assert tasks.claim_open(alarm['id'], 'linked_window', run_id='r', linked_alarm=alarm)
    assert not tasks.due() and not tasks.cancel(alarm['id'])
    claimed, = tasks.open_claims()
    assert tasks.release_work_claim(claimed)
    assert tasks.claim_open(alarm['id'], 'linked_window', run_id='r2', linked_alarm=alarm)
    assert not tasks.confirm_work_run(alarm['id'], None, 'r')
    assert tasks.confirm_work_run(alarm['id'], None, 'r2')
    assert not tasks.due() and not tasks.list_open()


def test_new_read_invalidates_continue_but_repeat_of_same_result_does_not(pump, monkeypatch):
    work.materialize(agent.BASE, ROOT)
    event, fact = _publish(ROOT, 13)
    uid = event['payload']['agent_id']
    frames = []
    def model(*args, messages, **kwargs):
        ctx = run_context.current_run()
        frames.append((ctx.run_id, str(messages)))
        n = len(frames)
        if n in (1, 6):
            # status synchronizes the prior poll's presentation receipt before
            # we use this revision. A stale call must not count as a decision.
            return _status('inspect-' + str(n))
        if n in (2, 7):
            return _tool('coding_session', 'continue-' + str(n), action='work', task_id=ROOT,
                         work=dict(action='continue', reason='review', next_move='Check later',
                                   revision=work.read(agent.BASE, ROOT)['revision'], results=[]))
        if n == 3:
            return _tool('remind_self', 'alarm', kind='linked_window', goal='Check again', target=ROOT, when='in 1h')
        if n in (4, 8):
            return _tool('coding_agent', 'read-' + str(n), action='poll', task_id=ROOT, agent_id=uid)
        assert n in (5, 9)
        return _tool('end_turn', 'end-' + str(n), outcome='done')
    monkeypatch.setattr(agent.llm, 'chat', model)
    agent.task_window('Review fixture', mailbox_index='')
    rid = frames[0][0]
    journal = list(agent._runs().iter_events(rid, strict=True))
    assert len(frames) == 9, frames[-1][1][-2500:]
    assert agent._runs().manifest(rid)['status'] == 'done', frames[-1][1][-2500:]
    assert 'untrusted-body-' + uid in frames[4][1] and frames[8][1].count('linked-result:') >= 2
    assert len([e for e in journal if e['kind'] == 'work_exit_subject' and e['source'] == 'poll']) == 1
    assert len([e for e in journal if e['kind'] == 'work_exit_refused']) == 1
    assert work.read(agent.BASE, ROOT)['results'][fact['key']]['polls']
    assert len(tasks.list_open()) == 1
