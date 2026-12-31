"""Synthetic desktop Bot API and Telethon intake across the Life cutover."""
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
PEER = '-100102'
ROOM = PEER + '__topic__17'


def exercise(tree):
    os.environ.update(PRAXIS_BASE=str(tree), PRAXIS_TEST_BASE=str(tree), PRAXIS_TEST='1',
                      PRAXIS_KEAT_CAPTURE='off', PRAXIS_KEAT='off', PYTHON_DOTENV_DISABLED='1')
    sys.path[:0] = [str(ROOT / d) for d in ('helene/core', 'praxis', 'desk/localharness', 'desk')]
    import agent, botapi, forks_service, memory_life as life, mtproto, owner_context, telegram_inputs
    from localharness import group_tape
    from deskd import freeze, telegram_revisions as revisions
    check = unittest.TestCase()
    check.assertEqual(life.BASE, tree)
    config = {'agent': {'name': 'Helene'}, 'telegram': {'bot_token': 'fixture', 'owner_id': '11'}}
    life.helene_owner_context = owner_context.policy(config, life)

    def transport(kind=botapi.BotTransport, account=99):
        bot = kind.__new__(kind)
        client = NS(call=Mock(return_value={'id': account, 'username': 'fixture_bot'}))
        with patch.object(botapi.BotClient, 'from_config', return_value=client):
            botapi.BotTransport.__init__(bot, agent, tree, life, config)
        return bot

    def msg(mid, text, *, dm=False):
        return {'date': 1798000000 + mid, 'message_id': mid, 'text': text,
                'chat': {'id': 11, 'type': 'private'} if dm else {'id': int(PEER), 'type': 'supergroup'},
                'from': {'id': 11, 'first_name': 'Alice'},
                'is_topic_message': not dm, 'message_thread_id': None if dm else 17}

    # Interrupted original remains recoverable only after getMe for that account.
    bot = transport()
    bot.refresh_identity()
    with patch.object(botapi, '_append_jsonl', side_effect=OSError('crash')), check.assertRaises(OSError):
        bot._ingest({'message': msg(8, '@fixture_bot repair')})
    key = ROOM + ':8'
    old = bot.inputs.get(key)
    check.assertFalse(old['published'])
    bot._save_offset(910)
    other = transport(account=98)
    check.assertFalse(other.inputs.get(key)['published'])
    other.refresh_identity()
    check.assertEqual(other._load_offset(), 0)
    check.assertFalse(other.inputs.batch())
    other._ingest({'message': msg(8, '@fixture_bot different')})
    current, = other.inputs.batch()
    check.assertNotEqual(current['nonce'], old['nonce'])
    check.assertEqual(other.inputs.get(key), old)
    check.assertEqual(current['row']['telegram_account'], '98')
    native = telegram_inputs.identity(current)
    check.assertEqual(native, key + ':98')
    bot = transport()
    bot.refresh_identity()
    check.assertEqual(bot.inputs.get(native), current)
    restored, = bot.inputs.batch()
    check.assertTrue(restored['published'])
    check.assertEqual(restored['nonce'], old['nonce'])
    check.assertEqual(bot.rooms.lines(ROOM, 1), ['Alice: @fixture_bot repair'])
    check.assertEqual(bot._load_offset(), 910)
    check.assertFalse(revisions.pending(tree, '99'))
    bot._ingest({'message': msg(9, 'private before', dm=True)})
    bot.rooms.record('11', 'window note', outgoing=False, source='window', sender='Owner', source_id='desk-1')
    check.assertIn('window note', owner_context.companion(life, 'window', telegram_rooms=bot.rooms))
    check.assertTrue(forks_service.maintain('enable')['verified'])
    with forks_service.service():
        mismatch = transport(account=98)
        with check.assertRaisesRegex(RuntimeError, 'account changed|mixed Telegram'):
            mismatch.refresh_identity()
        check.assertFalse(mismatch.me)
        check.assertFalse(freeze.blocked(tree, ROOM, account='99'))
        # Both adapter classes must finish the same projection before accepting a turn.
        for kind, mid in ((botapi.BotTransport, 21), (mtproto.MtprotoTransport, 22)):
            bot = transport(kind)
            bot.refresh_identity()
            bot._ingest({'message': msg(mid, 'initial'), '_history': True})
            check.assertIsNone(bot.pop_pending())
            initial = group_tape.prepare(life, bot.rooms, ROOM, numbered=True)[0]
            check.assertIn(str(mid), initial['compact_ids'])
            check.assertNotIn('different', str(initial['rows']))
            check.assertTrue(initial['botapi_store_cut'])
            edit = dict(msg(mid, 'replaced'), edit_date=1798000025)
            with group_tape.first_request(agent, bot.rooms, initial):
                gate = agent._TURN_ADDRESSED_INBOUND.get()
                with (patch.object(life, 'record_message', side_effect=OSError('crash')),
                      check.assertRaises(OSError)):
                    bot._ingest({'message': edit, '_edited': True} if kind is mtproto.MtprotoTransport
                                else {'edited_message': edit})
                check.assertFalse(bot.rooms.lines(ROOM)[-1].endswith('initial'))
                with check.assertRaisesRegex(RuntimeError, 'group memory changed'):
                    gate.presented()
                check.assertFalse(gate.sent)
            bot.refresh_identity()
            check.assertFalse(revisions.pending(tree, '99'))
            updated = group_tape.prepare(life, bot.rooms, ROOM, numbered=True)[0]
            check.assertIn('replaced', str(updated['rows']))
            check.assertNotIn('initial', str(updated['rows']))
            with group_tape.first_request(agent, bot.rooms, updated):
                gate = agent._TURN_ADDRESSED_INBOUND.get()
                profile = Mock()
                gate.presented(check_profile=profile)
                gate.presented(check_profile=profile)
                profile.assert_called_once()
            bot._ingest({'_deleted': [mid], '_peer': PEER})
            bot._ingest({'message': msg(mid, 'late original')})
            cut = group_tape.prepare(life, bot.rooms, ROOM, numbered=True)[0]
            check.assertNotIn(str(mid), cut['compact_ids'])
            check.assertNotIn('late original', str(cut['rows']))
            check.assertNotIn('replaced', str(cut['rows']))
        bot._ingest({'edited_message': dict(msg(9, 'private after', dm=True), edit_date=1798000050)})
        companion = owner_context.companion(life, 'window', telegram_rooms=bot.rooms)
        check.assertIn('private after', companion)
        check.assertNotIn('private before', companion)
        bot._ingest({'_deleted': [9], '_peer': '11'})
        check.assertNotIn('private after', owner_context.companion(life, 'window', telegram_rooms=bot.rooms))
        check.assertEqual(bot.rooms.lines('11'), ['Owner: window note'])
    with forks_service.service():
        hot = life.hot_records(ROOM)
        check.assertNotIn('replaced', str(hot))
    check.assertEqual(forks_service.maintain('rollback')['mode'], 'legacy')
    check.assertEqual(life.hot_records(ROOM), hot)
    check.assertNotIn('private after', owner_context.companion(life, 'window', telegram_rooms=bot.rooms))
    prior = group_tape.prepare(life, bot.rooms, ROOM, numbered=True)[0]
    check.assertIsNone(prior['botapi_store_cut'])
    with group_tape.first_request(agent, bot.rooms, prior):
        bot._ingest({'edited_message': dict(msg(8, 'revised after rollback'), edit_date=1798000038)})
        with check.assertRaisesRegex(RuntimeError, 'group memory changed'):
            agent._TURN_ADDRESSED_INBOUND.get().presented()
    # A previous account's later message cannot advance the Telethon cursor.
    other = transport(account=98)
    other.refresh_identity()
    other._ingest({'message': msg(88, 'foreign'), '_history': True})
    bot.refresh_identity()
    check.assertEqual(bot.rooms.lines(ROOM, 4), ['Alice: revised after rollback'])
    observed = []
    async def dialogs():
        yield NS(id=int(PEER), entity=None)
    async def messages(entity, **options):
        observed.append(options)
        for message in ():
            yield message
    adapter = mtproto.MtprotoClient.__new__(mtproto.MtprotoClient)
    adapter.client = NS(iter_dialogs=dialogs, iter_messages=messages)
    adapter._me = NS(id=99)
    asyncio.run(adapter.sync_history(tree, None, 100, lambda: False))
    check.assertEqual(observed, [{'min_id': 22, 'reverse': True}])


def provider_input(tree):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from t_two_errands_2612 import start, call
    cfg = {'lang': 'en', 'agent': {'frame_language': 'fr'}, 'owner': {'name': 'Alex'},
           'telegram': {'bot_token': 'fixture', 'owner_id': '11',
                        'allow_from': 'listed', 'allowed_ids': ['22']}}
    (tree / 'helene.json').write_text(json.dumps(cfg), encoding='utf-8')
    seen = []

    def provider(role, *, messages, **kwargs):
        assert role == 'voice'
        seen.append(str((messages, kwargs.get('system'))))
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[
            call('end_turn', 'end-' + str(len(seen)), outcome='done')])

    runner = start(tree, provider)
    import agent, botapi, forks_service, memory_life as life
    from deskd import telegram_revisions as revisions
    os.environ['PRAXIS_ROOM_ORIENTATION'] = 'on'
    check = unittest.TestCase()

    def telegram(method, **params):
        if method == 'getMe':
            return {'id': 99, 'username': 'fixture_bot'}
        assert method == 'sendChatAction'
        return True

    with patch.object(botapi.BotClient, 'from_config', return_value=NS(call=telegram)):
        runner._bot = bot = botapi.BotTransport(agent, tree, life, cfg)
    runner._continuity.telegram = lambda: bot
    bot.refresh_identity()
    botapi.install(agent, runner._desks, bot)
    sibling = PEER + '__topic__18'
    for who, owner, mid, body in [('99', '11', 9, 'green bicycle'),
                                  ('98', '11', 10, 'foreign blue whale'),
                                  ('99', '33', 11, 'previous owner secret')]:
        with patch.object(bot.rooms, 'account', who), patch.object(bot.rooms, 'owner_id', owner):
            bot.rooms.record(sibling, body, source_id=str(mid), sender='Alice', outgoing=False,
                             ts=1798000000 + mid)

    def turn(mid, *, current):
        bot._ingest({'message': {'message_id': mid, 'date': 1798000000 + mid,
                     'chat': {'id': int(PEER), 'type': 'supergroup', 'title': 'Forum'},
                     'is_topic_message': True, 'message_thread_id': 17,
                     'from': {'id': 22, 'first_name': 'Alice'}, 'text': f'@fixture_bot ask-{mid}'}})
        check.assertEqual(bot.pop_pending(), ROOM)
        seen.clear()
        runner.handle_bot(ROOM)
        check.assertTrue(seen, 'no provider call')
        check.assertIn(f'ask-{mid}', seen[0])
        check.assertNotIn('foreign blue whale', seen[0])
        check.assertNotIn('previous owner secret', seen[0])
        check.assertEqual('green bicycle' in seen[0], current)
        check.assertFalse(bot.inputs.items)

    forks_service.maintain('enable')
    with forks_service.service():
        turn(30, current=True)
        revisions.before(tree, '99', sibling, '9', -1)
        turn(31, current=False)
        bot.rooms.delete(PEER, [9])
        bot.rooms.record(sibling, 'green bicycle', source_id='12', sender='Alice', outgoing=False,
                         ts=1798000012)
    forks_service.maintain('rollback')
    turn(32, current=True)
    revisions.before(tree, '99', sibling, '12', -1)
    turn(33, current=False)


class DesktopIngress(unittest.TestCase):
    def run_offline(self, mode):
        with tempfile.TemporaryDirectory(prefix='desk-life-telegram-') as tmp:
            proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), mode],
                                  cwd=tmp, capture_output=True, timeout=180)
            self.assertEqual(proc.returncode, 0, (proc.stdout + proc.stderr).decode('utf-8', 'replace'))

    def test_sql_projection_and_recovery(self):
        self.run_offline('--offline')

    def test_sibling_preview_at_provider(self):
        self.run_offline('--provider')


if __name__ == '__main__':
    if sys.argv[1:] in (['--offline'], ['--provider']):
        assert Path.cwd().name.startswith('desk-life-telegram-')
        connect = socket.socket.connect
        def local(sock, address):
            if isinstance(address, tuple) and address[0] in ('127.0.0.1', '::1'):
                return connect(sock, address)
            raise AssertionError('external network forbidden')
        with patch('socket.socket.connect', local):
            (exercise if sys.argv[1] == '--offline' else provider_input)(Path.cwd().resolve())
    else:
        unittest.main()
