"""Personal desk: a real hour and a separately booted return. No network or model."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from t_two_errands_2612 import call, start, work_result


MARK = 'private-lilacs-984'
PLACES = [{'source': 'notebook', 'text': MARK, 'author': 'self'},
          {'source': 'margin', 'text': 'violet'}]


def exercise(base, phase):
    seen, errors, steps = [], [], []

    def provider(*args, messages, tools, **kwargs):
        ctx = agent.run_context.current_run(required=True)
        seen.append(ctx)
        try:
            by_name = {t['name']: t['input_schema']['properties'] for t in tools}
            if ctx.work_id:
                assert not set(by_name).intersection(agent.work_cases.DIRECT_OUTPUT)
                assert 'leave' not in by_name['work']['action']['enum']
            elif ctx.hourly_pulse_id:
                assert 'leave' in by_name['work']['action']['enum']
            else:
                assert 'leave' not in by_name.get('work', {}).get('action', {}).get('enum', [])
                assert MARK not in str((messages, kwargs))
            blocks = steps.pop(0)(messages)
            assert all(b['name'] in by_name for b in blocks)
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=blocks)
        except Exception as exc:
            errors.append(repr(exc))
            raise

    runner = start(base, provider)
    import agent, heartbeat, work_desk, work_store
    runner._continuity.desk_ready = runner._desk_ready
    heartbeat.hour_in = lambda *_: False
    import appetite
    appetite.background_hold = lambda: False
    runner._reflection.set(True)

    def close(_):
        return [call('task_control', 'closed', action='done', evidence='Checked both places.')]

    if phase == 'hour':
        def leave(_):
            return [call('work', k, action='leave', slot=k, label=MARK + k, places=PLACES,
                         **opts) for k, opts in [('first', {'wait_for': 'ready'}), ('later', {
                             'wait_for': 'time', 'when': '2099-06-01T00:00:00Z'})]]

        def verify(messages):
            for k in ('first', 'later'):
                assert work_desk.is_desk(work_result(messages, k)['id'])
            return close(messages)

        steps.extend([leave, verify])
        runner._reflection_tick()
        assert not errors and not steps and seen, (errors, steps)
        assert agent._runs().manifest(seen[0].run_id)['status'] == 'done'
        assert len(work_desk.rows()) == 2
        return

    first, later = sorted(work_desk.rows(), key=lambda r: r['continuity']['desk']['label'])
    if phase == 'interrupt':
        class Loss(BaseException):
            pass
        steps.append(lambda _: [call('end_turn', 'end-only', outcome='done')])
        with patch.object(agent, '_finish_durable_run', side_effect=Loss):
            try:
                runner._cases_due()
            except Loss:
                pass
            else:
                raise AssertionError('No loss on the closing checkpoint')
        assert not errors and not steps and len(seen) == 1
        return
    if phase == 'recover':
        rid, = first['run_ids']
        manager = agent._runs()
        assert manager.recover(run_ids=[rid])[0]['to'] == 'paused'
        result = agent.resume_durable_run(rid)
        assert manager.context(rid).status == 'done', result
        runner._set_busy(False)
        runner._cases_due()
        assert work_desk.card(first['id'])['status'] == 'blocked'
        assert not seen and work_desk.card(later['id']) == later
        return
    wid = first['id']
    assert not set(work_store.task_ids(include_cases=True)).intersection([wid, later['id']])
    runner._reflection.set(False)
    runner._cases_due()
    assert not seen
    runner._reflection.set(True)
    inbox = base / 'memory/.control/desk_inbox'
    processed = inbox / 'processed'
    processed.mkdir(parents=True, exist_ok=True)
    note = inbox / '20261226T174000000001Z.md'
    note.write_text('# Alex\nOther topic', encoding='utf-8')
    runner._cases_due()
    assert not seen
    target = note.rename(processed / note.name)
    steps.append(lambda _: [call('end_turn', 'chat', outcome='done')])
    runner._handle_note(target, runner._read_message(target), processed)
    assert not errors and not steps and seen and not seen[-1].work_id, (errors, steps)
    seen.clear()

    def show(messages):
        assert wid in str(messages) and MARK not in str(messages)
        return [call('work', 'read', action='show', work_id=wid)]

    def finish(messages):
        read = work_result(messages, 'read')
        assert [p['text'] for p in read['places']] == [MARK, 'violet']
        return [call('work', 'finish', action='finish', work_id=wid,
                     revision=read['revision'], evidence='Read both entries')]

    def check(messages):
        assert work_result(messages, 'finish')['status'] == 'done'
        return close(messages)

    steps.extend([show, finish, check])
    for _ in range(3):
        runner._cases_due()
    assert not errors and not steps and seen, (errors, steps)
    assert all(c.work_id == wid and c.run_id == seen[0].run_id for c in seen)
    assert agent._runs().manifest(seen[0].run_id)['status'] == 'done'
    assert work_desk.card(wid)['run_ids'] == [seen[0].run_id]
    assert work_desk.rows() == [later]
    assert MARK not in str(runner._desks.default.rows())


class PersonalDesk(unittest.TestCase):
    def test_end_turn_recovers_without_inventing_a_decision(self):
        self.run_phases(('hour', 'interrupt', 'recover'))

    def test_private_hour_restart_and_return(self):
        self.run_phases(('hour', 'restart'))

    def run_phases(self, phases):
        with tempfile.TemporaryDirectory(prefix='desk-w5-') as profile:
            for phase in phases:
                result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                         '--offline', phase], cwd=profile, capture_output=True, timeout=90)
                self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--offline']:
        assert Path.cwd().name.startswith('desk-w5-') and sys.argv[2] in ('hour', 'restart', 'interrupt', 'recover')
        with patch('socket.socket.connect', side_effect=AssertionError('offline')) as connect:
            exercise(Path.cwd().resolve(), sys.argv[2])
            connect.assert_not_called()
    else:
        unittest.main()
