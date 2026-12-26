"""Offline self-window decisions, atomic desk cards, address-only note excerpts."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json

import pytest

from authored_notes import AuthoredNoteLedger
import context_policy
from run_context import RunContext
import work_agenda
import work_cases
import work_desk as desk
import work_store


def hourly():
    return RunContext.create(kind='task_window', principal_id='praxis:self', scope='owner',
                             hourly_pulse_id='pulse_000000000000', goal='fixture')


@pytest.fixture
def me(tmp_path, monkeypatch):
    monkeypatch.setattr(work_store, 'BASE', tmp_path)
    monkeypatch.setattr(context_policy, 'PATH', tmp_path / 'policy')
    monkeypatch.setenv('PRAXIS_CONTINUITY', '1')
    return hourly()


def returning(wid):
    return replace(hourly(), hourly_pulse_id='', work_id=wid, goal='case:' + wid)


def test_exact_windows_only_and_no_focused_read_without_claim(me, monkeypatch):
    wid = desk.invoke(me, 'leave', label='desk')['id']
    assert desk.private(me) and desk.is_desk(wid) and not desk.is_desk('case-desk-11111111')
    assert not work_store.is_case_id(wid) and work_store.task_ids(include_cases=True) == []
    assert not work_cases.rows()
    for change in (dict(origin_chat_id='12'), dict(delivery_chat_id='window'), dict(origin_message_ids=(1,)),
                   dict(principal_id='other'), dict(scope='group'), dict(kind='chat_turn'),
                   dict(forge_task_id='code-12345678'), dict(hourly_pulse_id=''), dict(work_id=wid),
                   dict(hourly_pulse_id=' '), dict(hourly_pulse_id='unknown'),
                   dict(work_alarm_id='alarm'), dict(hourly_pulse_id='', work_id='case-'+'a'*32)):
        ctx = replace(me, **change)
        assert not desk.private(ctx)
        with pytest.raises(ValueError):
            desk.invoke(ctx, 'show', work_id=wid)
        with pytest.raises(ValueError):
            desk.page(ctx, 'day')
    with pytest.raises(ValueError):
        desk.invoke(returning(wid), 'show', work_id=wid)
    monkeypatch.setenv('PRAXIS_CONTINUITY', '0')
    assert not desk.rows()
    with pytest.raises(ValueError):
        desk.invoke(me, 'show', work_id=wid)


def test_null_strict_wire_replay_and_manual_shelf(me):
    pair = [dict(source='draft:1', text='  Привет \n\u2028<>', author='X'), dict(source='draft:2', text=' Б ')]
    strict = [dict.fromkeys(desk._PLACE) | item for item in pair]
    first = desk.invoke(me, 'leave', places=strict, label=None, wait_for=None, revision=None)
    wid = first['id']
    assert first == desk.invoke(me, 'leave', places=pair)
    assert first['continuity']['wait_for'] == 'manual' and not first['continuity']['report_required']
    assert 'Привет' not in str(first) and desk.explicit(me.run_id)
    shown = desk.line(desk.invoke(me, 'show', work_id=wid))
    assert len(shown.splitlines()) == 1 and '<' not in shown
    assert [p['text'] for p in json.loads(shown)['places']] == [p['text'] for p in pair]
    with pytest.raises(ValueError, match='slot'):
        desk.invoke(me, 'leave', label='different')
    with pytest.raises(ValueError, match='stale'):
        desk.claim(wid, 1, 'manual', 0)
    edit = dict(work_id=wid, revision=1, label='keep')
    desk.invoke(me, 'revise', _call_id='edit', **edit)
    with pytest.raises(ValueError, match='replay'):
        desk.invoke(me, 'revise', _call_id='edit', **dict(edit, label='changed'))
    with pytest.raises(ValueError, match='revision'):
        desk.invoke(me, 'cancel', work_id=wid, revision=1)
    desk.invoke(me, 'cancel', work_id=wid, revision=2)
    assert desk.invoke(me, 'revise', _call_id='edit', **edit)['status'] == 'cancelled'
    assert desk.invoke(me, 'leave', places=pair)['status'] == 'cancelled'
    assert desk.explicit(me.run_id) and not desk.rows() and not desk.page(me, 'day')['items']
    shelf = desk.page(me, 'shelf')
    assert shelf['items'][0]['place_count'] == 2 and 'Привет' not in str(shelf)
    assert desk.invoke(me, 'show', work_id=wid)['places'][0]['supplied']


def test_all_prior_waits_and_renames_survive_rearming_and_return(me):
    wid = desk.invoke(me, 'leave', label='one')['id']
    other = desk.invoke(me, 'leave', label='two', slot='s')['id']
    a, b, c = hourly(), hourly(), hourly()
    desk.invoke(a, 'defer', work_id=wid, revision=1, wait_for='time', when='2030-01-02T11:00:00+04:00')
    desk.invoke(b, 'revise', work_id=wid, revision=2, label='renamed')
    assert desk.card(wid)['continuity']['wait_by'] == a.run_id
    desk.invoke(c, 'defer', work_id=wid, revision=3, wait_for='ready')
    assert set(desk.decision_runs(desk.card(wid))) == {r.run_id for r in (me, a, b, c)}
    with pytest.raises(ValueError, match='stale'):
        desk.claim(wid, 3, 'old', 0)
    r = returning(wid)
    desk.claim(wid, 4, r.run_id, 0)
    assert desk.authorized(wid, r.run_id) and not desk.decided(wid, r.run_id)
    desk.opened(wid, r.run_id)
    assert desk.invoke(r, 'show', work_id=wid)['revision'] == 5
    assert [i['id'] for i in desk.page(r, 'day')['items']] == [wid]
    assert not desk.explicit(r.run_id)
    with pytest.raises(ValueError):
        desk.invoke(r, 'show', work_id=other)
    with pytest.raises(ValueError):
        desk.invoke(r, 'leave', label='another')
    with pytest.raises(ValueError):
        desk.invoke(me, 'cancel', work_id=wid, revision=5)
    with pytest.raises(ValueError, match='wait_for'):
        desk.invoke(r, 'revise', work_id=wid, revision=5, label='rename only')
    move = dict(work_id=wid, revision=5, wait_for='time', when='2030-01-02T08:30:00+04:00')
    moved = desk.invoke(r, 'defer', **move)
    assert desk.decided(wid, r.run_id) and desk.authorized(wid, r.run_id) and desk.explicit(r.run_id)
    assert desk.invoke(r, 'defer', **move) == moved
    with pytest.raises(ValueError, match='decided'):
        desk.invoke(r, 'cancel', work_id=wid, revision=6)
    desk.invoke(b, 'revise', work_id=wid, revision=6, label='later')
    assert desk.decided(wid, r.run_id) and desk.card(wid)['continuity']['wait_by'] == r.run_id
    due = moved['continuity']['when']
    follow = returning(wid)
    with pytest.raises(ValueError):
        desk.claim(wid, 7, follow.run_id, due - 1)
    desk.claim(wid, 7, follow.run_id, due)
    desk.opened(wid, follow.run_id)
    assert not desk.authorized(wid, r.run_id)
    desk.invoke(follow, 'finish', work_id=wid, revision=8, evidence='read both')
    assert desk.decided(wid, follow.run_id) and desk.page(follow, 'shelf')['items'][0]['state'] == 'done'
    assert set(desk.decision_runs(desk.card(wid))) == {i.run_id for i in (me, a, b, c, r, follow)}


def test_absent_interrupted_and_unknown_are_different(me):
    wid = desk.invoke(me, 'leave', label='test', wait_for='ready')['id']
    desk.claim(wid, 1, 'absent', 0)
    assert 'absent' not in desk.decision_runs(desk.release(wid, 'absent'))
    desk.claim(wid, 3, 'interrupted', 0)
    assert 'interrupted' in desk.decision_runs(desk.release(wid, 'interrupted', interrupted=True))
    desk.claim(wid, 5, 'opened', 0)
    desk.opened(wid, 'opened')
    with pytest.raises(ValueError):
        desk.release(wid, 'opened')
    row = desk.block(wid, 'opened', 'desk_without_decision')
    assert row['status'] == 'blocked' and not desk.authorized(wid, 'opened')
    assert not desk.decided(wid, 'opened')
    desk.invoke(me, 'revise', work_id=wid, revision=7, label='no alarm')
    assert desk.card(wid)['status'] == 'blocked'
    desk.invoke(me, 'defer', work_id=wid, revision=8, wait_for='ready')
    with pytest.raises(ValueError):
        desk.block(wid, me.run_id, 'desk_run_cancelled', revision=8)
    assert desk.block(wid, me.run_id, 'desk_run_cancelled', revision=9)['status'] == 'blocked'


def test_addresses_only_exact_open_global_notes(me, tmp_path):
    ledger = AuthoredNoteLedger(tmp_path)
    one, two = [ledger.write(text)['id'] for text in ('a🐍вгд', 'fghij')]
    places = [dict(note_id=n, start=1, end=4) for n in (one, two)]
    row = desk.invoke(me, 'leave', places=places)
    wid = row['id']
    def read():
        return desk.invoke(me, 'show', work_id=wid)['places']
    assert [p['text'] for p in read()] == ['🐍вг', 'ghi']
    assert '🐍' not in desk._path(wid).read_text(encoding='utf-8')
    original = ledger.events_path.read_bytes()
    ledger.events_path.write_bytes(original + b'{"event_type":"closed",')
    assert all('text' not in p for p in read())
    ledger.events_path.write_bytes(original)
    ledger.close(two)
    assert 'text' not in read()[1] and read()[1]['unavailable']
    ledger.append_locked(dict(ledger.events()[0], text='z🐍вгд'))  # same selected range, different version
    assert all('text' not in p for p in read())
    assert desk.invoke(me, 'leave', places=places) == row
    for kwargs in (dict(scope='chat', chat_id='1'), dict(scope='run', run_id=me.run_id),
                   dict(audience='chat:1', chat_id='1')):
        note = ledger.write('hidden', **kwargs)
        with pytest.raises(ValueError, match='desk_note'):
            desk.invoke(me, 'leave', slot='x', places=[dict(note_id=note['id'], start=0, end=3)])


def test_inline_excerpts_and_cursor_keep_whole_items(me, monkeypatch):
    pair = [dict(source='a', text='x'*1380), dict(source='b', text='y'*1380)]
    wid = desk.invoke(me, 'leave', label='\x01'*238+'xy', places=pair)['id']
    view = desk.invoke(me, 'show', work_id=wid)
    assert 'label' in view['omitted'] and len(desk.line(view)) <= 4000
    assert [p['text'] for p in view['places']] == [p['text'] for p in pair]
    monkeypatch.setattr(context_policy, 'inline_chars', lambda: 2100)
    assert 'omitted' not in desk.invoke(me, 'show', work_id=wid)
    for index in range(12):
        desk.invoke(me, 'leave', label='l'*240, slot=str(index))
    ids, cursor = [], None
    while True:
        page = desk.page(me, 'day', limit=50, cursor=cursor)
        assert len(work_agenda._encode(page)) <= 2100
        ids.extend(i['id'] for i in page['items'])
        cursor = page['next']
        if not cursor:
            break
    assert len(set(ids)) == len(ids) == 13
    cursor = desk.page(me, 'day', limit=1)['next']
    desk.invoke(me, 'cancel', work_id=wid, revision=1)
    with pytest.raises(ValueError, match='stale_cursor'):
        desk.page(me, 'day', cursor=cursor)


def test_claim_racing_a_new_choice_has_one_winner(me):
    wid = desk.invoke(me, 'leave', label='test', wait_for='ready')['id']
    def run(action):
        try:
            return action()['status']
        except ValueError:
            return 'refused'
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run, [lambda: desk.claim(wid, 1, 'one', 1),
                                      lambda: desk.invoke(me, 'defer', revision=1, work_id=wid, wait_for='manual')]))
    assert results.count('refused') == 1
    assert desk.card(wid)['status'] in results and desk.card(wid)['revision'] == 2


def test_corrupt_card_does_not_hide_sibling_or_overwrite_receipt(me):
    bad = desk.invoke(me, 'leave', label='bad')['id']
    good = desk.invoke(me, 'leave', label='ok', slot='b')['id']
    path = desk._path(bad)
    record = json.loads(path.read_bytes())
    record['continuity']['desk']['label'] = 'changed'
    path.write_bytes(json.dumps(record).encode())
    with pytest.raises(ValueError, match='unavailable'):
        desk.invoke(me, 'leave', label='bad')
    assert [r['id'] for r in desk.rows()] == [good]
    page = desk.page(me, 'day')
    assert page['partial'] and page['total'] == 1 and 'changed' not in str(page)
    with pytest.raises(ValueError):
        desk.explicit(hourly().run_id)


def test_invalid_inputs_leave_nothing(me):
    for args in ({}, {'places': []}, {'label': 'x'*241}, {'label': 'x', 'wait_for': 'forge'},
                 {'label': 'x', 'when': '2026-12-26T00:00:00Z'}, {'label': 'x', 'wait_for': 'time'},
                 {'label': 'x', 'wait_for': 'time', 'when': '2026-12-26T00:00:00'},
                 {'label': 'x', 'report_required': False}, {'places': [dict(source='a', text='t'*3000)]},
                 {'places': [dict(source='a', text='t', path='b')]}, {'places': [dict(source='a', text='\ud800')]},
                 {'places': [dict(source='a', text='t', note_id='n')]}, {'label': 'x\0y'}):
        with pytest.raises(ValueError):
            desk.invoke(me, 'leave', **args)
    assert not desk._root().exists()
