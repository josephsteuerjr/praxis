"""The owner can inspect evidence, but only the runner can record the receipt."""
import json
from unittest.mock import patch

import pytest

import transport
import work_origin
from deskd import readers, rooms, work_status
from t_case_delivery_2612 import TEXT, card, window
import t_work_status_2612 as fixture
from work_fixture_wave4 import linked_case


@pytest.fixture
def ui():
    f = fixture.WorkStatus()
    try:
        f.setUp()
        yield f
    finally:
        f.doCleanups()


@pytest.mark.parametrize('notice', [False, True])
def test_linked_receipt_private_stale_and_moved(ui, notice):
    key = 'linked-code-13aa07bd'
    path, raw = linked_case(ui.tree, ui.config, fixture.ROOM, notice=notice, text=fixture.SECRET)
    (path.parent.parent / '.pilot-start' / 'calls').mkdir(parents=True)
    archive = ui.put('memory/groups/' + fixture.ROOM + '.jsonl', raw)
    query = '?section=cards&check=' + key + '&evidence=1&revision='
    before = ui.state()
    page = ui.view('?section=cards')['cards']
    assert not page['incomplete']
    row, = page['items']
    assert row['report'] == 'unknown' and row['notice'] is notice and row['attention']
    assert row['id'] == key and row['revision'] == 3 and row['status'] == 'reporting'
    assert ui.dispatch(query+'3', role='device')['status'] == 403
    assert ui.view(query+'3') == dict(archive='match', timestamp=json.loads(raw)['timestamp'],
                                      message_id=json.loads(raw)['message_id'])
    assert ui.view(query+'2') == dict(archive='unavailable', reason='changed')
    assert before == ui.state()
    archive.write_bytes(raw * 2)
    assert ui.view(query+'3') == dict(archive='conflict')
    moved = ui.put('moved/helene.json', ui.config.read_bytes())
    with patch.object(readers, 'config_path', return_value=moved):
        response = ui.view('?section=cards')['cards']
        assert response['issues'] == {'profile': 1} and not response['items']
        assert fixture.ROOM not in str(response) and key not in str(response)
        assert ui.view(query+'3') == dict(archive='unavailable', reason='profile')
    path.write_bytes(path.read_bytes().replace(b'private-sentinel', b'edited'))
    assert ui.view(query+'3') == dict(archive='unavailable', reason='unavailable')
    assert ui.view('?section=cards')['cards']['issues'] == {'linked': 1}


def test_linked_ready_source_hold_follows_wal_without_replay(ui):
    path, _ = linked_case(ui.tree, ui.config, fixture.ROOM, text=fixture.SECRET)
    row = work_status._header(work_status._Scan(ui.tree), path.relative_to(ui.tree))
    # A known non-send restored ready after the decision. The newest event
    # has no author: use decision_revision, not the last history entry.
    row['report'] = row['history'][-1]['report_snapshot'] = row['history'][1]['report_snapshot']
    del row['state_sha256']
    row['state_sha256'] = work_status._hash(row)
    ui.task('linked/' + row['root_id'], row)
    rid = row['source_run']
    event = dict(schema='praxis.run.event.v1', run_id=rid, seq=1, kind='status_changed',
                 from_status='running', to_status='cancelled', reason=fixture.SECRET, at=fixture.NOW)
    for status, tail, held in [('running', b'', False), ('done', b'', False), ('failed', b'', True),
                               ('running', json.dumps(event).encode() + b'\n', True)]:
        ui.run_record(rid, status, tail, origin_chat_id=fixture.ROOM)
        before = ui.state()
        page = ui.view('?section=cards')['cards']
        assert not page['incomplete'] and before == ui.state()
        card, = page['items']
        assert card['attention'] is held and card['report'] == 'ready' and card['status'] == 'reporting'
        assert 'revision' not in card


@pytest.mark.parametrize('encoding', ['utf-16-le', 'utf-16-be', 'utf-8'])
def test_owner_bom_preserves_binding_but_duplicate_owner_does_not(ui, encoding):
    ui.case()
    stamp = rooms.owner_stamp(ui.config)
    owner = '{"name":"Маша"}'
    ui.config.write_bytes(('\ufeff{"owner":' + owner + '}').encode(encoding))
    assert rooms.owner_stamp(ui.config) == stamp
    assert ui.view('?section=cards')['cards']['total'] == 1
    ui.config.write_bytes(('\ufeff{"owner":{},"owner":' + owner + '}').encode(encoding))
    with pytest.raises(ValueError):
        rooms.owner_stamp(ui.config)
    result = ui.view('?section=cards')['cards']
    assert result['issues'] == {'profile_unavailable': 1} and not result['items']


def test_safe_hold_codes_no_raw_blocker_or_regrant(ui):
    for reason, expected in [('case_run_cancelled', 'cancelled'), ('lost_worker', 'uncertain'),
                             ('case_without_decision', 'uncertain'), (fixture.SECRET, 'blocked')]:
        path = ui.case(status='blocked')
        path.write_bytes(path.read_bytes().replace(b'stale private-sentinel', reason.encode()))
        row, = ui.view('?section=cards')['cards']['items']
        assert row['hold'] == expected and 'blocker' not in row and row['attention']
    for invalid in (b'{', b'{"owner":1,"owner":{}}', b'{"owner":null}'):
        ui.config.write_bytes(invalid)
        response = ui.view('?section=cards')['cards']
        assert response['issues'] == {'profile_unavailable': 1} and not response['items']


def unknown(window, notice=False):
    row = window.prepare(notice=notice)
    with patch.object(transport, '_registry', side_effect=OSError('lost ACK')):
        assert window.tick() == 0
    row = card(row)
    assert row['continuity']['report']['state'] == 'unknown'
    return row


@pytest.mark.parametrize('notice', [False, True])
def test_click_is_read_only_then_one_tick_accepts_only_exact_receipt(window, tmp_path, notice):
    row = unknown(window, notice)
    path, raw = window.archive, window.archive.read_bytes()
    record, = window.outgoing()
    assert record['text'] == TEXT
    def check():
        return work_status.check_archive(tmp_path, row['id'], row['revision'], evidence=True)
    assert check() == dict(archive='match', timestamp=record['timestamp'], message_id=record['message_id'])
    assert card(row) == row and path.read_bytes() == raw
    for data, verdict in ((raw[:-1], 'unavailable'), (raw + b'{\n', 'unavailable'),
                          (raw.replace(b'"outgoing": true', b'"outgoing": false,"outgoing": true'), 'unavailable'),
                          (raw + b'\xff\n', 'unavailable'), (raw + raw, 'conflict'),
                          (raw.replace(b'"owner": true', b'"owner": 1'), 'conflict'),
                          (raw.split(b'\n')[0] + b'\n', 'absent')):
        path.write_bytes(data)
        assert check()['archive'] == verdict
        assert window.tick() == 0 and card(row) == row and path.read_bytes() == data
    path.write_bytes(raw)
    assert window.tick() == 1 and window.tick() == 0 and path.read_bytes() == raw
    assert card(row)['status'] == ('waiting' if notice else 'done')
    assert check() == dict(archive='unavailable', reason='changed')


def test_profile_and_archive_change_during_check_or_commit(window, tmp_path, monkeypatch):
    row = unknown(window)
    moved = tmp_path / 'moved.json'
    moved.write_bytes(window.cfg.read_bytes())
    original = window.adapter.verify_local_owner
    def move_during_read(*args, **kwargs):
        binding = original(*args, **kwargs)
        window.adapter.config_path = moved
        return binding
    with monkeypatch.context() as m:
        m.setattr(window.adapter, 'verify_local_owner', move_during_read)
        with pytest.raises(ValueError):
            work_origin.source(window.ctx)
        assert window.tick() == 0 and card(row) == row
    window.adapter.config_path = window.cfg
    inspect = rooms.inspect_report
    def edit_after_read(*args):
        result = inspect(*args)
        with window.archive.open('ab') as out:
            out.write(b'{}\n')
        return result
    with patch.object(rooms, 'inspect_report', edit_after_read):
        assert work_status.check_archive(tmp_path, row['id'], row['revision'], evidence=True) == dict(
            archive='unavailable', reason='changed')
    deliver = window.desk.deliver_once
    def duplicate_after_read(*args, **kwargs):
        result = deliver(*args, **kwargs)
        window.archive.write_bytes(window.archive.read_bytes() * 2)
        return result
    with patch.object(window.desk, 'deliver_once', duplicate_after_read):
        assert window.tick() == 0 and card(row) == row
    assert window.tick() == 0 and card(row) == row


def test_fresh_receipt_replaced_before_commit_does_not_confirm_or_send_again(window):
    row = window.prepare()
    deliver = window.desk.deliver_once
    def lose_entry(*args, **kwargs):
        result = deliver(*args, **kwargs)
        assert len(window.outgoing()) == 1
        window.archive.write_bytes(b'{}\n')
        return result
    with patch.object(window.desk, 'deliver_once', lose_entry):
        assert window.tick() == 0
    assert window.tick() == 0 and window.archive.read_bytes() == b'{}\n'
    assert card(row)['continuity']['report']['state'] == 'unknown'
