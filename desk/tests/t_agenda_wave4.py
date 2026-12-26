"""Agenda filters through the installed reflection adapter, without dispatch."""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

import agent
import agenda_forge
import agenda_runs
import frame_language
import llm
import run_context
import tool_offerings
import tool_report
import work_hand
from localharness.reflection import Reflection
from t_agenda_local_2612 import _accept, _ask, _return, _snapshot, _window, house


def _private():
    return run_context.RunContext.create(kind='task_window', goal='test', scope='owner', principal_id='praxis:self')


def test_group_follows_room_and_focused_authority_before_counts_and_paging(house, monkeypatch):
    current, channel = _window(house)
    foreign, _ = _window(house, 'window-aabbccdd')
    hidden = _accept(foreign, 'foreign')
    mine = [_accept(current, name) for name in ('one', 'two')]
    monkeypatch.setattr(agenda_runs, 'private_census', lambda *a, **k: pytest.fail('private inventory'))
    before = _snapshot(house.base)
    page = _ask(house, current, 'unified', group='paused', limit=1)
    assert page['counts'] == {'paused': 2} and page['remaining'] == 1
    assert hidden['id'] not in str(page)
    # Removing group leaves identical rows, but the selection is not the same.
    assert _ask(house, current, 'unified', cursor=page['next'])['error'] == 'stale_cursor'
    assert not _ask(house, foreign, 'unified', group='paused', cursor=page['next'])['ok']
    second = _ask(house, current, 'unified', group='paused', cursor=page['next'])
    assert {i['id'] for i in page['items'] + second['items']} == {i['id'] for i in mine}
    assert _ask(house, current, 'unified', group='waiting')['total'] == 0
    assert _snapshot(house.base) == before
    active = _accept(current, 'next', 'ready')
    subset = _ask(house, current, 'unified', group='continue')
    assert subset['counts'] == {'continue': 1, 'paused': 2} and subset['total'] == 1
    returning, focused = _return(house, active['id'])
    assert _ask(house, returning, 'unified', group='paused')['counts'] == {'waiting': 1}
    for run, room in ((current, channel), (returning, focused)):
        with run_context.bind_run(run):
            tool, = [t for t in agent.catalog_tools_for(room, include_profile=False) if t.get('name') == 'my_agenda']
            props = tool['input_schema']['properties']
            assert 'paused' in props['group']['enum'] and 'run_prefix' not in props
        assert _ask(house, run, 'reconciliation', run_prefix='run-')['error'] == 'invalid_run_prefix'


def test_private_prefix_precedes_manifest_reads_preserves_other_sources_and_binds_cursor(house, monkeypatch):
    private = _private()
    # Make the four other, independent inventories complete. The damaged run
    # below is the only gap, and only when included in the selected prefix.
    for name in ('.state/telegram_followups.json', '.state/unanswered.json', 'mailbox.json', 'proposals.json'):
        path = house.base / 'memory' / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text('[]' if name == 'proposals.json' else '{}', encoding='utf-8')
    ids = ['run-20261224T100000000000Z-11111111', 'run-20261224T100000000000Z-22222222']
    other = 'run-20261225T100000000000Z-33333333'
    for rid in [*ids, other]:
        house.manager.create(replace(private, run_id=rid), 'sensitive input')
        house.manager.transition(rid, 'running')
        house.manager.transition(rid, 'in_doubt')
    (house.manager.path(other) / 'manifest.json').write_text('{', encoding='utf-8')
    monkeypatch.setattr(agenda_forge, 'collect', lambda *a, **k: [
        dict(kind='forge', id='code-11111111', group='stop', state='stop', reconciliation_required=True)])
    before = _snapshot(house.base)
    mixed = _ask(house, private, 'unified', group='reconciliation')
    assert mixed['partial'] and mixed['total'] == 3 and mixed['counts']['stop'] == 1
    assert mixed['issues'] == {'runs.invalid': 1}
    inspected = []
    original = agenda_runs._inspect

    def inspect(fs, directory, rid, refs):
        inspected.append(rid)
        return original(fs, directory, rid, refs)

    monkeypatch.setattr(agenda_runs, '_inspect', inspect)
    prefix = 'run-20261224'
    first = _ask(house, private, 'reconciliation', run_prefix=prefix, limit=1)
    assert first['ok'] and not first['partial'] and first['run_prefix'] == prefix
    assert sorted(inspected) == ids and first['total'] == 3
    tail = _ask(house, private, 'reconciliation', run_prefix=prefix, cursor=first['next'])
    assert {i['id'] for i in first['items'] + tail['items']} == {*ids, 'code-11111111'}
    assert 'sensitive input' not in str([first, tail])
    # A different prefix can select exactly the same rows.
    assert _ask(house, private, 'reconciliation', run_prefix=prefix + 'T', cursor=first['next'])['error'] == 'stale_cursor'
    non_runs = _ask(house, private, 'reconciliation', run_prefix='RUN-')['items']
    assert [i['kind'] for i in non_runs] == ['forge']
    assert _snapshot(house.base) == before


def test_reconciliation_discloses_unreadable_related_return_without_its_data(house):
    source, _ = _window(house)
    case = _accept(source, 'one')
    returning, _ = _return(house, case['id'])
    house.manager.transition(returning.run_id, 'in_doubt')
    path = house.manager.path(returning.run_id) / 'manifest.json'
    data = json.loads(path.read_bytes())
    data['context']['work_id'] = 'case-' + '0' * 32
    path.write_text(json.dumps(data), encoding='utf-8')
    slot = tool_report.new()
    token = tool_report.attach(slot)
    try:
        page = _ask(house, source, 'reconciliation')
        assert page['partial'] and page['issues'] == ['runs.invalid'] and slot['outcome'] == 'partial'
        assert page['items'] == [] and returning.run_id not in str(page)
    finally:
        tool_report.detach(token)


def test_private_strict_schema_translation_dispatch_and_legacy_schedule(house):
    channel = agent.ChannelContext(principal_id='praxis:self', _scope_override='owner')
    with run_context.bind_run(_private()):
        for lang in frame_language.LANGUAGES:
            with frame_language.use(lang):
                tool, = [t for t in agent.catalog_tools_for(channel, include_profile=False) if t.get('name') == 'my_agenda']
                assert agent._hand_purpose(tool) == frame_language.text('native.schema.local_agenda.purpose')
                schema = llm._openai_strict_schema(tool['input_schema'])
                for field in ('group', 'run_prefix'):
                    value, null = schema['properties'][field]['anyOf']
                    assert null == {'type': 'null'} and value['description'] == frame_language.text('work.agenda.' + field)
                assert 'runs' not in tool['input_schema']['properties']['view']['enum']
                raw = dict.fromkeys(schema['required'])
                assert house.agenda(**raw) == house.agenda() and 'Reflection:' in house.agenda()
                raw.update(view='reconciliation', run_prefix='run-20261224')
                args = tool_offerings.dispatch_input('my_agenda', raw)
                assert json.loads(house.agenda(**args))['run_prefix'] == raw['run_prefix']
    assert 'group' not in work_hand.AGENDA['input_schema']['properties']


def test_invalid_filters_cannot_fall_back_to_schedule_or_widen_access(house, monkeypatch):
    private = _private()
    monkeypatch.setattr(agenda_runs, 'private_census', lambda *a, **k: pytest.fail('unexpected inventory'))
    for value in ('', ['paused'], False, 'closed', 'typo'):
        assert _ask(house, private, 'unified', group=value)['error'] == 'invalid_group'
    for value in ('', 'run-?', '../runs', 'a' * 256, 0, ['run-']):
        assert _ask(house, private, 'reconciliation', run_prefix=value)['error'] == 'invalid_run_prefix'
    for view in ('work', 'runs', 'reconciliation', None):
        assert not _ask(house, private, view, group='waiting')['ok']
    for view in ('work', 'runs', 'unified', None):
        assert not _ask(house, private, view, run_prefix='run-')['ok']
    for change in ({'scope': 'group'}, {'origin_chat_id': 'window'}, {'delivery_chat_id': 'window'},
                   {'forge_task_id': 'code-12345678'}, {'work_alarm_id': '01234567'}, {'principal_id': 'unknown'}):
        assert not _ask(house, replace(private, **change), 'reconciliation', run_prefix='run-')['ok']
    monkeypatch.setenv('PRAXIS_CONTINUITY', '0')
    assert not _ask(house, private, 'unified', group='waiting')['ok']
    assert not _ask(house, private, 'reconciliation', run_prefix='run-')['ok']


def test_reflection_resume_with_pre_filter_core_rejects_explicit_filters(tmp_path):
    surface = SimpleNamespace(TOOL_IMPL={'remind_self': None, 'my_agenda': lambda view=None: view or 'old schedule'})
    Reflection(tmp_path).install(surface)
    call = surface.TOOL_IMPL['my_agenda']
    assert call(view='work', group=None, run_prefix=None) == 'work'
    for selection in ({'view': 'unified', 'group': 'stop'}, {'view': 'reconciliation', 'run_prefix': 'run-'}):
        assert json.loads(call(**selection)) == {'ok': False, 'error': 'case_protocol_unavailable'}
