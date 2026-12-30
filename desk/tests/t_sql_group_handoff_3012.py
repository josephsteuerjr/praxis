"""One real desktop route, synthetic Telegram and provider. Never use a profile."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOM = '-100102__topic__17'


def exercise(tree):
    from t_two_errands_2612 import start
    cfg = dict(lang='en', agent=dict(frame_language='fr'), owner=dict(name='Alex'),
               telegram=dict(bot_token='fixture', owner_id='11'))
    (tree / 'helene.json').write_text(json.dumps(cfg), encoding='utf8')
    requests, delivered, inputs = [], [], []

    def provider(role, **kwargs):
        requests.append(kwargs)
        return agent.llm.LLMResponse(text='offline draft')

    runner = start(tree, provider)
    import agent, botapi, forks_service, memory_life as life, run_resume
    os.environ.update(PRAXIS_CHAT_REPLY_HAND='off', PRAXIS_ROOM_ORIENTATION='off')
    client = SimpleNamespace(call=lambda name, **kwargs: {'id': 99, 'username': 'fixture_bot'}
                             if name == 'getMe' else True if name == 'sendChatAction' else None)
    with patch.object(botapi.BotClient, 'from_config', return_value=client):
        runner._bot = bot = botapi.BotTransport(agent, tree, life, cfg)
    runner._continuity.telegram = lambda: bot
    bot.refresh_identity()
    botapi.install(agent, runner._desks, bot)
    manager = agent._runs()
    profile = life.MEM_DIR / 'rooms/-100102.md'
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_bytes(b'FirstProfile')
    original = manager.store_result
    turn = runner._run_turn

    def save(rid, *args, **kwargs):
        ref = original(rid, *args, **kwargs)
        if kwargs.get('event_kind') == 'model_input':
            inputs.append((rid, ref))
            if stage == 'first':
                profile.write_bytes(b'SecondProfile')
        return ref

    def run(*args, **kwargs):
        result = turn(*args, **kwargs)
        if stage == 'handoff':
            profile.write_bytes(b'ThirdProfile')
        return result

    def send(chat, text, *, run_id, **kwargs):
        # Observe the ledger *at* send. A receipt added afterwards cannot pass.
        delivered.append((chat, text, run_id, manager.outstanding_tools(run_id)))
        return 'sent'

    forks_service.maintain('enable')
    with forks_service.service(), patch.object(manager, 'store_result', save), \
            patch.object(runner, '_run_turn', run), patch.object(bot, 'deliver_text', send):
        # A local note is not a guard or a Telegram origin. Before the live
        # account is known it must not fall through to an unscoped SQL tail.
        with patch.object(bot.rooms, 'account', ''), patch.object(runner, '_run_turn') as unbound:
            runner.handle_bot(ROOM, sender_override=('Alex', '11'))
            unbound.assert_not_called()
        for stage in ('first', 'handoff', 'current'):
            requests.clear()
            inputs.clear()
            runner.handle_owner_note(ROOM, 'check-' + stage, ingress_id='desk-' + stage)
            assert len(inputs) == 1, (stage, inputs, len(requests))
            rid, ref = inputs[0]
            saved = run_resume.read_full_json_result(manager, rid, ref)
            assert saved['forks_frame']['botapi_account'] == '99'
            assert not {'compact_prepare', 'compact_write'} & {t['name'] for t in saved['tools']}
            assert 'check-' + stage in str(saved['messages'])
            events = list(manager.iter_events(rid))
            starts = [r for r in events if r.get('kind') == 'tool_started' and r.get('tool') == 'telegram.deliver']
            if stage == 'first':
                assert not requests and not starts and not delivered
                assert manager.manifest(rid)['status'] == 'paused'
                assert any(r.get('group_not_dispatched') for r in events)
            elif stage == 'handoff':
                assert len(requests) == 1 and not starts and not delivered
                assert manager.manifest(rid)['status'] == 'blocked'
            else:
                assert len(requests) == len(starts) == len(delivered) == 1, (requests, starts, delivered)
                chat, text, sent_run, intents = delivered[0]
                assert (chat, text, sent_run) == (ROOM, 'offline draft', rid)
                assert intents['delivery:' + rid]['tool'] == 'telegram.deliver'
                assert manager.manifest(rid)['status'] == 'done'


class WindowGroup(unittest.TestCase):
    def test_owner_note_never_borrows_a_telegram_origin_or_sends_an_obsolete_draft(self):
        with tempfile.TemporaryDirectory(prefix='desk-sql-handoff-') as tmp:
            proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--offline'],
                                  cwd=tmp, capture_output=True, timeout=180)
            self.assertEqual(proc.returncode, 0, (proc.stdout + proc.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:] == ['--offline']:
        assert Path.cwd().name.startswith('desk-sql-handoff-')
        sys.path.insert(0, str(Path(__file__).resolve().parent))  # embedded Python has an isolated ._pth
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            exercise(Path.cwd().resolve())
    else:
        unittest.main()
