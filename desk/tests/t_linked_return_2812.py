"""One desktop promise, one direct result. A nested diagnosis never replaces it.

Use the native window, offers, journal, linked pump, alarm and archive. Only the
model and worker processes are synthetic. Recover in a fresh interpreter, not
with the original run manager, in-memory calls or an extra Forge publication.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch


ROOT = 'code-1a2b3c4d'
PARENT = 'agent-000001f5'
CHILD = 'agent-00000222'
DIAGNOSTIC = 'nested-diagnostic-42'
RESULT = 'direct-receipt-73'
REPORT = 'Итог · résultat 结果 `{73}`'
MOVE = 'Inspect the retained direct result'


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def exercise(base, phase):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from t_two_errands_2612 import STAMP, call, feedback, start
    steps, calls, errors = [], [], []

    def provider(*args, messages, tools, **kwargs):
        ctx = agent.run_context.current_run(required=True)
        calls.append(ctx)
        try:
            assert steps, (ctx.goal, str(messages)[-1200:])
            step = steps.pop(0)
            block = step(messages) if callable(step) else step
            assert [t.get('name') for t in tools].count(block['name']) == 1, block
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[block])
        except Exception as exc:
            errors.append(repr(exc))  # runner and pump can handle an exception internally
            raise

    runner = start(base, provider)
    import agent, forge, tasks, work_bridge, work_receipts, work_return
    import work_lifecycle as life
    from core import events, subagents
    from deskd import rooms
    from localharness import alarm_clock, linked_delivery
    adapter = runner._continuity
    runner._alarms = alarm_clock.AlarmClock(adapter, tasks)
    runner._alarms.install()
    manager = agent._runs()
    assert life.enabled() and events.enabled()
    end = call('end_turn', 'end', outcome='done')
    status = call('coding_session', 'status', action='status', task_id=ROOT)
    saved = base / 'fixture.json'
    initial = phase in ('normal', 'interrupt', 'unrelated')
    room = rooms.create(base, 'Archive')['peer_id'] if initial else life.read(base, ROOT)['address']['chat']
    desk = runner._desks.get(room)

    def card():
        return life.read(base, ROOT)

    def journal(rid):
        return list(manager.iter_events(rid, strict=True))

    def pump():
        work_return.pump(base, manager, set(), agent.forge_event_turn, agent.forge_wake_key)

    def sent():
        assert not any(row.get('text') == REPORT for row in runner._desk.rows())
        return [row for row in desk.rows() if row.get('text') == REPORT]

    def completed(expected='done'):
        assert not errors and not steps and calls, (errors, steps, calls, desk.rows()[-2:])
        rid, = {c.run_id for c in calls}
        calls.clear()
        assert manager.manifest(rid)['status'] == expected, (rid, journal(rid)[-4:])
        if expected == 'done':
            assert not manager.outstanding_tools(rid)
        return rid

    def window(*script):
        steps.extend(script)
        agent.task_window('Inspect an interrupted return', mailbox_index='', transport='disconnected')
        return completed()

    def choice(action, **fields):
        return call('coding_session', action, action='work', task_id=ROOT,
                    work=dict(action=action, revision=card()['revision'], reason='Check original evidence', **fields))

    def read_parent(messages):
        return call('coding_agent', 'direct', action='poll', task_id=ROOT, agent_id=PARENT)

    def inspect(messages):
        if calls[-1].goal.startswith('linked-window:'):
            current = calls[-1]
            runner._alarms.verify_linked_resume(current)
            with patch.object(adapter, 'owner_stamp', return_value='different profile'):
                try:
                    runner._alarms.verify_linked_resume(current)
                except ValueError:
                    pass
                else:
                    raise AssertionError('Changed owner admitted')
        direct = feedback(messages, 'direct')
        assert RESULT in direct and 'linked-result:' in direct and key in direct, direct
        return status

    def finish(messages):
        detail = feedback(messages, 'status')
        assert key in detail and list(card()['results']) == [key], detail
        return choice('finish', results=[key], checks=[dict(key=key, detail=RESULT)], report_text=REPORT)

    def seal(messages):
        result = feedback(messages, 'finish')
        assert 'reporting' in result and card()['report']['delivery']['state'] == 'ready', result
        if calls[-1].goal.startswith('linked-window:'):
            runner._alarms.verify_linked_resume(calls[-1])
            alarm, = [t for t in tasks._load(strict=True) if t.get('opened_run_id') == calls[-1].run_id]
            with patch.object(tasks, 'claim_open', side_effect=AssertionError('Reporting timer claimed')):
                assert not runner._alarms.fire_linked(dict(alarm, status='focus_pending'), transport_status='disconnected')
        assert not sent()
        return end

    def proof(rid):
        item = card()['results'][key]
        # A crash can precede projection of 'shown'. Compare against the actual
        # first request/output pair in the old run, not the current projection.
        first = next(e for e in journal(rid) if e['kind'] == 'model_input')
        answer = next(e for e in journal(rid) if e['kind'] == 'model_output')
        assert item['settled'] == rid and item['shown'] == dict(
            run_id=rid, call_id=first['call_id'], sha256=first['result']['sha256'],
            output_sha256=answer['result']['sha256'])
        assert work_return.presentation_valid(manager, card(), key)
        assert list(item['publications']) == [publication]
        assert not card()['claim'] and not card().get('reconciliation')

    if initial:
        folder = forge.TASKS_DIR / ROOT
        unit = folder / 'agents' / PARENT
        nested = folder / 'agents' / CHILD
        request = dict(id=PARENT, task_id=ROOT, root=str(base), role='worker', created='2026-12-28T00:01:00Z')

        def issue(goal, _linked, **kw):
            proof, issued = _linked
            task = dict(id=ROOT, root=str(base), status='active', goal=goal, success_criteria=['proof'],
                        origin_chat=room, run_context={**calls[0].to_dict(), 'forge_task_id': ROOT})
            life.stamp(task, proof)
            write(folder / 'task.json', task)
            write(unit / 'request.json', request)
            issued['root'] = ROOT
            return ROOT

        def register(messages):
            assert ROOT in feedback(messages, 'start'), feedback(messages, 'start')
            return call('remind_self', 'subscribe', kind='wake', goal=MOVE,
                        after_forge_task=ROOT, after_forge_agent=PARENT)

        def armed(messages):
            result = feedback(messages, 'subscribe')
            assert json.JSONDecoder().raw_decode(result)[0]['wake_armed'] and len(card()['waits']) == 1, result
            return end

        accept = dict(action='accept', bounds='read', next_move=MOVE, report_required=True)
        steps.extend([call('coding_session', 'start', action='start', goal='check',
                           success_criteria=['proof'], work=accept), register, armed])
        path = base / 'memory/.control/desk_inbox/processed' / f'{STAMP.format(1)}__to__{room}.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# Alex\nCheck and report here.', encoding='utf8')
        with patch.object(forge, 'start', issue):
            runner._handle_note(path, runner._read_message(path), path.parent)
        assert completed() == card()['source_run']
        assert card()['report']['delivery']['state'] == 'owed'
        write(nested / 'request.json', dict(request, id=CHILD, parent_unit_id=PARENT))
        write(nested / 'result.json', dict(status='done', result=DIAGNOSTIC))
        assert work_receipts.lookup(base, ROOT, CHILD)['reason'] == 'nested_unit'
        result = dict(status='done', finished='2026-12-28T00:02:00Z', generation='a' * 32,
                      role='worker', result=RESULT)
        sha = write(unit / 'result.json', result)
        write(unit / 'checkpoint.json', dict(next_boundary='settled', task_id=ROOT, unit_id=PARENT,
              generation=result['generation'], request_sha256=work_receipts.lookup(base, ROOT, PARENT)['revision'],
              result_sha256=sha))
        event = events.emit('subagent_result', 'forge', subagents.normalize(
            ROOT, PARENT, result, request, result_sha256=sha), dedup_key=subagents.event_key(ROOT, PARENT))
        publication = event['id']
        key = work_receipts.resolve(base, event)['key']

        def diagnostic(messages):
            assert key in str(messages) and calls[-1].goal.startswith('forge-event: ' + ROOT + ' ')
            return call('coding_agent', 'nested', task_id=ROOT, action='poll', agent_id=CHILD)

        def early(messages):
            reply = feedback(messages, 'nested')
            assert DIAGNOSTIC in reply and 'linked-result:' not in reply, reply
            return call('end_turn', 'early', outcome='done')

        steps.append(diagnostic)
        if phase == 'normal':
            steps.extend([early, read_parent, inspect, finish, seal])
            pump()
            rid = completed()
            rows = journal(rid)
            assert sum(e['kind'] == 'work_exit_refused' for e in rows) == 1
            assert not any(e['kind'] == 'tool_uncertain_error' for e in rows)
            assert not any((e.get('metadata') or {}).get('linked_poll') for e in rows if e.get('call_id') == 'nested')
        else:
            # Reproduce the predecessor's exact failure *after* a genuine render.
            # Do not simulate recovery by modifying a saved event or manifest.
            poll = work_bridge.poll

            def interrupted(base, execution, ctx, tid, uid, render, **kw):
                assert uid == CHILD and DIAGNOSTIC in poll(base, execution, ctx, tid, uid, render, **kw)
                if phase == 'unrelated':
                    raise RuntimeError('unrelated failure during poll')
                raise life.Conflict('unconfirmed worker result during linked poll')

            with patch.object(work_bridge, 'poll', interrupted):
                pump()
            rid = completed('in_doubt')
            assert list(manager.outstanding_tools(rid)) == ['nested']
            assert card()['claim']['run_id'] == rid and card()['reconciliation']
            import run_resume
            error, = [e for e in journal(rid) if e['kind'] == 'tool_uncertain_error']
            cause = run_resume.read_full_result_bytes(manager, rid, error['result'])
            assert cause == (b'[tool_error RuntimeError] unrelated failure during poll' if phase == 'unrelated'
                             else b'[tool_error Conflict] unconfirmed worker result during linked poll'), cause
            assert not sent() and not linked_delivery.tick(adapter)
            write(saved, dict(rid=rid, key=key, publication=publication, journal=journal(rid)))
            return
    else:
        previous = json.loads(saved.read_bytes())
        rid, key, publication = (previous[k] for k in ('rid', 'key', 'publication'))
        if phase == 'recover':
            pump()
            assert manager.manifest(rid)['status'] == 'in_doubt' and journal(rid) == previous['journal']
            assert list(manager.outstanding_tools(rid)) == ['nested'] and not calls and not sent()
            window(call('reconcile_run', 'resolution', run_id=rid, call_id='nested', outcome='failed',
                        evidence='Observed failure after rendering the nested diagnostic'), end)
            assert manager.manifest(rid)['status'] == 'paused' and not manager.outstanding_tools(rid)
            repair = lambda messages: choice('reconcile', results=[])
            window(repair, end)
            assert card()['reconciliation'] and card()['claim']['run_id'] == rid
            window(call('reconcile_run', 'close', run_id=rid, close=True, reason='End interrupted return'), end)
            assert manager.manifest(rid)['status'] == 'cancelled'
            assert [e['to_status'] for e in journal(rid) if e['kind'] == 'status_changed'][-3:] == [
                'in_doubt', 'paused', 'cancelled']
            repaired = window(repair, call('end_turn', 'early', outcome='done'),
                              lambda messages: choice('continue', results=[], next_move=MOVE),
                              call('remind_self', 'clock', kind='linked_window', target=ROOT, when='in 0m', goal=MOVE), end)
            assert sum(e['kind'] == 'work_exit_refused' for e in journal(repaired)) == 1
            alarm, = tasks.due()
            assert alarm['kind'] == 'linked_window' and alarm['target'] == ROOT
            assert alarm['helene_origin']['owner_stamp'] == adapter.owner_stamp()
            assert alarm['linked']['origin']['run_id'] == repaired
            proof(rid)
            assert card()['report']['delivery']['state'] == 'owed' and not sent()
            assert journal(rid)[:len(previous['journal'])] == previous['journal']
            write(saved, dict(previous, journal=journal(rid)))
            return

        def rejected(messages):
            result = feedback(messages, 'finish')
            assert result.startswith('[work]') and not card()['report']['decision_revision'], result
            return choice('defer', results=[], automatic_return=False, next_move='Inspect the unrelated error')

        steps.extend([read_parent, inspect, finish, *([rejected, end] if phase == 'reject' else [seal])])
        runner._fire_due_tasks()
        sender = completed()
        assert manager.context(sender).goal.startswith('linked-window:' + ROOT + ' ')
        alarm, = [t for t in tasks._load(strict=True) if t.get('kind') == 'linked_window']
        assert alarm['status'] == 'done' and alarm['opened_run_id'] == sender
        assert any(e['kind'] == 'work_exit_subject' and e['source'] == 'alarm' and e['subject'] == ROOT
                   for e in journal(sender))
        assert manager.manifest(rid)['status'] == 'cancelled' and journal(rid) == previous['journal']
        runner._fire_due_tasks()
        assert not calls and not errors
        if phase == 'reject':
            assert card()['report']['delivery']['state'] == 'owed' and not linked_delivery.tick(adapter)
            assert not sent()
            return
        if phase == 'reset':
            from deskd import run_control
            path, request = run_control.request(base, rid, 'owner reset')
            assert run_control.read(path) == request and request['by'] == 'desk:owner'
            assert not linked_delivery.tick(adapter) and not sent()
            assert card()['report']['delivery']['state'] == 'ready'
            return

    proof(rid)
    assert not sent() and linked_delivery.tick(adapter) == 1
    pump()
    assert not calls and not errors and not linked_delivery.tick(adapter)
    assert not events.forge_publications(set())
    assert len([e for e in events._read_journal(strict=True) if e['kind'] == 'subagent_result']) == 1
    proof(rid)
    assert list(card()['results']) == [key] and card()['phase'] == 'done'
    assert sum(e['action'] == 'finish' for e in card()['history']) == 1
    outgoing, = sent()
    assert outgoing['outgoing'] and card()['report']['delivery'] == dict(state='accepted', receipt=dict(
        chat_id=room, message_id=outgoing['message_id'], delivery_key=outgoing['delivery_key']))
    if not initial:
        assert journal(rid) == previous['journal']


def run(*phases):
    with tempfile.TemporaryDirectory(prefix='linked-return-') as home:
        env = {k: v for k, v in os.environ.items() if k.upper() in (
            'PATH', 'WINDIR', 'SYSTEMROOT', 'SYSTEMDRIVE', 'PATHEXT', 'COMSPEC')}
        env.update({k: home for k in ('TEMP', 'TMP', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
                                      'PRAXIS_TEST_BASE', 'PRAXIS_BASE')})
        env.update(PYTHON_DOTENV_DISABLED='1', PRAXIS_TEST='1', PRAXIS_TEST_PERSIST_RUNS='1')
        for phase in phases:
            done = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--offline', phase],
                                  env=env, cwd=home, capture_output=True, timeout=180)
            if done.returncode:
                raise AssertionError(phase + ': ' + (done.stdout + done.stderr).decode('utf8', 'replace'))


def test_nested_poll_is_not_a_receipt():
    run('normal')


def test_interrupted_return_keeps_one_receipt_across_restarts():
    run('interrupt', 'recover', 'finish')


def test_unrelated_failure_cannot_release_an_interrupted_result():
    run('unrelated', 'recover', 'reject')


def test_reset_after_decision_still_holds_the_archive_write():
    run('interrupt', 'recover', 'reset')


if __name__ == '__main__':
    assert sys.argv[1] == '--offline' and Path.cwd().name.startswith('linked-return-')
    with patch('socket.socket.connect', side_effect=AssertionError('offline fixture')) as connect:
        exercise(Path.cwd().resolve(), sys.argv[2])
        connect.assert_not_called()
