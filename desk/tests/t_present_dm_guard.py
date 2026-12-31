"""The selected source controls the first DM call, including after SQL rollback."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def probe(tree):
    from t_two_errands_2612 import start, call
    cfg = {'lang': 'en', 'agent': {'frame_language': 'fr'}, 'owner': {'name': 'Alex'},
           'telegram': {'bot_token': 'fixture', 'owner_id': '11',
                        'allow_from': 'listed', 'allowed_ids': [str(n) for n in range(22, 35)]}}
    (tree / 'helene.json').write_text(json.dumps(cfg), encoding='utf-8')
    seen, sent = [], []

    def provider(role, *, messages, **kwargs):
        assert role == 'voice'
        seen.append((str(messages), bool(agent.forks_freshness.evidence())))
        if not agent.work_loop.reply_hand_enabled():
            return agent.llm.LLMResponse(stop_reason='end_turn', text='Accepted answer',
                blocks=[dict(type='text', text='Accepted answer')])
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[
            call('end_turn', 'end-' + str(len(seen)), outcome='done')])

    runner = start(tree, provider)
    import agent, botapi, forks_service, memory_life as life, owner_context
    check = unittest.TestCase()

    def telegram(method, **params):
        if method == 'getMe':
            return {'id': 99, 'username': 'fixture_bot'}
        if method == 'sendMessage':
            sent.append((str(params['chat_id']), params['text']))
            return {'message_id': 100 + len(sent)}
        assert method == 'sendChatAction', method
        return True

    with patch.object(botapi.BotClient, 'from_config', return_value=SimpleNamespace(call=telegram)):
        runner._bot = bot = botapi.BotTransport(agent, tree, life, cfg)
    runner._continuity.telegram = lambda: bot
    bot.refresh_identity()
    botapi.install(agent, runner._desks, bot)
    life.helene_owner_context = owner_context.policy(cfg, life)
    image = tree / 'memory/telegram-media/source.png'
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZ1sAAAAASUVORK5CYII='))
    path = image.relative_to(tree).as_posix()
    media = dict(media_path=path, media_preview_path=path, media_kind='photo')

    def turns(cases, store=None):
        for chat, first, picture, change in cases:
            os.environ['PRAXIS_FRAME_CONTINUATION'] = first
            os.environ['PRAXIS_CHAT_REPLY_HAND'] = 'off' if chat == '22' else 'on'
            body = 'old-private-' + chat
            bot.rooms.record(chat, body, source_id='1', sender='Guest', outgoing=False,
                             ts=1798000001, media=media if picture else None)
            bot._ingest({'message': {'message_id': 2, 'date': 1798000002,
                         'chat': {'id': int(chat), 'type': 'private'},
                         'from': {'id': int(chat), 'first_name': 'Guest'}, 'text': 'question-' + chat}})
            check.assertEqual(bot.pop_pending(), chat)
            selection = {}
            check.assertIn(body, runner._dialogue(chat, continuation=selection)[1])
            if store is not None:
                check.assertEqual(selection['generation']['frontier'][0], store.incarnation)
            before = len(seen)
            changed = []

            def perturb(name, *args):
                if name != 'before_turn':
                    return
                changed.append(chat)
                if change == 'edit':
                    bot.rooms.record(chat, 'edited', source_id='1', sender='Guest', outgoing=False,
                                     ts=1798000001, edited=True, edit_ts=1798000003)
                elif change == 'delete':
                    bot.rooms.delete(chat, [1])

            # Revoke the historical row after its image is detached but before
            # the legacy role reader. A new cut taken at that reader is too late.
            read_media = runner._telegram_media_refs
            detached = []

            def media_read(*args, **kwargs):
                refs, notes = read_media(*args, **kwargs)
                if change == 'after_media':
                    detached.append(len(refs))
                    bot.rooms.delete(chat, [1])
                return refs, notes

            with patch.object(runner, '_ext_hook', side_effect=perturb), \
                    patch.object(runner, '_telegram_media_refs', side_effect=media_read):
                runner.handle_bot(chat)
            check.assertEqual(changed, [chat])
            if change == 'after_media':
                check.assertEqual(detached, [1])
            if change:
                check.assertEqual(len(seen), before, f'stale DM reached a model provider: {chat} {change}')
                check.assertNotIn(body, str(life.hot_records(chat)))
                check.assertIn('question-' + chat, str(life.hot_records(chat)))
            else:
                check.assertGreater(len(seen), before, 'positive control must reach provider')
                check.assertIn(body, seen[before][0])
                check.assertIn('question-' + chat, seen[before][0])
                check.assertEqual("'type': 'image'" in seen[before][0], picture)
                check.assertEqual(seen[before][1], store is not None, 'only SQL persists a DM cut')
                if chat == '22':
                    check.assertEqual(sent, [('22', 'Accepted answer')])
            check.assertIsNone(agent._TURN_ADDRESSED_INBOUND.get())

    # Older installs could have the same native number in a pre-account DM.
    # The originals must survive but neither a current DM nor the owner
    # companion may inherit them on the first request after the upgrade.
    for chat, mid in [('22', '1'), ('11', '40')]:
        life.record_message(chat, 'unassigned-old-message', actor='Earlier', source='botapi',
                            source_id=mid, is_dm=True, ts=1797000000,
                            dedupe_key=f'botapi:{chat}:{mid}:in')
    forks_service.maintain('enable')
    with forks_service.service() as store:
        turns([('22', 'on', False, ''), ('23', 'off', True, ''),
               ('24', 'on', False, 'edit'), ('25', 'off', False, 'delete'),
               ('26', 'on', True, 'delete'), ('27', 'off', True, 'edit')], store)

        # A local owner turn may carry evidence from the DM. It is not a
        # Telegram turn and must neither inherit a DM route nor send stale text.
        bot.rooms.record('11', 'owner companion', source_id='40', sender='Owner', outgoing=False)
        before = len(seen)
        runner.handle_desk('window asks', ingress_id='note:one')
        check.assertGreater(len(seen), before)
        check.assertIn('owner companion', seen[before][0])
        check.assertNotIn('unassigned-old-message', repr(seen))
        check.assertFalse(seen[before][1])
        before = len(seen)
        def revoke_companion(name, *args):
            if name == 'before_turn':
                bot.rooms.delete('11', [40])
        with patch.object(runner, '_ext_hook', side_effect=revoke_companion):
            runner.handle_desk('second turn', ingress_id='note:two')
        check.assertEqual(len(seen), before)
        check.assertNotIn('owner companion', str(life.hot_records('11')))
        check.assertEqual(sent, [('22', 'Accepted answer')])

    check.assertEqual(forks_service.maintain('rollback')['mode'], 'legacy')
    check.assertIsNone(runner._dialogue_store())
    turns([('28', 'on', False, ''), ('29', 'off', True, ''),
           ('30', 'on', False, 'edit'), ('31', 'off', False, 'delete'),
           ('32', 'on', True, 'delete'), ('33', 'off', True, 'edit'),
           ('34', 'on', True, 'after_media'), ('11', 'on', False, 'edit')])


class PresentDM(unittest.TestCase):
    def test_scoped_render_and_revocation_at_first_provider_call(self):
        with tempfile.TemporaryDirectory(prefix='desk-present-dm-') as home:
            proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--offline'],
                                  cwd=home, capture_output=True, timeout=180)
            self.assertEqual(proc.returncode, 0, (proc.stdout + proc.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:] == ['--offline']:
        assert Path.cwd().name.startswith('desk-present-dm-')
        sys.path.insert(0, str(Path(__file__).resolve().parent))  # embedded Python has an isolated ._pth
        with patch('socket.socket.connect', side_effect=AssertionError('offline fixture')):
            probe(Path.cwd().resolve())
    else:
        unittest.main()
