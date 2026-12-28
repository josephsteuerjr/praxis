"""Local linked work, one exact owner archive, real loop and scripted provider."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch


def exercise(base, mode):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from t_two_errands_2612 import start, STAMP, call, feedback
    root = 'code-12ab34cd'
    plain = 'code-10000000'
    report = 'Прямой ответ · é 结果 `{value}`'
    workers = [dict(forge_task=plain, forge_agent=f'agent-{i:08x}') for i in range(2)]
    calls, errors = [], []

    def provider(*args, messages, tools, **kwargs):
        try:
            ctx = agent.run_context.current_run(required=True)
            calls.append(ctx)
            i = len(calls)
            if i == 1:
                choice = dict(action='accept', bounds='read', next_move='compare', report_required=True)
                block = call('coding_session', 'accept', action='start', goal='check', success_criteria=['proof'], work=choice)
            elif i == 2:
                assert root in feedback(messages, 'accept'), feedback(messages, 'accept')
                assert work.read(base, root)['report']['delivery']['state'] == 'owed'
                decision = dict(action='drop', reason='superseded', revision=1, report_text=report)
                if mode == 'block':
                    decision.update(action='block', next_move='review', blocked_by='owner')
                block = call('coding_session', 'decision', action='work', task_id=root, work=decision)
            elif i == 3:
                assert 'reporting' in feedback(messages, 'decision'), feedback(messages, 'decision')
                block = (call('my_agenda', 'detail', view='work', root='forge:' + root) if mode == 'ordinary'
                         else call('end_turn', 'end', outcome='done'))
            elif i == 4:
                detail = feedback(messages, 'detail')
                assert 'reporting' in detail and report not in detail, detail
                issue(plain, ctx)
                for m in workers:
                    write(forge._unit_dir(plain, 'agents', m['forge_agent']) / 'request.json',
                          dict(task_id=plain, id=m['forge_agent'], status='queued'))
                block = call('work', 'all', action='accept', goal='compare', next_move='review',
                             wait_for='all', workers=workers, report_required=False)
            elif i == 5:
                assert '"ok":true' in feedback(messages, 'all'), feedback(messages, 'all')
                block = call('end_turn', 'end', outcome='done')
            elif i == 6:
                event = work_store.card(ctx.work_id)['continuity']['event']['receipts']
                assert [r['status'] for r in event] == ['error', 'done']
                assert all(r['result_sha256'] in str(messages) for r in event)
                block = call('work', 'stop', action='cancel', revision=3, work_id=ctx.work_id,
                             reason='Comparison superseded after both receipts arrived')
            else:
                assert i == 7 and 'cancelled' in feedback(messages, 'stop')
                block = call('task_control', 'close', action='done', evidence='two worker receipts')
            assert block['name'] in [t.get('name') for t in tools]
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[block])
        except Exception as exc:
            errors.append(repr(exc))
            raise

    runner = start(base, provider)
    import agent, forge, work_lifecycle as work, work_store, work_agenda
    from deskd import rooms
    from localharness import linked_delivery, case_dispatch
    from core import events
    assert work.enabled() and events.enabled()
    adapter = runner._continuity
    if mode == 'restart':
        row = work.read(base, root)
        room = row['address']['chat']
        desk = runner._desks.get(room)
        assert not any(r.get('text') == report for r in desk.rows())
        assert linked_delivery.tick(adapter) == 1 and linked_delivery.tick(adapter) == 0
        sent, = [r for r in desk.rows() if r.get('text') == report]
        settled = work.read(base, root)
        receipt = settled['history'][-1]['report_receipt']
        assert receipt['chat_id'] == room and receipt['message_id'] == sent['message_id']
        assert settled['phase'] == row['author_phase']
        if row['author_phase'] == 'blocked':
            assert settled['report']['delivery'] == {'state': 'owed'}
        assert not calls and not any(r.get('text') == report for r in runner._desk.rows())
        return
    room = rooms.create(base, 'Test')['peer_id']
    desk = runner._desks.get(room)

    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding='utf8')

    def issue(tid, ctx, linked=None):
        task = dict(id=tid, root=str(base), goal='check', status='active', success_criteria=['proof'],
                    run_context={**ctx.to_dict(), 'forge_task_id':tid}, origin_chat=room)
        if linked:
            proof, issued = linked
            work.stamp(task, proof)
            issued['root'] = tid
            if mode in ('block', 'drop'):
                write(unit / 'request.json', dict(id=uid, task_id=root, root=str(base), role='worker', created='T0'))
        write(forge.TASKS_DIR / tid / 'task.json', task)
        return tid

    processed = base / 'memory/.control/desk_inbox/processed'
    uid = 'agent-11223344'
    unit = forge.TASKS_DIR / root / 'agents' / uid
    processed.mkdir(parents=True, exist_ok=True)
    path = processed / f'{STAMP.format(1)}__to__{room}.md'
    path.write_text('# Alex\nOffline fixture.', encoding='utf8')
    with patch.object(forge, 'start', lambda goal, _linked, **kw: issue(root, calls[0], _linked)):
        runner._handle_note(path, runner._read_message(path), processed)
    assert not errors and len(calls) == (5 if mode == 'ordinary' else 3), (errors, calls)
    assert not any(row.get('text') == report for row in desk.rows())
    if mode in ('block', 'drop'):
        import hashlib, work_receipts, work_return
        generation = 'a' * 32
        write(unit / 'result.json', dict(status='done', finished='T1', generation=generation, result='ok'))
        sha = hashlib.sha256((unit / 'result.json').read_bytes()).hexdigest()
        write(unit / 'checkpoint.json', dict(next_boundary='settled', task_id=root, unit_id=uid,
              generation=generation, request_sha256=work_receipts.lookup(base, root, uid)['revision'], result_sha256=sha))
        fact = work_receipts.recover(base, root, uid)
        assert fact['terminal'], fact
        if mode == 'block':  # Recovery before the publication; the pump will record a republication.
            work.observe(base, fact)
        events.emit('subagent_result', 'forge', dict(schema='praxis.subagent-result.v1', task_id=root,
                    agent_id=uid, status='succeeded', forge_status='done', role='worker', started_at='T0',
                    finished_at='T1', generation=generation, result_sha256=sha), dedup_key=f'forge:{root}:{uid}')
        work_return.pump(base, agent._runs(), set(), agent.forge_event_turn, agent.forge_wake_key)
        row = work.read(base, root)
        assert row['phase'] == 'reporting' and len(calls) == 3
        assert row['history'][-1]['action'] == ('republication' if mode == 'block' else 'result'), row['history']
        assert row['results'][fact['key']]['muted']
        return
    if mode == 'race':
        original_save = work._save
        note = processed / f'{STAMP.format(2)}__to__{room}.md'

        def input_after_intent(base, row, action, **kw):
            result = original_save(base, row, action, **kw)
            if action == 'report' and row['report']['delivery']['state'] == 'unknown':
                note.write_text('# Alex\nNew question.', encoding='utf8')
            return result

        with patch.object(work, '_save', input_after_intent):
            assert linked_delivery.tick(adapter) == 0
        assert adapter.pending_input(room) and not any(r.get('text') == report for r in desk.rows())
        assert work.read(base, root)['report']['delivery'] == {'state': 'ready'}
        with patch.object(agent.llm, 'chat', return_value=agent.llm.LLMResponse(
                stop_reason='tool_use', blocks=[call('end_turn', 'answer', outcome='done')])):
            runner._handle_note(note, runner._read_message(note), processed)
        assert not adapter.pending_input(room) and any(r.get('text') == 'New question.' for r in desk.rows())
        (processed.parent / f'{STAMP.format(3)}.md').write_text('# Alex\nElsewhere.', encoding='utf8')
        assert adapter.pending_input(rooms.ROOM_DEFAULT) and not adapter.pending_input(room)
        return
    config = adapter.config_path
    prior = config.read_bytes()
    write(config, {'owner': {'name':'Another'}})
    assert linked_delivery.tick(adapter) == 0
    config.write_bytes(prior)
    original = desk.deliver_once

    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('lost archive acknowledgement')

    with patch.object(desk, 'deliver_once', interrupted):
        assert linked_delivery.tick(adapter) == 0
    assert work.read(base, root)['report']['delivery']['state'] == 'unknown'
    assert linked_delivery.tick(adapter) == 1 and linked_delivery.tick(adapter) == 0
    assert len([row for row in desk.rows() if row.get('text') == report]) == 1
    assert work.read(base, root)['report']['delivery']['receipt']['chat_id'] == room
    assert not any(row.get('text') == report for row in runner._desk.rows())
    assert case_dispatch.forge_pairs() == {(plain, m['forge_agent']) for m in workers}
    for n in (1, 0):
        write(forge._unit_dir(plain, 'agents', workers[n]['forge_agent']) / 'request.json',
              dict(task_id=plain, id=workers[n]['forge_agent'], status='running'))
        write(forge._unit_dir(plain, 'agents', workers[n]['forge_agent']) / 'result.json',
              dict(status='done' if n else 'error', result='fixture'))
        if n:
            assert not case_dispatch.tick(adapter)
            item, = json.loads(work_agenda.read(base, calls[0], view='work'))['items']
            assert (item.get('terminal_observations'), item['workers'], item['group']) == (1, 2, 'waiting'), item
    assert case_dispatch.tick(adapter)
    assert not errors and len(calls) == 7 and not case_dispatch.tick(adapter), (calls, errors)
    assert not case_dispatch.forge_pairs()
    assert work_store.card(calls[-1].work_id)['status'] == 'cancelled'


def run(*modes):
    with tempfile.TemporaryDirectory(prefix='linked-desk-') as home:
        env = {k:v for k,v in os.environ.items() if k.upper() in (
            'PATH', 'WINDIR', 'SYSTEMROOT', 'SYSTEMDRIVE', 'PATHEXT', 'COMSPEC')}
        env.update({k:home for k in ('TEMP', 'TMP', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
                                      'PRAXIS_TEST_BASE', 'PRAXIS_BASE')})
        env.update(PYTHON_DOTENV_DISABLED='1', PRAXIS_TEST='1', PRAXIS_TEST_PERSIST_RUNS='1')
        for mode in modes:
            done = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--offline', mode],
                                  env=env, cwd=home, capture_output=True, timeout=180)
            assert done.returncode == 0, (done.stdout + done.stderr).decode('utf8', 'replace')


def test_real_window_and_ordinary_workers():
    run('ordinary')


def test_late_republication_after_block():
    run('block', 'restart')


def test_late_result_after_drop():
    run('drop', 'restart')


def test_same_room_input_after_intent_before_append():
    run('race', 'restart')


if __name__ == '__main__':
    assert sys.argv[1] == '--offline' and Path.cwd().name.startswith('linked-desk-')
    with patch('socket.socket.connect', side_effect=AssertionError('offline fixture')) as connect:
        exercise(Path.cwd().resolve(), sys.argv[2])
        connect.assert_not_called()
