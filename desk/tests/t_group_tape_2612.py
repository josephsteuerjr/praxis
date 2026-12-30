"""Edition Telegram mirror, not the standalone peer/archive.jsonl format."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
PEER = '-100137'
HERE = PEER + '__topic__17'
OTHER = PEER + '__topic__19'
ALIAS = PEER + '__topic__42'


def exercise(tree):
    os.environ.update(PRAXIS_TEST='1', PRAXIS_BASE=str(tree), PRAXIS_TEST_BASE=str(tree),
                      PRAXIS_KEAT_CAPTURE='off', PRAXIS_KEAT='off', PYTHON_DOTENV_DISABLED='1')
    sys.path[:0] = [str(ROOT / d) for d in ('helene/core', 'praxis', 'desk/localharness', 'desk')]
    import agent, botapi, memory_life as life, runner, telegram_routes, telegram_inputs, transport
    from localharness import group_tape
    from deskd import freeze, telegram_revisions as revisions
    assert life.BASE == tree
    config = {'agent': {'name': 'Helene'}, 'telegram': {'bot_token': 'fixture', 'owner_id': '11'}}
    with patch.object(botapi.BotClient, 'from_config', return_value=SimpleNamespace(
            call=lambda method: {'id': 99, 'username': 'fixture_bot'})):
        bot = botapi.BotTransport(agent, tree, life, config)
    bot.refresh_identity()
    bot.connected = lambda: True
    rooms = bot.rooms
    runner._tree, runner._life, runner._bot, runner._agent = tree, life, bot, agent
    desks = transport.Desks(tree, 'Alex', 'Helene', memory_life=life)
    transport.install(agent, desks)
    botapi.install(agent, desks, bot)
    assert not group_tape.active(SimpleNamespace(), life, bot, HERE, False)
    assert not any(group_tape.active(agent, life, bot, k, dm) for k, dm in
                   [('window', True), ('11', True), ('-12', True), ('mx-123', False)])

    def post(mid, text, *, room=HERE, out=False, **extra):
        rooms.record(room, text, outgoing=out, sender='Alice', source_id=str(mid),
                     ts=1798010000, **extra)

    def read(room=HERE, numbered=True):
        tape, source, media = runner._group_source(room, numbered)
        assert [r['line'] for r in source['rows']] == [r['line'] for r in tape['rows']]
        return list(tape['compact_ids']), [r['line'] for r in source['rows']], media, tape

    # Same life place after a historic binding does not prove a forum alias.
    life.bind_place(PEER, [HERE, OTHER, ALIAS])
    post(29, 'later')
    post(26, '  own  ', out=True)
    post(23, 'earlier')
    post(24, 'other', room=OTHER)
    post(25, 'alias', room=ALIAS)
    keys, lines, _, _ = read()
    assert keys == ['23', '26', '29'], (keys, lines)
    assert lines == ['Alice: earlier', '  own  ', 'Alice: later'], lines
    assert read(numbered=False)[0] == []
    telegram_routes.observe(PEER, kind='fixture', forum=True, since_message_id=1, until_message_id=100)
    telegram_routes.observe_branches(PEER, {42: 17})
    assert read()[0] == ['23', '25', '26', '29'], read()
    assert read(ALIAS)[:2] == read()[:2]
    state = freeze.state(tree, ALIAS)
    freeze.state(tree, ALIAS, dict(key=state['key'], rev=state['rev'], id='freeze-alias-1', frozen=True))
    assert read()[0] == ['23', '26', '29']
    assert not life.group_compact_prepare(HERE, 25, 25, botapi_account='99')['ok']
    # A pending revision invalidates both text and attachment before the mirror changes.
    revisions.before(tree, '99', HERE, '23', 1)
    assert 'Alice: earlier' not in read()[1]
    post(23, 'edited', edited=True, edit_ts=1798020000)
    assert read()[1] == ['Alice: edited', '  own  ', 'Alice: later']
    rooms.delete(PEER, [26])
    assert read()[1] == ['Alice: edited', 'Alice: later']
    with patch.object(life, 'record_message', side_effect=OSError('interrupted')):
        post(33, 'orphan', sender_id='12')
    keys, lines, _, _ = read()
    assert 'Alice: orphan' in lines and '33' not in keys
    for who, admitted in (('13', False), ('12', True)):
        tape, observed, media = runner._group_source(HERE, True)
        assert tape['hot_scope'] == dict(policy='desk_selection_v1', selected_rows=2, archive_rows=1)
        ctx = agent.ChannelContext(chat_id=HERE, is_dm=False, principal_id=who,
                                   telegram_group_source='botapi:99', origin_message_id=33)
        active = group_tape.speech(tape, observed, ctx)
        assert ('Alice: orphan' in [r['line'] for r in active['rows']]) == admitted
        assert ('33' in [r['source_message_id'] for r in runner._selected_media(HERE, active['rows'], media)]) == admitted
        assert '33' not in tape['compact_ids']
    rooms.recover_revisions()
    assert read()[0] == ['23', '29', '33']
    # Same ID, different accounts. Old archive survives but is never re-admitted.
    rooms.account = '98'
    freeze.bind(tree, 98)
    post(23, 'different profile')
    assert read()[:2] == (['23'], ['Alice: different profile']), read()
    bot.refresh_identity()
    assert 'Alice: different profile' not in read()[1]
    assert read()[0] == ['23', '29', '33']
    # Exercise the real _run_turn binding, preserving role text, archive guards,
    # and the read_other_chat hook named by the room-orientation caption.
    post(34, '  own again  ', out=True)
    post(35, 'now')
    ctx = agent.ChannelContext(chat_id=HERE, is_dm=False, owner=False, principal_id='12',
                               origin_message_id=35, telegram_group_source='botapi:99')
    def envelope(chat, convo, name, **kw):
        assert chat == HERE and kw['current_text'] == 'Alice: now'
        assert kw['history'][-1] == {'role': 'assistant', 'content': '  own again  '}
        assert 'other' not in convo and 'different profile' not in convo
        assert agent.frame_epoch.bound_tape(HERE)['desk']
        assert agent.frame_continuation.source_selection()['desk_group']
        return 'prepared'
    with patch.object(agent, 'voice_turn_envelope', envelope), patch.object(runner, '_orient', return_value=''), \
         patch.object(runner, '_ext_hook'), patch.dict(os.environ, PRAXIS_ROOM_ORIENTATION='off'):
        assert runner._run_turn(HERE, 'wrong', 'Alice', ctx) == 'prepared'
    assert agent.frame_epoch.bound_tape(HERE) is None
    token = agent._TURN_CHANNEL.set(ctx)
    try:
        hand = agent.TOOL_IMPL['read_other_chat']
        assert 'Alice: edited' in agent.tool_read_context()
        assert 'different profile' not in agent.tool_read_context()
        for address in (OTHER, PEER + '#topic:19', PEER + '#thread:19'):
            assert 'Alice: other' in hand(chat_ref=address), hand(chat_ref=address)
        post(55, 'forbidden', room='-1001378')
        assert 'forbidden' not in hand(chat_ref='-1001378')
        assert 'Alice: alias' not in hand(chat_ref=ALIAS)
        assert 'Alice: other' not in hand(chat_ref=OTHER + '/../../' + OTHER)
        revisions.before(tree, '99', OTHER, '24', -1)
        assert 'Alice: other' not in hand(chat_ref=OTHER)
    finally:
        agent._TURN_CHANNEL.reset(token)
    # In-flight queue must not restore the superseded request after admission.
    msg = dict(message_id=40, date=1798010040, text='@fixture_bot question',
               chat={'id': int(PEER), 'type': 'supergroup'},
               is_topic_message=True, message_thread_id=17,
               **{'from': {'id': 11, 'first_name': 'Alice'}})
    with patch('owner_stop.paused', return_value=False):
        bot._ingest({'message': msg})
        assert bot.inputs.get(HERE + ':40')['telegram_group']
        bot._ingest({'edited_message': dict(msg, edit_date=1798020400, text='changed')})
        assert not telegram_inputs.select(runner, HERE)
        assert not bot.inputs.items
        assert 'Alice: changed' in read()[1]
        bot._ingest({'channel_post': dict(msg, message_id=41, chat={'id':int(PEER), 'type':'channel'})})
        assert not bot.inputs.get(HERE + ':41')['telegram_group']

    # A legacy mirror can contain the same native id under another account.
    # Both original role assembly and the archive recovery path must agree.
    post(91, 'my original', room='11')
    rooms.account = '98'
    freeze.bind(tree, 98)
    post(91, 'foreign input', room='11')
    post(92, 'foreign reply', room='11', out=True)
    bot.refresh_identity()
    proof = {}
    assert runner._dialogue('11', continuation=proof) == ([], 'my original')
    assert proof['generation']['account'] == '99'


class DesktopTape(unittest.TestCase):
    def test_actual_desktop_history(self):
        with tempfile.TemporaryDirectory(prefix='desk-group-tape-') as tmp:
            run = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--offline'],
                                 cwd=tmp, capture_output=True, timeout=90)
            self.assertEqual(run.returncode, 0, (run.stdout + run.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:] == ['--offline']:
        assert Path.cwd().name.startswith('desk-group-tape-')
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            exercise(Path.cwd().resolve())
    else:
        unittest.main()
