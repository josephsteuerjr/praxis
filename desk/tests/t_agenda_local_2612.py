"""Each agenda consumer on real synthetic local owner snapshots; no model or transport."""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

import agent
import agenda_runs
import frame_language
import run_context
import run_manager
import tasks
import tool_report
import work_cases
import work_frame
import work_overview
import work_store
from localharness.continuity import Continuity
from localharness.reflection import Reflection


@pytest.fixture
def house(tmp_path, monkeypatch):
    cfg = tmp_path / 'settings.json'
    cfg.write_text('{"lang":"en","agent":{"frame_language":"fr"},"owner":{"name":"Fixture"}}')
    monkeypatch.setenv('HELENE_CONFIG', str(cfg))
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    monkeypatch.setenv('PRAXIS_LINKED_WORK', '')
    monkeypatch.setenv('PRAXIS_WORK_OVERVIEW', '')
    manager = run_manager.RunManager(tmp_path)
    for obj, name, value in ((agent, 'BASE', tmp_path), (work_store, 'BASE', tmp_path),
                             (agent, '_RUN_MANAGER', manager), (tasks, 'TASKS', tmp_path / 'memory/tasks.json')):
        monkeypatch.setattr(obj, name, value)
    for obj, name in ((agent, '_create_durable_run'), (agent, 'resume_durable_run'),
                      (agent.run_snapshot, 'write'), (agent._AgentResumeRuntime, '_validate_current_authority')):
        monkeypatch.setattr(obj, name, getattr(obj, name))
    monkeypatch.setattr(agent, '_helene_continuity', None, raising=False)
    adapter = Continuity(agent, SimpleNamespace(tree=tmp_path), cfg, lambda *_: None)
    adapter.install()
    surface = SimpleNamespace(TOOL_IMPL={'remind_self': agent.tool_remind_self, 'my_agenda': agent.tool_my_agenda})
    Reflection(tmp_path).install(surface)
    return SimpleNamespace(base=tmp_path, config=cfg, adapter=adapter, manager=manager,
                           agenda=surface.TOOL_IMPL['my_agenda'])


def _window(house, room='window', number=1):
    channel = agent.ChannelContext(owner=True, chat_id=room, addressed=True)
    ingress = f'note:20261226T100000{number:06d}Z' + ('' if room == 'window' else '__to__' + room)
    with house.adapter.owner_note(room, ingress):
        run = agent._create_durable_run(ctx=channel, kind='chat_turn', goal='private source goal',
                                        conversation='private source body')
    return run, channel


def _accept(run, slot, wait='manual', **kw):
    return work_cases.execute(run, 'accept', goal='Plan ' + slot, slot=slot, next_move='Étape «шаг»',
                              wait_for=wait, report_required=True, _call_id='private call ' + slot, **kw)


def _ask(house, run, view='work', **kw):
    with run_context.bind_run(run):
        return json.loads(house.agenda(view=view, **kw))


def _snapshot(root):
    return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None) for p in root.rglob('*')}


def _return(house, wid):
    rid = run_context.new_run_id()

    def reserve(row):
        row['status'] = 'running'
        row['continuity']['claim'] = dict(run_id=rid, revision=row['revision'] + 1)

    work_cases.update(wid, reserve)
    channel = agent.ChannelContext(principal_id='praxis:self', _scope_override='owner')
    run = run_context.RunContext.create(kind='task_window', goal='private return goal', work_id=wid,
                                        scope='owner', principal_id='praxis:self', run_id=rid)
    house.manager.create(run, 'private return body')
    house.manager.transition(rid, 'running')
    work_cases.attach_run(wid, rid)
    return run, channel


def test_real_source_projection_pages_change_and_legacy_schedule(house, monkeypatch):
    a, channel = _window(house)
    b, other = _window(house, 'window-a1b2c3d4')
    first = _accept(a, 'one')
    second = _accept(a, 'two', 'document', when='2099-01-01T15:30:00+03:00', time_rule='both')
    hidden = _accept(b, 'other room')
    next_turn, _ = _window(house, number=2)
    tasks.add('note', 'legacy schedule')
    with run_context.bind_run(next_turn):
        plain = house.agenda()
        assert 'legacy schedule' in plain and plain.count('Reflection:') == 1
        assert house.agenda(view=None, cursor=None, root=None, limit=None) == plain
    before = _snapshot(house.base)
    with monkeypatch.context() as m:
        m.setattr(house.manager, 'manifest', lambda *_: pytest.fail('repairing read'))
        m.setattr(house.manager, 'live_run_ids', lambda *_: pytest.fail('global census'))
        page = _ask(house, next_turn, limit=1)
        assert page['ok'] and page['read_only'] and page['total'] == 2 and page['remaining'] == 1
        assert page['counts'] == {'paused': 1, 'waiting': 1}
        assert _ask(house, next_turn, 'unified')['counts'] == page['counts']
        assert page['next'] == _ask(house, next_turn, limit=1)['next']
        after = _ask(house, next_turn, cursor=page['next'])
        assert after['next'] is None and after['offset'] == 1
        assert {i['id'] for i in page['items'] + after['items']} == {first['id'], second['id']}
        assert not _ask(house, b, cursor=page['next'])['ok']
        assert _ask(house, b, root=first['id']) == _ask(house, b, root='case-' + '0' * 32)
        assert not _ask(house, next_turn, root=hidden['id'])['ok']
        by_id = _ask(house, next_turn, root='case:' + second['id'])
        assert by_id['root']['time_rule'] == 'both' and by_id['root']['when'] == '2099-01-01T12:30:00+00:00'
        assert by_id['root']['next_move'] == 'Étape «шаг»'
        assert not by_id['executions'] and not by_id['partial']
        assert 'private' not in str(by_id) and 'legacy schedule' not in str(page)
        frame = json.loads(work_frame.render(house.base, next_turn, channel))
        assert len(frame['items']) == 2 and 'Aperçu' in frame['note']
        assert hidden['id'] not in str(frame) and 'owner_stamp' not in str(frame)
        assert not work_frame.render(house.base, next_turn, other)
        for changed in (replace(channel, owner=False), replace(channel, hide_identity_load=True),
                        replace(channel, is_dm=False), replace(channel, principal_id='42')):
            assert not work_frame.render(house.base, next_turn, changed)
        for kwargs in ({'limit': True}, {'limit': 51}, {'view': 'unavailable'}, {'cursor': ''},
                       {'root': '../not-a-case'}, {'view': None, 'limit': 1}):
            assert not _ask(house, next_turn, **kwargs)['ok']
        assert not _ask(house, None)['ok']
    assert _snapshot(house.base) == before
    work_cases.execute(next_turn, 'revise', work_id=first['id'], revision=1, goal='Changed')
    assert _ask(house, next_turn, cursor=page['next'])['error'] == 'stale_cursor'
    house.config.write_text('{"owner":{"name":"Other"}}')
    assert not work_frame.render(house.base, next_turn, channel)
    assert not _ask(house, next_turn)['ok']
    changed, _ = _window(house, number=3)
    assert _ask(house, changed)['total'] == 0


def test_only_owned_return_in_frame_and_its_exact_detail(house, monkeypatch):
    source, _ = _window(house)
    mine = _accept(source, 'mine', 'ready')
    other = _accept(source, 'other')
    run, channel = _return(house, mine['id'])
    before = _snapshot(house.base)
    with monkeypatch.context() as m:
        m.setattr(work_frame, '_recent', lambda *_: pytest.fail('scanned other cases'))
        m.setattr(agenda_runs, 'collect', lambda *_: pytest.fail('scanned runs'))
        m.setattr(work_overview._Files, 'ids', lambda *_: pytest.fail('enumeration'))
        frame = json.loads(work_frame.render(house.base, run, channel))
        assert frame['scope'] == 'focused' and [item['id'] for item in frame['items']] == [mine['id']]
        assert not work_frame.render(house.base, replace(run, work_id=''), channel)
        assert not work_frame.render(house.base, replace(run, work_alarm_id='01234567'), channel)
        assert not work_frame.render(house.base, replace(run, run_id='other'), channel)
        assert not work_frame.render(house.base, replace(run, work_id=other['id']), channel)
        assert not _ask(house, run, root=other['id'])['ok']
        assert [item['id'] for item in _ask(house, run)['items']] == [mine['id']]
    assert _snapshot(house.base) == before


def test_related_doubt_not_global_wal_or_body_and_no_repair(house, monkeypatch):
    source, _ = _window(house)
    mine = _accept(source, 'mine')
    other = _accept(source, 'other')
    foreign, _ = _window(house, 'window-aabbccdd')
    _accept(foreign, 'private other room')
    house.manager.transition(source.run_id, 'in_doubt')
    house.manager.transition(foreign.run_id, 'in_doubt')
    run, _ = _return(house, mine['id'])
    house.manager.append_event(run.run_id, 'note', text='X' * 60000)
    root = house.manager.path(run.run_id)
    cursor = json.loads((root / 'manifest.json').read_bytes())['event_seq']

    def change(offset, start, end):
        event = dict(schema=run_manager.EVENT_SCHEMA, seq=cursor + offset, kind='status_changed',
                     run_id=run.run_id, from_status=start, to_status=end, at='2026-12-26T12:00:00Z',
                     reason='private reasoning')
        return json.dumps(event).encode() + b'\n'

    wal = root / 'events.jsonl'
    with wal.open('ab') as stream:
        stream.write(change(1, 'running', 'in_doubt'))
    current, _ = _window(house, number=2)
    before = _snapshot(house.base)
    with monkeypatch.context() as m:
        m.setattr(house.manager, 'manifest', lambda *_: pytest.fail('repairing read'))
        m.setattr(house.manager, 'live_run_ids', lambda *_: pytest.fail('global census'))
        page = _ask(house, current, 'runs', limit=1)
        second = _ask(house, current, 'runs', cursor=page['next'])
        items = page['items'] + second['items']
        assert page['total'] == 2 and not page['partial'] and second['remaining'] == 0
        assert {r['id']: r['relation'] for r in items} == {source.run_id: 'source', run.run_id: 'return'}
        assert 'private' not in str(items) and 'wal_tail' in str(items)
        assert _ask(house, current, 'runs', root=other['id'])['total'] == 1
        assert not _ask(house, current, 'runs', root=other['id'], cursor=page['next'])['ok']
        assert _ask(house, current, root=mine['id'])['executions'] == items
    assert _snapshot(house.base) == before
    with wal.open('ab') as stream:
        stream.write(change(2, 'in_doubt', 'paused'))
    assert _ask(house, current, 'runs')['total'] == 1
    assert _ask(house, current, 'runs', cursor=page['next'])['error'] == 'stale_cursor'


def test_broken_return_evidence_never_admits_other_work(house):
    source, _ = _window(house)
    wid = _accept(source, 'mine')['id']
    run, _ = _return(house, wid)
    house.manager.transition(run.run_id, 'in_doubt')
    folder = house.manager.path(run.run_id)
    with (folder / 'events.jsonl').open('ab') as stream:
        stream.write(b'{"partial":')
    page = _ask(house, source, 'runs')
    assert page['partial'] and page['items'][0]['partial'] and page['items'][0]['status_source'] == 'manifest'
    path = folder / 'manifest.json'
    data = json.loads(path.read_bytes())
    data['context']['work_id'] = 'case-' + '0' * 32
    path.write_text(json.dumps(data))
    page = _ask(house, source, 'runs')
    assert page['partial'] and page['items'] == [] and run.run_id not in str(page)


def test_timing_uses_same_cut_and_authority_not_reused_across_calls(house, monkeypatch):
    source, channel = _window(house)
    due = '2001-01-01T00:00:00Z'
    later = '2099-01-01T00:00:00Z'
    _accept(source, 'due', 'time', when=due)
    both = _accept(source, 'both', 'message', when=due, time_rule='both')
    _accept(source, 'either', 'document', when=due, time_rule='either')
    _accept(source, 'both-later', 'document', when=later, time_rule='both')
    _accept(source, 'next', 'ready')
    cancelled = _accept(source, 'cancelled')
    work_cases.execute(source, 'cancel', work_id=cancelled['id'], revision=1)
    calls = []
    original = house.adapter.verify_local_owner

    def verify(rid, *args, **kwargs):
        calls.append(rid)
        return original(rid, *args, **kwargs)

    monkeypatch.setattr(house.adapter, 'verify_local_owner', verify)
    assert _ask(house, source)['counts'] == {'decision': 2, 'continue': 1, 'waiting': 2}
    assert calls == [source.run_id]
    work_frame.render(house.base, source, channel)
    assert calls == [source.run_id, source.run_id]
    assert _ask(house, source, root=cancelled['id'])['root']['report_state'] == 'none'
    work_cases.update(both['id'], lambda row: row['continuity'].update(
        event=dict(ingress_id='note:20261226T120000000001Z', chat_id='window', text='not for the frame', documents=[])))
    assert _ask(house, source)['counts'] == {'decision': 3, 'continue': 1, 'waiting': 1}
    assert 'not for the frame' not in work_frame.render(house.base, source, channel)
    slot = tool_report.new()
    token = tool_report.attach(slot)
    try:
        assert _ask(house, source, 'runs')['ok'] and slot['outcome'] == 'ok'
        assert not _ask(house, source, limit=0)['ok'] and slot['outcome'] == 'refused'
    finally:
        tool_report.detach(token)


def test_private_inventory_no_local_case_bodies(house, monkeypatch):
    source, _ = _window(house)
    mine = _accept(source, 'secret appointment')
    tasks.add('note', 'legacy schedule')
    house.manager.transition(source.run_id, 'in_doubt')
    private = run_context.RunContext.create(kind='task_window', goal='check', scope='owner',
                                            principal_id='praxis:self')
    before = _snapshot(house.base)
    with monkeypatch.context() as m:
        m.setattr(house.manager, 'manifest', lambda *_: pytest.fail('repairing read'))
        page = _ask(house, private, 'unified')
        assert page['scope'] == 'private' and page['read_only']
        assert {'alarm', 'run'} <= {i['kind'] for i in page['items']}
        assert 'secret appointment' not in str(page) and mine['id'] not in str(page)
        doubt = _ask(house, private, 'reconciliation')
        assert [i['id'] for i in doubt['items']] == [source.run_id]
        assert 'legacy schedule' not in str(doubt)
        assert _ask(house, private, 'work', root='run:' + source.run_id)['root']['state'] == 'in_doubt'
        assert not _ask(house, private, 'work', root=mine['id'])['ok']
    assert before == _snapshot(house.base)


def test_projection_excludes_drafts_and_event_bodies_and_limits_frame(house, monkeypatch):
    source, channel = _window(house)
    wid = _accept(source, 'decision', 'message')['id']
    for i in range(10):
        _accept(source, f'example{i} <item>\n' + 'Ж' * 500)

    def notice(row):
        row.update(status='verifying', phase='deliver')
        row['continuity'].update(report=dict(state='unknown', text='hidden report', notice_revision=1),
                                 event=dict(ingress_id='note:20261226T110000000003Z', chat_id='window',
                                            text='hidden body', documents=[]))

    work_cases.update(wid, notice)
    text = work_frame.render(house.base, source, channel)
    assert len(text) <= 3200 and '<' not in text and len(text.splitlines()) == 1
    frame = json.loads(text)
    assert frame['more'] and 1 <= len(frame['items']) <= 6
    first = frame['items'][0]
    assert first['group'] == 'reconciliation' and first['report_state'] == 'unknown'
    assert first['final_report_due'] and first['input_received'] and first['report_kind'] == 'blocker'
    assert 'hidden' not in text and 'hidden' not in str(_ask(house, source, root=wid))
    for language in frame_language.LANGUAGES:
        with frame_language.use(language):
            assert json.loads(work_frame.render(house.base, source, channel))['note'] == frame_language.text('work.agenda.snapshot')
            assert _ask(house, source, 'runs')['note'] == frame_language.text('work.agenda.doubt')
    monkeypatch.setenv('PRAXIS_CONTINUITY', '0')
    assert not work_frame.render(house.base, source, channel)
    assert not _ask(house, source)['ok']
