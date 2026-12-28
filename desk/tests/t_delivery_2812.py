"""R6 desktop admission, cancellation and durable archive acknowledgment."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest

if __name__ != '__main__':
    from t_case_delivery_2612 import TEXT, card, chat, private_return, window


def prepare(window, notice):
    import work_cases as cases
    row = cases.execute(window.ctx, 'accept', goal='Check', next_move='Read', report_required=True)
    args = dict(reason='Need input', wait_for='message') if notice else dict(evidence='Checked')
    return cases.execute(window.ctx, 'defer' if notice else 'finish', work_id=row['id'],
                         revision=row['revision'], report_text=TEXT, **args)


def test_withdraw_notice_keeps_wait_input_and_final_debt(window, monkeypatch):
    import agent
    from localharness import case_delivery
    import work_cases as cases
    import work_delivery
    monkeypatch.setenv('PRAXIS_WORK_EXIT', 'decision-v1')
    first = prepare(window, True)
    ingress = window.answer()
    snapshot = card(first)
    ctx = chat(window, 3)
    args = dict(work_id=first['id'], revision=snapshot['revision'], reason='Already answered', _call_id='withdraw')
    with pytest.raises(ValueError, match='cancel_reason'):
        cases.execute(ctx, 'cancel', **dict(args, reason=''))
    withdrawn = cases.execute(ctx, 'cancel', **args)
    assert cases.execute(ctx, 'cancel', **args) == withdrawn
    c = withdrawn['continuity']
    assert c['notices'] == {work_delivery.case_key(snapshot): dict(first['continuity']['report'],
              state='withdrawn', withdrawn_by=ctx.run_id, reason=args['reason'])}
    assert c['report_required'] and not c['report'] and c['event']['ingress_id'] == ingress
    assert c['decided_by'] == window.ctx.run_id and c['wait_for'] == 'message'
    assert withdrawn['status'] == 'waiting' and withdrawn['phase'] == 'execute'
    with pytest.raises(ValueError, match='report_owed'):
        cases.execute(ctx, 'cancel', work_id=first['id'], revision=withdrawn['revision'], reason='Still owed')
    with pytest.raises(ValueError):
        case_delivery._one(window.adapter, first)  # stale sender cannot revive it
    assert not window.tick() and not window.outgoing()
    assert card(first) == withdrawn
    cases.execute(ctx, 'finish', work_id=first['id'], revision=withdrawn['revision'],
                  evidence='Checked answer', report_text='Only the final report')
    agent._runs().transition(ctx.run_id, 'done')
    assert window.tick() == 1 and not window.tick()
    assert [r['text'] for r in window.outgoing()] == ['Only the final report']


@pytest.mark.parametrize('point', ['before', 'after_intent'])
@pytest.mark.parametrize('author', ['source', 'private'])
def test_reset_wins_until_local_admission(window, monkeypatch, point, author):
    import agent
    from deskd import run_control
    import work_cases as cases
    import work_store as store
    if author == 'source':
        ctx = window.ctx
        row = prepare(window, False)
    else:
        work = cases.execute(window.ctx, 'accept', goal='Check', next_move='Read', report_required=True)
        ctx = private_return(work)
        row = cases.execute(ctx, 'finish', work_id=work['id'], revision=card(work)['revision'],
                            evidence='Read', report_text=TEXT)
        agent._runs().transition(ctx.run_id, 'done')
    # The reset is durable before the manifest arbiter runs. Even if R6 was
    # switched off after drafting, it is not permission to transmit.
    monkeypatch.delenv('PRAXIS_WORK_EXIT', raising=False)
    save = cases.update
    publications = []

    def hold():
        run_control.request(store.BASE, ctx.run_id, 'Stop')
        publications.append(ctx.run_id)

    def at_intent(*args):
        current = save(*args)
        if current['continuity']['report'].get('state') == 'unknown':
            hold()
        return current

    if point == 'before':
        hold()
    else:
        monkeypatch.setattr(cases, 'update', at_intent)
    assert not window.tick() and not window.tick() and not window.outgoing()
    assert publications == [ctx.run_id]
    assert agent._runs().manifest(ctx.run_id)['status'] == 'done'
    assert card(row)['continuity']['report'] == row['continuity']['report']


def fail_sync(archive, directory):
    """Fault only this exact archive, never TASK.md, a lock or the registry."""
    from core import file_state
    sync, sync_dir = os.fsync, file_state.sync_directory
    attempts = []

    def reject(item):
        if directory:
            if item != archive.parent:
                return sync_dir(item)
        elif not archive.exists() or not os.path.samestat(os.fstat(item), archive.stat()):
            return sync(item)
        attempts.append(True)
        raise OSError('archive durability unavailable')

    target = patch.object(file_state, 'sync_directory', reject) if directory else patch.object(os, 'fsync', reject)
    return target, attempts


def test_missing_author_does_not_inherit_the_accepting_turn(window):
    import work_cases as cases
    stale = prepare(window, False)

    def remove_author(row):
        row['continuity'].pop('decided_by')

    held = cases.update(stale['id'], remove_author)
    assert not window.tick() and not window.outgoing() and card(stale) == held


@pytest.mark.parametrize('directory', [False, True])
@pytest.mark.parametrize('notice', [False, True])
def test_visible_bytes_are_not_yet_a_receipt(window, monkeypatch, directory, notice):
    from deskd import run_control
    import work_cases as cases
    import work_store as store
    monkeypatch.setenv('PRAXIS_WORK_EXIT', 'decision-v1')
    row = prepare(window, notice)
    fault, attempts = fail_sync(window.archive, directory)
    with fault:
        assert not window.tick() and len(window.outgoing()) == 1
        held = card(row)
        assert held['continuity']['report']['state'] == 'unknown'
        with pytest.raises(ValueError):
            cases.execute(window.ctx, 'cancel', work_id=row['id'], revision=held['revision'], reason='Too late')
        assert not window.tick() and card(row) == held
    assert len(attempts) == 2
    run_control.request(store.BASE, window.ctx.run_id, 'After append')
    assert window.tick() == 1 and not window.tick()
    outgoing, = window.outgoing()
    c = card(row)['continuity']
    report = c['notices'][outgoing['delivery_key']] if notice else c['report']
    assert report['state'] == 'accepted' and report['receipt']['message_id'] == outgoing['message_id']
    assert outgoing['text'] == TEXT


def test_decision_is_owned_by_the_current_activation(window):
    import work_store as store
    row = store.open_card(goal='Verify', run_id=window.ctx.run_id)
    wid = row['id']
    next_id = chat(window, 2).run_id
    latest = store.attach_run(wid, next_id)
    with pytest.raises(store.WorkConflict):
        store.transition(wid, 'done', decision_run=window.ctx.run_id)
    assert card(row) == latest
    store.transition(wid, 'done', decision_run=next_id, expected_revision=latest['revision'])
    assert card(row)['decision_run'] == next_id
    with pytest.raises(store.WorkConflict):
        store.transition(wid, 'running', decision_run=next_id)


def test_reset_sync_error_is_not_a_refusal_or_a_second_reset(window):
    import asyncio
    from deskd import run_control
    import work_store as store
    rid = window.ctx.run_id
    row = prepare(window, False)
    path = store.BASE / 'memory/.control/run-cancel' / (rid + '.json')
    fault, attempts = fail_sync(path, False)
    with fault:
        result = asyncio.run(run_control.cancel(store.BASE, rid))
        assert not result['ok'] and result['accepted'] and not result['confirmed']
        original = run_control.read(path)
        assert original['run_id'] == rid and original['action'] == 'cancel'
        with pytest.raises(run_control.ResetPublished):
            run_control.request(store.BASE, rid)
        assert run_control.known_run(store.BASE, rid, 'Stop') == (path, original)
    assert len(attempts) == 2
    assert run_control.request(store.BASE, rid) == (path, original)
    assert not window.tick() and not window.outgoing() and card(row) == row


def linked(base):
    # Use the real native, scripted acceptance + drop. Reuse its late result
    # check, then operate on the ready decision, not on a synthetic card.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from t_work_linked_window_2612 import exercise
    exercise(base, 'drop')
    import agent, work_reporting
    import work_lifecycle as work
    from deskd import rooms, run_control
    from localharness import linked_delivery
    adapter = agent._helene_continuity
    root, = work.roots(base)
    read = lambda: work.read(base, root)
    tick = lambda: linked_delivery.tick(adapter)
    before = read()
    assert work_reporting.state(before) == 'ready'
    room, rid = before['address']['chat'], before['source_run']
    desk = adapter.desks.get(room)
    reports = lambda: [r for r in desk.rows() if r.get('delivery_key') == work_reporting.key(before)]
    save = work._save

    def after_intent(base, row, action, **kwargs):
        result = save(base, row, action, **kwargs)
        if action == 'report' and work_reporting.state(row) == 'unknown':
            run_control.request(base, rid, 'Reset after intent')
        return result

    with patch.object(work, '_save', after_intent):
        assert not tick() and not reports()
    assert work_reporting.state(read()) == 'ready' and read()['revision'] > before['revision']
    # Remove just our synthetic marker. The real run remains terminal.
    (base / 'memory/.control/run-cancel' / (rid + '.json')).unlink()
    archive = rooms.archive_path(base, room)
    for directory in (False, True):
        fault, attempts = fail_sync(archive, directory)
        with fault:
            assert not tick() and len(reports()) == 1 and work_reporting.state(read()) == 'unknown'
            assert not tick() and work_reporting.state(read()) == 'unknown'
        assert len(attempts) == 2
    run_control.request(base, rid, 'After append')
    assert tick() == 1 and not tick()
    outgoing, = reports()
    assert work_reporting.state(read()) == 'accepted'
    assert read()['report']['delivery']['receipt']['message_id'] == outgoing['message_id']
    assert outgoing['text'] == before['report']['text']


def test_linked_authorship_and_durable_archive():
    with tempfile.TemporaryDirectory(prefix='linked-archive-') as home:
        env = {k:v for k,v in os.environ.items() if k.upper() in (
            'PATH', 'WINDIR', 'SYSTEMROOT', 'SYSTEMDRIVE', 'PATHEXT', 'COMSPEC')}
        env.update({k:home for k in ('TEMP', 'TMP', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA')})
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--offline'],
                                cwd=home, env=env, capture_output=True, timeout=180)
        assert not result.returncode, (result.stdout + result.stderr).decode('utf8', 'replace')


if __name__ == '__main__':
    assert sys.argv[1:] == ['--offline'] and Path.cwd().name.startswith('linked-archive-')
    with patch('socket.socket.connect', side_effect=AssertionError('offline fixture')) as connect:
        linked(Path.cwd().resolve())
        connect.assert_not_called()
