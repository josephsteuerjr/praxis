"""Exercise the desk through the model-facing hands, not a second card store."""
from copy import deepcopy
from dataclasses import replace
import json
import time

import pytest

import agent
import frame_language
import llm
import run_context
import tool_offerings
import tool_report
import work_agenda
import work_desk
import work_hand
from t_agenda_local_2612 import _ask, _snapshot, _window, house


LABEL = 'Лист №2 · «夏» <обрыв> \u2028 {label} $&'
EXCERPT = 'Два слова \u0085 Écriture\n<шаг>🕓'


def _hour(house):
    ctx = run_context.RunContext.create(kind='task_window', goal='personal hour', scope='owner',
                                        principal_id='praxis:self', hourly_pulse_id='pulse_0123456789ab')
    house.manager.create(ctx, 'fixture')
    house.manager.transition(ctx.run_id, 'running')
    return ctx


def _catalog(channel=None):
    channel = channel or agent.ChannelContext(principal_id='praxis:self', _scope_override='owner')
    return {t['name']: t for t in agent.catalog_tools_for(channel, include_profile=False)
            if t.get('name') in ('work', 'my_agenda')}


def _dispatch(call, **args):
    args = tool_offerings.dispatch_input('work', args)
    execution = agent._TOOL_EXECUTION.set(dict(tool='work', call_id=call, args=args))
    receipt = tool_report.new()
    token = tool_report.attach(receipt)
    try:
        raw = agent.TOOL_IMPL['work'](**args)
        assert len(raw.splitlines()) == 1
        row = json.loads(raw)
        assert receipt['outcome'] == ('ok' if row['ok'] else 'refused')
        assert not receipt['target']
        return row
    finally:
        tool_report.detach(token)
        agent._TOOL_EXECUTION.reset(execution)


@pytest.mark.parametrize('language', frame_language.LANGUAGES)
def test_hour_strict_nested_nulls_native_pointer_and_exact_excerpts(house, language, monkeypatch):
    current = _hour(house)
    # The model's language is a different choice from the interface language.
    ui = 'fr' if language == 'en' else 'en'
    house.config.write_text(json.dumps({'lang': ui, 'agent': {'frame_language': language}}))
    monkeypatch.setenv('PRAXIS_LINKED_WORK', 'pilot-v2')
    before = deepcopy((work_hand.TOOL, work_hand.AGENDA))
    with run_context.bind_run(current):
        offered = _catalog()
        text = frame_language.catalog(language)
        work, agenda = offered['work'], offered['my_agenda']
        assert work['description'] == text['work.desk.description'] + ' ' + text['work.desk.leave']
        assert agent._hand_purpose(work) == text['work.desk.purpose']
        assert agent._hand_purpose(agenda) == text['work.desk.agenda_purpose']
        assert agent._hand_purpose(dict(work, description='Custom.')) == 'Custom.'
        contract = agent._hands_contract_text()
        assert text['work.desk.hint'] in contract and text['work.local.hint'] not in contract
        fields = work['input_schema']['properties']
        assert set(fields) == {'action', 'work_id', 'revision', 'label', 'places', 'slot',
                               'wait_for', 'when', 'reason', 'evidence'}
        assert set(fields['action']['enum']) == {'leave', 'show', 'revise', 'defer', 'cancel', 'finish'}
        assert set(fields['wait_for']['enum']) == {'time', 'manual', 'ready'}
        assert fields['places']['description'] == text['work.desk.places']
        assert 'accept' not in str(work) and 'report_required' not in str(work)
        views = agenda['input_schema']['properties']['view']
        assert set(views['enum']) == {'day', 'shelf', 'work', 'unified', 'reconciliation'}
        assert text['work.desk.views'] in views['description']
        wire = llm._openai_strict_schema(work['input_schema'])
        nested = wire['properties']['places']['anyOf'][0]['items']
        assert nested['additionalProperties'] is False
        assert set(nested['required']) == {'source', 'author', 'text', 'note_id', 'start', 'end'}
        assert all(field['anyOf'][1] == {'type': 'null'} for field in nested['properties'].values())
        snapshot = dict.fromkeys(nested['required']) | dict(source='fixture', text=EXCERPT)
        request = dict.fromkeys(wire['required']) | dict(action='leave', label=LABEL, places=[snapshot])
        row = _dispatch('first', **request)
        assert row['ok'] and row['continuity']['wait_for'] == 'manual' and 'places' not in row
        assert row['continuity']['desk'] == {'label': LABEL, 'place_count': 1}
        assert row == _dispatch('first', **request)
        shown = _dispatch('read', action='show', work_id=row['id'])
        assert shown['places'][0]['text'] == EXCERPT and shown['places'][0]['source'] == 'fixture'
        assert shown['places'][0]['supplied'] is True
        raw = house.agenda(view='day')
        item, = json.loads(raw)['items']
        assert len(raw.splitlines()) == 1 and item['label'] == LABEL and item['id'] == row['id']
        assert 'places' not in item
        for bad in ({'report_required': False}, {'goal': 'new'}, {'_call_id': 'forged'},
                    {'call_id': 'forged'}, {'ctx': 'forged'}, {'wait_for': 'document'}):
            assert not _dispatch('bad', action='leave', label='new', slot='bad', **bad)['ok']
        invalid = _dispatch('wrong', action='accept')
        assert not invalid['ok'] and 'accept' not in invalid['hint']
        invalid = _dispatch('missing', action='leave', slot='empty')
        assert not invalid['ok'] and invalid['hint'] == text['work.local.error.desk_label']
        assert json.loads(house.agenda(view='day'))['total'] == 1
    assert before == (work_hand.TOOL, work_hand.AGENDA)


def test_return_has_one_card_and_no_new_slot_or_house_filters(house):
    hour = _hour(house)
    with run_context.bind_run(hour):
        first = _dispatch('one', action='leave', slot='one', label=LABEL, wait_for='ready')
        other = _dispatch('two', action='leave', slot='two', label='other')
    house.manager.transition(hour.run_id, 'done')
    wid = first['id']
    ctx = replace(hour, run_id=run_context.new_run_id(), hourly_pulse_id='', work_id=wid)
    work_desk.claim(wid, first['revision'], ctx.run_id, time.time())
    house.manager.create(ctx, 'fixture')
    house.manager.transition(ctx.run_id, 'running')
    with run_context.bind_run(ctx):
        offered = _catalog()
        work = offered['work']['input_schema']
        agenda = offered['my_agenda']['input_schema']
        assert set(work['required']) == {'action', 'work_id'}
        assert 'leave' not in work['properties']['action']['enum']
        assert not {'places', 'slot', 'report_text'}.intersection(work['properties'])
        assert set(agenda['properties']) == {'view', 'limit', 'cursor'}
        assert agenda['properties']['view']['enum'] == ['day', 'shelf']
        assert wid in work_hand.desk_hint() and LABEL not in work_hand.desk_hint()
        assert other['id'] not in house.agenda(view='day')
        assert not _dispatch('foreign', action='show', work_id=other['id'])['ok']
        assert not _dispatch('new', action='leave', label='no')['ok']
        for view in ('unified', 'reconciliation', 'work'):
            assert not json.loads(house.agenda(view=view))['ok']
        shown = _dispatch('show', action='show', work_id=wid)
        final = _dispatch('close', action='finish', work_id=wid, revision=shown['revision'], evidence='done')
        assert final['ok'] and json.loads(house.agenda(view='day'))['items'] == []
        item, = json.loads(house.agenda(view='shelf'))['items']
        assert item['id'] == wid


def test_ordinary_windows_never_open_desk_even_with_exact_id_and_saved_args(house, monkeypatch):
    hour = _hour(house)
    with run_context.bind_run(hour):
        wid = _dispatch('one', action='leave', label=LABEL)['id']
        for bad in ({'root': wid}, {'group': 'paused'}, {'run_prefix': 'run-'}, {'limit': False}):
            assert not json.loads(house.agenda(view='day', **bad))['ok']
        assert not json.loads(work_agenda.read(house.base / 'other', hour, view='day'))['ok']
    owner, channel = _window(house)
    before = _snapshot(house.base)
    for ctx in (owner, None, replace(hour, hourly_pulse_id=''), replace(hour, scope='group'),
                replace(hour, origin_chat_id='window'), replace(hour, delivery_chat_id='window'),
                replace(hour, origin_message_ids=(1,)), replace(hour, principal_id='other'),
                replace(hour, work_alarm_id='01234567'), replace(hour, forge_task_id='code-01234567'),
                replace(hour, kind='chat_turn'), replace(hour, work_id=wid),
                replace(hour, hourly_pulse_id='', work_id=wid)):
        with run_context.bind_run(ctx):
            tools = _catalog(channel if ctx == owner else None)
            if ctx == owner:
                assert 'accept' in tools['work']['input_schema']['properties']['action']['enum']
            assert not work_hand.desk_hint() and 'leave' not in tools.get('work', {}).get(
                'input_schema', {}).get('properties', {}).get('action', {}).get('enum', ())
            assert 'day' not in tools['my_agenda']['input_schema']['properties'].get('view', {}).get('enum', ())
            assert not _dispatch('read', action='show', work_id=wid)['ok']
            assert not _dispatch('create', action='leave', label=LABEL)['ok']
        for view in ('day', 'shelf'):
            assert not _ask(house, ctx, view)['ok']
    monkeypatch.setenv('PRAXIS_CONTINUITY', '0')
    with run_context.bind_run(hour):
        assert not work_hand.desk_hint() and 'work' not in _catalog()
        assert not _dispatch('off', action='show', work_id=wid)['ok']
        assert not json.loads(house.agenda(view='day'))['ok']
    assert _snapshot(house.base) == before
