"""One window note, two decisions. Restart the interpreter with the document on disk.

The provider is scripted; this tests the actual offers, tool results, durable runs,
case dispatch and receipt, not whether a model will choose to accept an errand.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
REQUEST = ('Когда пришлю смету, пересчитай и сообщи итог сюда. '
           'И отдельно проверь календарь, но только по моей команде.')
TOPIC = 'Кстати, как лучше назвать комнату?'
REPORT = 'По смете: 13 + 29 = 42.'
DATA = b'item,amount\npaper,13\nink,29\n'
STAMP = '20261226T10400000000{}Z'
DOCUMENT = f'memory/.control/desk_inbox/attachments/{STAMP.format(3)}/estimate.csv'


def call(name, key, **args):
    return dict(type='tool_use', name=name, id=key, input=args)


def feedback(messages, key):
    for message in reversed(messages):
        if isinstance(message['content'], list):
            for block in message['content']:
                if block.get('type') == 'tool_result' and block.get('tool_use_id') == key:
                    return block['content']
    raise AssertionError('Missing tool result ' + key)


def work_result(messages, key):
    # The loop can append a reminder after the structured hand response.
    row, _ = json.JSONDecoder().raw_decode(feedback(messages, key))
    assert row['ok'], row
    return row


def start(base, provider):
    # The modules freeze many roots on import. Pin the test sandbox AND its runs
    # before importing the edition, even when run inside a larger test battery.
    config = base / 'helene.json'
    cfg = dict(lang='en', agent=dict(frame_language='fr'), owner=dict(name='Alex'))
    if not config.exists():
        config.write_text(json.dumps(cfg), encoding='utf-8')
    os.environ.update(PYTHON_DOTENV_DISABLED='1', HELENE_CONFIG=str(config), HELENE_INBOX_SEALED='0',
                      PRAXIS_TEST='1', PRAXIS_BASE=str(base), PRAXIS_TEST_BASE=str(base),
                      PRAXIS_TEST_PERSIST_RUNS='1')
    sys.path[:0] = [str(ROOT / d) for d in ('helene/core', 'praxis', 'desk/localharness', 'desk')]
    import boot
    os.environ.update(boot.env_knobs(cfg))
    assert os.environ['PRAXIS_CONTINUITY'] == '1'
    import agent, memory_life, owner_context, owner_circle, owner_stop, runner, transport
    from localharness.continuity import Continuity
    from localharness.reflection import Reflection
    assert agent.BASE == memory_life.BASE == base and agent._runs().root == base / 'memory/runs'
    assert agent.frame_language.language() == 'fr'
    agent.llm.configured = lambda: True
    agent.llm.chat = provider
    owner_stop.configure(base)
    owner_stop.seed_file = lambda: base / 'seed-stop.json'
    owner_stop.client_file = lambda: base / 'owner-stop.json'
    owner_context.configure(memory_life, cfg, tree=base)
    runner._tree, runner._agent, runner._life = base, agent, memory_life
    runner._speaker = cfg['owner']['name']
    runner._desks = transport.Desks(base, runner._speaker, 'Hélène', memory_life=memory_life)
    runner._desk = runner._desks.default
    transport.install(agent, runner._desks)
    runner._continuity = Continuity(agent, runner._desks, config,
        lambda rid, room: runner._set_busy(True, rid, chat_id=room))
    runner._continuity.install()
    agent.OWNER_INPUT_DRAIN = runner._drain_owner_inputs
    runner._reflection = Reflection(base)
    runner._reflection.install(agent)
    # Exercise the actual file policy; do not provision an OS shell container.
    import fence
    from unittest.mock import patch
    platform = 'fence' if os.name == 'nt' else 'fence_macos' if sys.platform == 'darwin' else 'fence_posix'
    with patch(platform + '.Container', side_effect=OSError('no shell in this fixture')):
        fence.install(agent, base, cfg, config_path=config)
    assert agent.TOOL_IMPL['fs_read']._helene_fenced
    owner_circle.install_owner_identity(agent, owner_spoke=lambda: runner._owner_words[0])
    assert runner._bot is None
    return runner


def exercise(base, phase):
    seen, errors = [], []
    responses = []

    def provider(*args, messages, tools, **kwargs):
        current = agent.run_context.current_run(required=True)
        seen.append((current, str(messages)))
        try:
            response = responses.pop(0)
            blocks = response(messages) if callable(response) else response
            names = [t['name'] for t in tools]
            if current.work_id:
                assert not set(names) & agent.work_cases.DIRECT_OUTPUT, names
                close = next(t['input_schema'] for t in tools if t['name'] == 'task_control')
                assert close['properties']['action']['enum'] == ['done'] and 'evidence' in close['required']
                # The delayed-call and nested routes also check at invocation.
                for tool in ('send_message', 'send_file', 'narrate'):
                    try:
                        agent.work_cases.boundary(current, (tool, {'to': 'window'}, 'other'))
                    except ValueError as exc:
                        assert str(exc) == 'case_private_return'
                    else:
                        raise AssertionError(tool)
            else:
                assert 'send_message' in names
            for block in blocks:
                assert names.count(block['name']) == 1, (block['name'], names)
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=blocks)
        except Exception as exc:
            errors.append(repr(exc))  # runner can convert failures into window notices
            raise

    runner = start(base, provider)
    import agent, work_store
    from deskd import rooms
    processed = base / 'memory/.control/desk_inbox/processed'
    processed.mkdir(parents=True, exist_ok=True)
    room = (rooms.create(base, 'Заказы')['peer_id'] if phase == 'chat' else next(iter(rooms.load(base))))
    desk = runner._desks.get(room)

    def note(number, body):
        path = processed / f'{STAMP.format(number)}__to__{room}.md'
        path.write_text('# Alex\n' + body, encoding='utf-8')
        runner._handle_note(path, runner._read_message(path), processed)
        assert not errors and not responses, (errors, responses, desk.rows())
        ack = path.with_suffix('.md.done')
        assert ack.exists()
        return ack

    def cards():
        rows = [work_store.card(wid) for wid in work_store.task_ids(include_cases=True)
                if wid.startswith('case-')]
        assert len(rows) == 2, rows
        return {r['continuity']['slot']: r for r in rows}

    def visible():
        from deskd import readers, work_status
        from unittest.mock import patch
        with patch.object(readers, 'config_path', return_value=base / 'helene.json'):
            result = work_status.snapshot(base, {'cards': (0, '')}, 40)['cards']
        assert not result['incomplete'] and REPORT not in str(result), result
        assert all(item['chat_id'] == room for item in result['items'])
        return {item['id'] for item in result['items']}

    def accept(prefix):
        return [call('work', prefix + slot, action='accept', slot=slot, goal=goal,
                     next_move=step, wait_for=wait, report_required=True,
                     **({'reason': 'Only on explicit request'} if wait == 'manual' else {}))
                for slot, goal, step, wait in [('cost', 'Сверить смету', 'Сложить суммы', 'document'),
                                                ('dates', 'Сверить календарь', 'Найти накладки', 'manual')]]

    def end(messages):
        return [call('end_turn', 'end-chat', outcome='done')]

    def accepted(prefix):
        def check(messages):
            for slot, row in cards().items():
                assert work_result(messages, prefix + slot)['id'] == row['id']
            return end(messages)
        return check

    if phase == 'chat':
        responses.extend([accept('first-'), accepted('first-')])
        ack = note(1, REQUEST)
        assert REQUEST in seen[0][1]
        origin = seen[0][0]
        assert origin.kind == 'chat_turn' and agent._runs().manifest(origin.run_id)['status'] == 'done'
        original = cards()
        assert visible() == {r['id'] for r in original.values()}
        for slot, row in original.items():
            source = row['continuity']['source']
            assert source['run_id'] == origin.run_id and source['call_id'] == 'first-' + slot
            assert source['owner_stamp'] == runner._continuity.owner_stamp()
            assert source['chat_id'] == room and source['ingress_id'] == 'note:' + ack.name.split('.')[0]
            assert row['status'] == 'waiting' and not row['run_ids']
            assert row['continuity']['report_required'] is True

        # Lost the processed ACK after both acceptances: new run and new call IDs,
        # same note and slots. A third case or a rejected retry are both wrong.
        ack.unlink()
        responses.extend([accept('retry-'), accepted('retry-')])
        assert runner._replay_unclaimed_notes(processed) == [ack.name.removesuffix('.done')]
        assert not errors and not responses and seen[2][0].run_id != origin.run_id, errors
        assert cards() == original
        assert sum(r['text'] == REQUEST for r in desk.rows()) == 1

        def check_agenda(messages):
            agenda = feedback(messages, 'agenda')
            assert all(row['id'] in agenda for row in original.values()), agenda
            return end(messages)

        responses.extend([[call('my_agenda', 'agenda', view='work')], check_agenda])
        note(2, TOPIC)
        frame = seen[-2][1]
        assert TOPIC in frame, frame[-1000:]
        assert 'work_frame' in frame and all(row['id'] in frame for row in original.values())
        runner._cases_due()
        assert not errors and len(seen) == 6 and cards() == original, errors
        file = base / DOCUMENT
        file.parent.mkdir(parents=True)
        file.write_bytes(DATA)
        responses.append(end)
        note(3, f'Вот смета.\n\n[вложения]\n- attachments/{STAMP.format(3)}/estimate.csv · text/csv · {len(DATA)}')
        waiting = cards()['cost']
        assert 'estimate.csv' in seen[-1][1] and not waiting['run_ids']
        assert agent._runs().manifest(seen[-1][0].run_id)['status'] == 'done'
        assert cards()['dates'] == original['dates']
        document, = waiting['continuity']['event']['documents']
        assert document['path'] == DOCUMENT and document['sha256'] == hashlib.sha256(DATA).hexdigest()
        return

    original = cards()
    wid = original['cost']['id']
    assert not original['cost']['run_ids']
    copy_path = f'memory/work/tasks/{wid}/files/{STAMP.format(3)}/estimate.csv'
    digest = hashlib.sha256(DATA).hexdigest()

    def inspect(messages):
        # The original inbox is deliberately not readable by the file hand.
        # Use the copy advertised by the return, not a test-side path to the original.
        assert copy_path in str(messages) and digest in str(messages), str(messages)[-1500:]
        return [call('work', 'inspect', action='show', work_id=wid),
                call('fs_read', 'read', path=copy_path)]

    def decide(messages):
        result = feedback(messages, 'read')
        assert 'paper,13' in result and 'ink,29' in result and digest in result, result
        row = work_result(messages, 'inspect')
        assert row['id'] == wid
        return [call('work', 'finish', action='finish', work_id=wid, revision=row['revision'],
                     evidence='estimate.csv: paper 13, ink 29', report_text=REPORT)]

    def close(messages):
        draft = work_result(messages, 'finish')
        assert draft['status'] == 'verifying' and draft['continuity']['report']['state'] == 'ready'
        assert not any(r['text'] == REPORT for r in desk.rows())
        return [call('task_control', 'close', action='done', evidence='estimate.csv: 13 + 29 = 42')]

    responses.extend([inspect, decide, close])
    for _ in range(4):
        runner._cases_due()
    assert not errors and not responses, (errors, responses, cards()['cost']['status'])
    current, first = seen[0]
    assert current.kind == 'task_window' and current.work_id == wid and not current.work_alarm_id
    assert {ctx.run_id for ctx, _ in seen} == {current.run_id}
    assert agent._runs().manifest(current.run_id)['status'] == 'done'
    assert wid in first and (base / copy_path).read_bytes() == DATA
    final = cards()
    assert visible() == {original['dates']['id']}
    assert final['dates'] == original['dates'] and final['dates']['continuity']['wait_for'] == 'manual'
    row = final['cost']
    assert row['status'] == 'done' and row['run_ids'] == [current.run_id]
    report = row['continuity']['report']
    assert report['state'] == 'accepted' and report['text'] == REPORT
    receipt = report['receipt']
    outgoing = [r for r in desk.rows() if r.get('outgoing') and not r.get('system')]
    assert [r['text'] for r in outgoing] == [REPORT]
    assert receipt['chat_id'] == room and receipt['message_id'] == outgoing[0]['message_id']
    assert receipt['delivery_key'] == outgoing[0]['delivery_key']
    assert not runner._desks.default.rows()


class TwoErrands(unittest.TestCase):
    def test_document_returns_to_its_room_once_while_calendar_waits(self):
        with tempfile.TemporaryDirectory(prefix='two-errands-') as profile:
            for phase in ('chat', 'restart'):
                result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                         '--offline', phase], cwd=profile, capture_output=True, timeout=90)
                self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--offline']:
        from unittest.mock import patch
        assert Path.cwd().name.startswith('two-errands-') and sys.argv[2] in ('chat', 'restart')
        with patch('socket.socket.connect', side_effect=AssertionError('offline fixture')) as connect:
            exercise(Path.cwd().resolve(), sys.argv[2])
            connect.assert_not_called()
    else:
        unittest.main()
