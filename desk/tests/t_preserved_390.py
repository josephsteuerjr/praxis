"""The current Desk can still be paired with protocol-1 pre-3.9 agent code.

Run against either composed core. On stock also exercise the old API shapes;
the actual previous release need not be installed in CI.
"""
import inspect
import json

import pytest

import agent
import forge
import frame_language
import run_context
import tasks
import work_cases
import work_lifecycle as linked
import work_return
import work_store
from localharness import case_dispatch
from localharness.alarm_clock import AlarmClock
from t_case_delivery_2612 import window
from t_reply_commitment_3012 import ROOT, end, io
from test_work_continuation_1912 import Crash, _tool


@pytest.mark.parametrize('report', [False, True])
def test_protocol_one_case_with_combined_guide(io, monkeypatch, report):
    row = work_cases.execute(io.win.ctx, 'accept', goal='Inspect', next_move='Check input',
                             wait_for='ready', report_required=report)
    for code in frame_language.LANGUAGES:
        with frame_language.use(code):
            catalog = frame_language.catalog(code)
            key = 'work.reply.report' if report else 'work.reply.no_report'
            if key in catalog:
                assert catalog[key] in case_dispatch.render(row)
            for extra in ('work.reply.report', 'work.reply.no_report'):
                monkeypatch.delitem(catalog, extra, raising=False)
            assert case_dispatch.render(row).splitlines()[:-1] == catalog['native.cases.return'].splitlines()
    def respond(n):
        if n == 1:
            return _tool('work', 'resolve', work_id=row['id'], revision=3, action='finish',
                         evidence='Verified', **({'report_text': 'Checked'} if report else {}))
        return end()
    io.step = respond
    assert io.tick() and not io.tick()
    assert len(io.frames) == 2 and io.frames[0][0].work_id == row['id']
    assert io.win.tick() == int(report)
    assert work_store.card(row['id'])['status'] == 'done'


@pytest.mark.parametrize('state', ['done', 'failed', 'cancelled'])
def test_protocol_one_linked_alarm(io, monkeypatch, tmp_path, state):
    # The 3.8.1 model has no linked-window presentation callback. Also
    # exercise that omission on a stock tree without replacing any journals.
    original = work_return._allow
    if 'record_hold' in inspect.signature(original).parameters:
        def old_allow(base, row, manager, *, require_open=False):
            return original(base, row, manager, require_open=require_open) if state == 'done' else True
        monkeypatch.setattr(work_return, '_allow', old_allow)
    clock = AlarmClock(io.win.adapter, tasks)
    clock.install()
    manager = agent._runs()
    if 'record_hold' in inspect.signature(original).parameters:
        monkeypatch.setattr(manager, 'focus_presented', None)

    def start(goal, _linked, **kw):
        proof, issued = _linked
        task = dict(id=ROOT, root=str(tmp_path), status='active', goal=goal, success_criteria=['proof'],
                    origin_chat=io.win.room, run_context={**run_context.current_run().to_dict(), 'forge_task_id': ROOT})
        linked.stamp(task, proof)
        folder = forge.TASKS_DIR / ROOT
        folder.mkdir(parents=True)
        (folder / 'task.json').write_text(json.dumps(task), encoding='utf8')
        issued['root'] = ROOT
        return ROOT

    monkeypatch.setattr(forge, 'start', start)
    def respond(n):
        if n == 1:
            return _tool('coding_session', 'start', action='start', goal='Compare', success_criteria=['proof'],
                         work=dict(action='accept', bounds='offline', next_move='Check input', report_required=True))
        if n in (2, 4):
            return _tool('remind_self', 'alarm-' + str(n), kind='linked_window', target=ROOT,
                         when='now' if n == 2 else 'in 2h', goal='Check input')
        if n == 5:
            return _tool('coding_session', 'continue', action='work', task_id=ROOT,
                         work=dict(action='continue', reason='More checks', results=[], next_move='Check input',
                                   revision=linked.read(tmp_path, ROOT)['revision']))
        if n == 3 and state != 'done':
            raise Crash
        return end()
    io.step = respond
    if state != 'done':
        with pytest.raises(Crash):
            io.voice()
        alarm, = tasks.due()
        manager.transition(io.frames[0][0].run_id, state, reason='interrupted source')
        assert not clock.fire_linked(alarm, transport_status='disconnected')
        assert linked.read(tmp_path, ROOT)['reconciliation']['reason'] == 'linked_source_' + state
        assert not tasks.open_claims() and len(io.frames) == 3
        return
    turn = io.voice()
    assert len(io.frames) == 3 and manager.manifest(turn.run_id)['status'] == 'done'
    alarm, = tasks.due()
    assert clock.fire_linked(alarm, transport_status='disconnected')
    first, following = tasks._load(strict=True)
    assert first['status'] == 'done' and first['opened_run_id'] == io.frames[3][0].run_id
    assert following['linked']['origin']['run_id'] == first['opened_run_id']
    assert not tasks.due() and tasks.list_open() == [following]
    assert len(io.frames) == 6 and manager.manifest(first['opened_run_id'])['status'] == 'done'
