"""A forum topic is folded by the voice turn itself, never by the test.

The wire endpoints are synthetic. Use real Telegram ingress, source binding,
runner history, tool loop, publication and the next model inputs on disk.
"""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


PEER = -1001777
ROOM = f'{PEER}__topic__37'
OTHER = f'{PEER}__topic__41'
SIBLING = 'Only in the second topic: yellow boat.'
PREVIOUS = 'Le premier rendez-vous est en juin. ' * 90 + 'Первую дату ещё уточним.'
SUMMARY = 'В июне решили ехать через Лион. Пересадка не подтверждена. 旅程待定。'
ANSWER = 'Проверю пересадку в Лионе.'
REVISION = 'Revised departure: Strasbourg.'
LEADING = 'Before the episode: ticket office.'
TRAILING = 'After the episode: bicycle.'
EPISODE = {mid: f'Leg-{mid}: ' + 'été 港 ' * 540 + f'fin-{mid}' for mid in range(104, 117, 2)}
EPISODE[110] = 'Je cherche un autre itinéraire.'  # an earlier message from this very account


def exercise(base, phase):
    # Embedded Windows Python uses a ._pth file; it omits the script directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from t_two_errands_2612 import ROOT, start, call, feedback

    # With Telegram enabled the edition also enables KEAT for the owner's DM.
    # Keep those production defaults while a different speaker wakes the group.
    cfg = {'lang': 'en', 'agent': {'frame_language': 'fr'}, 'owner': {'name': 'Alex'},
           'telegram': {'bot_token': 'fixture', 'owner_id': '11',
                        'allow_from': 'listed', 'allowed_ids': ['22']}}
    if phase == 'fold':
        (base / 'helene.json').write_text(json.dumps(cfg), encoding='utf-8')
    sys.path[:0] = [str(ROOT / 'desk/localharness'), str(ROOT / 'desk')]
    import boot
    os.environ.update(boot.env_knobs(cfg, base))
    # Scale down the thresholds, not the tool payload. Numbering is sparse;
    # six long Telegram messages together exceed the ordinary inline limit.
    os.environ.update(PRAXIS_ROOM_ORIENTATION='off', PRAXIS_GROUP_HOT_LO='3',
                      PRAXIS_GROUP_HOT_HI='6', PRAXIS_GROUP_HOT_HARD_HI='10')
    seen, steps, sent, failures = [], [], [], []

    def client(method, **params):
        if method == 'getMe':
            return {'id': 99, 'username': 'fixture_bot'}
        if method == 'sendChatAction':
            return True
        sent.append((method, params))
        return {'message_id': 121, 'date': 1798100121}

    def provider(role, *, messages, tools, **kwargs):
        try:
            ctx = agent.run_context.current_run(required=True)
            assert role == 'voice' and ctx.kind == 'chat_turn'
            names = [t['name'] for t in tools]
            for name in ('compact_prepare', 'compact_write', 'end_turn', 'reply'):
                assert names.count(name) == 1, (name, names)
            assert 'memory_compact' not in names
            seen.append((ctx.run_id, copy.deepcopy(messages)))
            step = steps.pop(0)
            block = step(messages) if callable(step) else step
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[block])
        except Exception as exc:
            failures.append(repr(exc))  # a failed provider call can become a failed envelope
            raise

    runner = start(base, provider)  # en UI, fr frame, edition overlay, private test profile
    import agent, botapi, memory_life as life
    assert os.environ['PRAXIS_KEAT'] == 'serve' and os.environ['PRAXIS_KEAT_CAPTURE'] == 'on'
    runner._continuity.telegram = lambda: runner._bot
    with patch.object(botapi.BotClient, 'from_config', return_value=SimpleNamespace(call=client)):
        runner._bot = bot = botapi.BotTransport(agent, base, life, cfg)
    bot.refresh_identity()
    botapi.install(agent, runner._desks, bot)

    def feed(mid, text, *, topic=37, own=False, edit=False, peer=PEER):
        message = {'message_id': mid, 'date': 1798100000 + mid, 'text': text,
                   'chat': {'id': peer, 'type': 'supergroup', 'title': 'Voyage'},
                   'is_topic_message': True, 'message_thread_id': topic,
                   'from': bot.me if own else {'id': 22, 'first_name': 'Alice'}}
        if edit:
            message['edit_date'] = 1798100123
        bot._ingest({'edited_message' if edit else 'message': message, '_outgoing': own})

    def turn(mid, *script, topic=37):
        room = f'{PEER}__topic__{topic}'
        feed(mid, f'@fixture_bot Question-{mid}?', topic=topic)
        assert bot.pop_pending() == room
        before = len(seen)
        steps.extend([*script, call('end_turn', f'end-{mid}', outcome='done')])
        runner.handle_bot(room)
        assert not failures and not steps, (failures, steps)
        runs = {rid for rid, _ in seen[before:]}
        rid, = runs
        assert agent._runs().manifest(rid)['status'] == 'done'
        assert not bot.inputs.items
        return [messages for _, messages in seen[before:]]

    def result(messages, key):
        # Only decode the actual model-facing block; a ResultRef can follow it.
        raw = feedback(messages, key)
        row, _ = json.JSONDecoder().raw_decode(raw.lstrip())
        assert row['ok'], row
        return row

    def write(key, text):
        def after_read(messages):
            draft = result(messages, key)
            return call('compact_write', 'write-' + key, snapshot=draft['snapshot'], text=text)
        return after_read

    if phase == 'fold':
        # The pair must be available before the first threshold and before an
        # assistant role exists. The second fold must merge this exact recap.
        seed = turn(101, call('compact_prepare', 'seed', from_id=101, to_id=101),
                    write('seed', PREVIOUS))
        assert result(seed[1], 'seed')['previous'] is None
        prior = result(seed[2], 'write-seed')['compact_id']
        feed(102, LEADING)
        # Message numbers are unique within a supergroup, not across peers.
        feed(108, 'Other peer, same topic and number.', peer=PEER - 1)
        for mid, body in EPISODE.items():
            feed(mid, body, own=mid == 110)
            if mid == 106:
                feed(107, SIBLING, topic=41)
        feed(118, TRAILING)
        frames = turn(120, call('reply', 'say', text=ANSWER, reply_to=f'{PEER}#topic:37/120'),
                      call('compact_prepare', 'read', from_id=104, to_id=116), write('read', SUMMARY))
        assert sent == [('sendMessage', {'chat_id': str(PEER), 'message_thread_id': 37,
                       'text': ANSWER, 'reply_parameters': {'message_id': 120,
                                                           'allow_sending_without_reply': False}})], sent
        original = frames[0]
        assert all(frame[:len(original)] == original for frame in frames[1:])
        visible = str(original)
        assert 'Other peer, same topic and number.' not in visible
        assert bot.rooms.lines(f'{PEER - 1}__topic__37') == ['Alice: Other peer, same topic and number.']
        assert SIBLING not in visible and all(body in visible for body in EPISODE.values())
        # The proposed prefix differs from the author's preferred interval.
        assert 'compact_prepare(from_id=102, to_id=114)' in visible
        assert visible.count('▸#') == 7 and '▸#102' in visible and '▸#116' not in visible
        assert agent.frame_language.text('group_guide.hard') in visible
        assert agent.frame_language.text('group_guide.begin') in visible
        assert agent.frame_language.text('group_guide.end') in visible
        draft = result(frames[2], 'read')
        assert draft['previous']['recap'] == PREVIOUS
        assert [r['id'] for r in draft['messages']] == list(EPISODE)
        assert [r['line'] for r in draft['messages']] == [
            body if mid == 110 else 'Alice: ' + body for mid, body in EPISODE.items()]
        assert all(r['chat'] == ROOM for r in draft['messages'])
        assert len(feedback(frames[2], 'read')) > 16000
        written = result(frames[3], 'write-read')
        assert written['merged_compact_id'] == prior
        meta = life.compact_meta(written['compact_id'], ROOM)
        assert meta['source_event_ids'] == [r['event_id'] for r in draft['messages']]
        assert meta['source_compact_ids'] == [prior]
        assert (written['folded'], written['remaining']) == (7, 4)
        assert life.read_compact(written['compact_id'], ROOM)['recap'] == SUMMARY
        assert life.read_compact(prior, ROOM)['recap'] == PREVIOUS
        assert bot.rooms.lines(OTHER) == ['Alice: ' + SIBLING]
        assert len(bot.rooms.lines(ROOM)) == 12  # no physical deletion or duplicate reply
        return

    # Re-open in a fresh interpreter: the archive still contains all the rows,
    # but reconciliation must not resurrect a folded prefix or a middle hole.
    frame, = turn(122)
    text = str(frame)
    assert SUMMARY in text and PREVIOUS not in text
    assert all(row in text for row in (LEADING, TRAILING, 'Question-122?'))
    assert ANSWER in str([m for m in frame if m['role'] == 'assistant'])
    assert not any(body in text for body in EPISODE.values()) and SIBLING not in text
    assert 'compact_prepare(from_id=' not in text
    sibling, = turn(123, topic=41)
    assert SIBLING in str(sibling) and SUMMARY not in str(sibling)
    feed(108, REVISION, edit=True)
    edited = turn(124, call('compact_prepare', 'edit', from_id=108, to_id=108))
    assert SUMMARY not in str(edited[0]) and REVISION in str(edited[0])
    assert EPISODE[108] not in str(edited[0])
    revision, = result(edited[1], 'edit')['messages']
    assert revision['source_id'] == '108:edit:1' and revision['line'] == 'Alice: ' + REVISION
    assert not sent


class GroupRoundTrip(unittest.TestCase):
    def test_topic_mid_interval_survives_restart_then_yields_to_edit(self):
        with tempfile.TemporaryDirectory(prefix='group-roundtrip-') as tmp:
            for phase in ('fold', 'restart'):
                proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                       '--offline', phase], cwd=tmp, capture_output=True, timeout=360)
                self.assertEqual(proc.returncode, 0, (proc.stdout + proc.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--offline']:
        assert Path.cwd().name.startswith('group-roundtrip-') and sys.argv[2] in ('fold', 'restart')
        with patch('socket.socket.connect', side_effect=AssertionError('offline fixture')) as connect:
            exercise(Path.cwd().resolve(), sys.argv[2])
            connect.assert_not_called()
    else:
        unittest.main()
