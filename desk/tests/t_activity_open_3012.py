"""Ordinary voice turns search an earlier, real model input. Both wire ends are offline."""
import base64
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


NEEDLE = 'янтарный мост 3012'
PRIVATE = 'Точное время: 07:43 — quai numéro 六.'
PEER = -1001733


def exercise(base):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from t_two_errands_2612 import STAMP, call, feedback, start, work_result

    cfg = dict(lang='en', agent=dict(frame_language='fr'), owner=dict(name='Alex'),
               telegram=dict(bot_token='fixture', owner_id='11', allow_from='listed', allowed_ids=['22']))
    (base / 'helene.json').write_text(json.dumps(cfg), encoding='utf-8')
    steps, runs, errors, sent = [], [], [], []

    def provider(role, *, messages, tools, **kwargs):
        try:
            ctx = agent.run_context.current_run(required=True)
            assert role == 'voice' and ctx.kind == 'chat_turn'
            runs.append(ctx)
            step = steps.pop(0)
            block = step(messages) if callable(step) else step
            names = [t['name'] for t in tools]
            assert names.count(block['name']) == 1, (block['name'], names)
            channel = agent._TURN_CHANNEL.get()
            if ctx.origin_chat_id == str(PEER):
                assert not channel.is_dm and not channel.owner and channel.principal_id == '22'
                if step is not check:
                    assert PRIVATE not in str((messages, tools, kwargs))
                if len(runs) == 1:
                    assert NEEDLE not in str((messages, tools, kwargs))
            else:
                assert channel.owner and channel.is_dm
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[block])
        except Exception as exc:
            errors.append(repr(exc))  # runner can turn provider exceptions into notices
            raise

    runner = start(base, provider)
    import activity_service, agent, botapi, memory_life as life
    from deskd import rooms
    from test_activity_ram import wait_for
    manager = agent._runs()
    processed = base / 'memory/.control/desk_inbox/processed'
    processed.mkdir(parents=True, exist_ok=True)

    def window(n, room, text):
        note = processed / f'{STAMP.format(n)}__to__{room}.md'
        note.write_text('# Alex\n' + text, encoding='utf-8')
        runner._handle_note(note, runner._read_message(note), processed)
        assert note.with_suffix('.md.done').exists(), errors
        return completed(room)

    def completed(room):
        assert not errors and not steps and runs, (errors, steps)
        rid, = {ctx.run_id for ctx in runs}
        assert {ctx.origin_chat_id for ctx in runs} == {room}
        assert manager.manifest(rid)['status'] == 'done'
        runs.clear()
        return rid

    def telegram(method, **params):
        if method == 'getMe':
            return {'id': 99, 'username': 'fixture_bot'}
        if method != 'sendChatAction':
            sent.append((method, params))
        return True

    with patch.object(botapi.BotClient, 'from_config', return_value=SimpleNamespace(call=telegram)):
        runner._bot = bot = botapi.BotTransport(agent, base, life, cfg)
    runner._continuity.telegram = lambda: bot
    bot.refresh_identity()
    botapi.install(agent, runner._desks, bot)

    def group(mid):
        bot._ingest({'message': {'message_id': mid, 'date': 1798100000 + mid,
                     'chat': {'id': PEER, 'type': 'supergroup', 'title': 'Forum'},
                     'from': {'id': 22, 'first_name': 'Alice'}, 'text': f'@fixture_bot Question {mid}?'}})
        assert bot.pop_pending() == str(PEER)
        runner.handle_bot(str(PEER))
        return completed(str(PEER))

    end = call('end_turn', 'close', outcome='done')
    steps.append(end)
    source = window(1, rooms.create(base, 'Archive')['peer_id'], 'Notes. ' * 150 + NEEDLE + ': ' + PRIVATE)
    saved, = [e for e in manager.iter_events(source) if e['kind'] == 'model_input']
    assert NEEDLE not in str(saved)  # not even in the journal's inline preview
    ref = saved['result']
    path = manager.path(source) / ref['path']
    body = path.read_bytes()
    assert PRIVATE in str(json.loads(body)['messages']) and body.index(NEEDLE.encode()) > 512
    digest = hashlib.sha256(body).hexdigest()
    assert digest == ref['sha256']

    # Search by contents, not a known run, file, chat, or result ID. The result
    # reader needs a byte position, not the character position in this UTF-8 JSON.
    query = f"""SELECT s.run_id, s.result_id, s.body_sha256,
                  instr(CAST(original(f.record_id) AS BLOB),CAST('{NEEDLE}' AS BLOB))-1
                FROM step s JOIN run_file f USING(bucket,run_id,body_path,result_id)
                WHERE s.kind='model_input' AND f.kind='result'
                  AND instr(json_extract(original(f.record_id),'$.messages'),'{NEEDLE}')>0
                ORDER BY s.at,s.seq LIMIT 1"""

    def search(messages):
        refusal = json.JSONDecoder().raw_decode(feedback(messages, 'write'))[0]
        assert not refusal['ok'] and refusal['reason'] == 'sql', refusal
        return call('activity_sql', 'find', action='sql', query=query)

    def open_hit(messages):
        (rid, result_id, sha, offset), = work_result(messages, 'find')['rows']
        assert (rid, result_id, sha, offset) == (source, ref['result_id'], digest, body.index(NEEDLE.encode()))
        return call('activity_sql', 'read', action='result', run_id=rid, result_id=result_id, offset=offset)

    def check(messages):
        page = work_result(messages, 'read')
        assert page['sha256'] == digest and page['text'].startswith(NEEDLE + ': ' + PRIVATE)
        assert base64.b64decode(page['data_base64']) == body[page['offset']:page['next_offset']]
        return end

    def lookup():
        steps.extend([call('activity_sql', 'write', action='sql',
                           query="DELETE FROM step WHERE kind='model_input' RETURNING run_id"),
                      search, open_hit, check])

    with activity_service.running(base) as client:
        wait_for(client)
        lookup()
        window(2, rooms.create(base, 'Lookup')['peer_id'], 'Find an old request.')
        lookup()
        group_run = group(31)
        tapes = [e['result']['result_id'] for e in manager.iter_events(group_run)
                 if e['kind'] == 'model_input']
        assert len(tapes) == 4
        assert 'projection' not in manager.read_result(group_run, tapes[0], include_projection=True)
        assert manager.read_result(group_run, tapes[-1], include_projection=True)['projection'] == 'desk'
        # The private result reached the model only on explicit read. No text
        # should go out on the wire, into the group tape or into the next turn.
        steps.append(end)
        group(32)
        assert not sent and PRIVATE not in str(bot.rooms.lines(str(PEER)))
        assert path.read_bytes() == body


class OpenActivity(unittest.TestCase):
    def test_window_and_non_owner_group_can_query_but_do_not_publish_history(self):
        with tempfile.TemporaryDirectory(prefix='open-sql-') as tmp:
            proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                   '--offline'], cwd=tmp, capture_output=True, timeout=180)
            self.assertEqual(proc.returncode, 0, (proc.stdout + proc.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:] == ['--offline']:
        assert Path.cwd().name.startswith('open-sql-')
        connect = socket.socket.connect
        def local(sock, address):
            if isinstance(address, tuple) and address[0] in ('127.0.0.1', '::1'):  # Windows socketpair
                return connect(sock, address)
            raise AssertionError('external network forbidden')
        with patch('socket.socket.connect', local):
            exercise(Path.cwd().resolve())
    else:
        unittest.main()
