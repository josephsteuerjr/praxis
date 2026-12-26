"""Private case closes across a process loss without re-authoring or re-sending."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class PowerLoss(BaseException):
    pass


def exercise(base, mode, hand, stage):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from t_two_errands_2612 import start, call, work_result, STAMP

    requests = []

    def provider(*args, messages, tools, **kwargs):
        ctx = agent.run_context.current_run(required=True)
        requests.append(ctx)
        if len(requests) == 1:
            block = call('work', 'accept', action='accept', goal='Recheck total', next_move='Add',
                         wait_for='ready', report_required=True)
        elif len(requests) == 2:
            assert work_result(messages, 'accept')['status'] == 'ready'
            block = call('end_turn', 'end-chat', outcome='done')
        elif len(requests) == 3:
            row = work_store.card(ctx.work_id)
            block = call('work', 'decide', action='finish', work_id=row['id'], revision=row['revision'],
                         evidence='13 + 29', report_text='Total: 42.')
        elif len(requests) == 4:
            assert work_result(messages, 'decide')['status'] == 'verifying'
            block = (call('end_turn', 'close', outcome='done', note='Closed privately') if hand == 'end_turn'
                     else call('task_control', 'close', action='done', evidence='Checked total'))
        else:
            raise AssertionError('Extra model request')
        assert block['name'] in {tool['name'] for tool in tools}, (hand, [t['name'] for t in tools])
        blocks = [block]
        if len(requests) == 4 and stage == 'mixed':
            blocks.append(call('end_turn', 'refused', outcome='wait'))  # missing note
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=blocks)

    runner = start(base, provider)
    import agent, work_store, run_resume
    from localharness import case_dispatch
    manager = agent._runs()
    if mode == 'interrupt':
        folder = base / 'memory/.control/desk_inbox/processed'
        folder.mkdir(parents=True, exist_ok=True)
        note = folder / (STAMP.format(1) + '.md')
        note.write_text('# Alex\nCheck and report the total.', encoding='utf-8')
        runner._handle_note(note, runner._read_message(note), folder)
        assert len(requests) == 2 and manager.context(requests[0].run_id).status == 'done'
        seam = '_finish_durable_run' if stage == 'checkpoint' else '_persist_tool_loop_checkpoint'
        original = getattr(agent, seam)

        def interrupt(*args, **kw):
            if len(requests) == 4:
                raise PowerLoss()
            return original(*args, **kw)

        with patch.object(agent, seam, side_effect=interrupt):
            try:
                case_dispatch.tick(runner._continuity)
            except PowerLoss:
                pass
            else:
                raise AssertionError(('No interruption', requests))
        assert len(requests) == 4 and requests[-1].run_id == requests[-2].run_id
    wid, = work_store.task_ids(include_cases=True)
    row = work_store.card(wid)
    rid, = row['run_ids']
    ctx = manager.context(rid)
    assert ctx.status == 'running' and ctx.work_id == wid and not run_resume.is_hourly_self_run(ctx)
    assert row['status'] == 'verifying' and row['continuity']['decided_by'] == rid
    assert row['continuity']['report'] == {'state': 'ready', 'text': 'Total: 42.'}
    events = manager.events(rid, strict=True)
    close, = [r for r in events if r['kind'] == 'tool_result' and r['call_id'] == 'close']
    assert close['name'] == hand and close['metadata']['outcome'] == 'ok', close
    if stage == 'mixed':
        rejected, = [e for e in events if e['kind'] == 'tool_result' and e['call_id'] == 'refused']
        assert rejected['metadata']['outcome'] == 'refused', rejected
    assert any(r['kind'] == 'run_checkpoint' and r['seq'] > close['seq'] for r in events) == (stage == 'checkpoint')
    if mode == 'interrupt':
        return
    if stage == 'bad_receipt':
        close['metadata']['target'] = 'wait'
        (manager.path(rid) / 'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events), encoding='utf-8')
    assert manager.recover(run_ids=[rid])[0]['to'] == 'paused'
    with patch.object(agent, '_observed_tool_call', side_effect=AssertionError('Hand replay')) as tool, \
            patch.object(agent, 'run_delivery_started', side_effect=AssertionError('Direct delivery')) as send, \
            patch.object(agent.llm, 'chat', side_effect=AssertionError('Model replay')) as model:
        result = agent.resume_durable_run(rid)
        model.assert_not_called()
        tool.assert_not_called()
        send.assert_not_called()
    assert work_store.card(wid) == row
    if stage == 'bad_receipt':
        assert result['plan_kind'] == 'blocked' and not result['lease_acquired'], result
        assert manager.context(rid).status == 'paused'
        return
    expected = 'checkpoint_control' if stage == 'checkpoint' else 'replay_model_tool_response'
    assert (result['plan_kind'], result['status']) == (expected, 'completed'), result
    assert manager.context(rid).status == 'done'
    tail = [e for e in manager.events(rid, strict=True) if e['kind'] == 'status_changed']
    assert [e['to_status'] for e in tail] == ['running', 'paused', 'running', 'done']
    details = tail[-1].get('details') or {}
    assert 'hourly_end_turn' not in details
    if hand == 'task_control':
        assert details['task_control'] == {'action': 'done', 'evidence': 'Checked total'}
    for _ in range(2):
        runner._cases_due()
    assert not requests
    assert work_store.card(wid)['continuity']['report']['state'] == 'accepted'
    assert [r['text'] for r in runner._desks.default.rows() if r.get('outgoing') and not r.get('system')] == ['Total: 42.']


class CaseClosing(unittest.TestCase):
    def test_cold_restart(self):
        for tool, stage in [('end_turn', 'receipt'), ('end_turn', 'checkpoint'),
                            ('task_control', 'receipt'), ('task_control', 'checkpoint'),
                            ('end_turn', 'bad_receipt'), ('end_turn', 'mixed')]:
            with self.subTest(hand=tool, stage=stage), tempfile.TemporaryDirectory(prefix='case-close-') as profile:
                for mode in ('interrupt', 'restart'):
                    result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                             '--offline', mode, tool, stage], cwd=profile, capture_output=True, timeout=90)
                    self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--offline']:
        assert Path.cwd().name.startswith('case-close-')
        with patch('socket.socket.connect', side_effect=AssertionError('offline fixture')) as connect:
            exercise(Path.cwd().resolve(), *sys.argv[2:])
            connect.assert_not_called()
    else:
        unittest.main()
