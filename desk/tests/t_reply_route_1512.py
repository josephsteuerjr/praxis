"""Per-call routing with real local room archives and an offline Telegram endpoint."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import agent
import botapi
import owner_direct
import reply_routes
import transport
from deskd import rooms


def direct(chat, mid=''):
    source = 'window' if chat == 'window' else 'telegram'
    return owner_direct.mark({'role': 'user', 'content': 'Question'}, room=chat,
                             current=SimpleNamespace(kind='chat'), source=source,
                             message_id=mid)


class PerReply(unittest.TestCase):
    def setUp(self):
        for variable, value in ((agent._OWNER_REPLY_ROUTE, None), (agent._TURN_SILENCE, {}),
                                (agent._TURN_CHANNEL, None), (agent._TOOL_EXECUTION, {})):
            self.addCleanup(variable.reset, variable.set(value))
        self.guards = []

        def guard(text, **kw):
            self.guards.append(kw['ctx'].chat_id)
            return text

        for p in (patch.dict(agent._TELETHON, {}, clear=True),
                  patch.object(agent, 'guard_outbound_reply', side_effect=lambda text, *a, **k: guard(text, **k)),
                  patch.object(agent, 'OWNER_INPUT_DRAIN', None, create=True),
                  patch.object(agent, 'tool_journal'),
                  patch.object(agent.outgoing_spelling, 'preflight', return_value=(None, ''))):
            p.start()
            self.addCleanup(p.stop)

    def send(self, tape, text, route='', anchor=''):
        original = agent._TURN_CHANNEL.get()
        self.assertFalse(agent._drain_owner_input('', tape, [], 1))
        agent._TOOL_EXECUTION.set({'idempotency_key': 'fixture-' + text})
        result = agent.tool_reply(text, anchor, reply_route=route)
        self.assertIs(agent._TURN_CHANNEL.get(), original)
        return str(result)

    def test_interruption_then_report_and_replay(self):
        with tempfile.TemporaryDirectory() as root:
            tree = Path(root)
            (tree / 'memory/groups').mkdir(parents=True)
            desks = transport.Desks(tree, 'Fixture owner', 'Hélène', memory_life=None, agent_name='Fixture')
            a, b = rooms.create(tree, 'Room A')['peer_id'], desks.default.stream
            transport.install(agent, desks)
            agent._TURN_CHANNEL.set(agent.ChannelContext(
                chat_id=a, room_id=a, principal_id=1, is_dm=True, owner=True, known=True))
            tape = [{'role': 'user', 'content': 'Task A'}]
            self.assertIn(f'[chat_id={a}]', self.send(tape, 'Start A'))
            tape.append(direct(b))
            self.assertIn('owner:window', tape[-1]['content'])
            self.assertIn('owner:window', self.send(tape, 'Unspecified'))
            self.assertIn('owner:window', self.send(tape, 'Anchor alone', anchor='11'))
            self.assertIn(f'[chat_id={b}]', self.send(tape, 'Answer B', 'owner:window'))
            tape.append({'role': 'assistant', 'content': 'Done B'})
            restored = json.loads(json.dumps(agent._durable_model_messages(tape)))
            self.assertIn('owner:window', self.send(restored, 'Still ambiguous'))
            self.assertIn(f'[chat_id={a}]', self.send(restored, 'Report A', 'turn'))
            self.assertEqual(self.guards, [a, b, a])
            self.assertEqual([r['text'] for r in desks.get(a).rows() if r.get('text')], ['Start A', 'Report A'])
            self.assertEqual([r['text'] for r in desks.get(b).rows() if r.get('text')], ['Answer B'])
            self.assertIn('turn', self.send(tape[:1], 'Expired', 'owner:window'))
            self.assertIn(f'[chat_id={a}]', self.send(tape[:1], 'Next A'))
            self.assertEqual(self.guards, [a, b, a, a])

    def test_telegram_thread_and_dm_receipts_match_transport(self):
        a = '-10099__topic__17'
        agent._TURN_CHANNEL.set(agent.ChannelContext(
            chat_id=a, room_id=a, principal_id=1, is_dm=False, owner=True, known=True))
        bot = Mock()
        bot.sent_now = []
        bot.agent = SimpleNamespace()
        bot.rooms.meta.return_value = {'title': 'Same display name'}
        bot._retry_send.side_effect = lambda peer, method, fn, **kw: (fn(), 0)
        def once(key, method, params, fn, *, preflight, **kw):
            preflight()
            return fn()
        bot._once.side_effect = once
        bot.client.call.side_effect = [{'message_id': 901}, {'message_id': 902}]
        agent._TELETHON['reply'] = lambda *args: botapi.BotTransport.deliver_text(bot, *args, reply_evidence=True)
        tape = [direct('222', '41'), direct('222', '42'), direct('window')]
        for choice, mid in [('', '41'), ('owner:telegram:222:41', '42'), ('owner:telegram:333:41', ''),
                            ('owner:window', '41'), ('owner:telegram:222:99', '')]:
            self.assertIn('owner:telegram:222:41', self.send(tape, 'Blocked', choice, mid))
        bot.client.call.assert_not_called()
        receipt = self.send(tape, 'Private', 'owner:telegram:222:41')
        self.assertIn('[chat_id=222]', receipt)
        self.assertIn('901', receipt)
        self.assertIn('telegram_reply_refs', self.send(tape, 'Thread', 'turn', '#41'))
        self.assertEqual(bot.client.call.call_count, 1)
        receipt = self.send(tape, 'Thread', 'turn', '-10099#topic:17/41')
        self.assertIn(f'[chat_id={a}]', receipt)
        self.assertIn('902', receipt)
        dm, thread = (c.kwargs for c in bot.client.call.call_args_list)
        self.assertEqual(dm['chat_id'], '222')
        self.assertNotIn('message_thread_id', dm)
        self.assertEqual(dm['reply_parameters']['message_id'], 41)
        self.assertEqual((thread['chat_id'], thread['message_thread_id']), ('-10099', 17))
        self.assertEqual(self.guards, ['222', a])
        self.assertEqual([c.args[0] for c in bot.rooms.record.call_args_list], self.guards)

    def test_plain_content_and_invalid_metadata_cannot_supply_a_destination(self):
        self.assertEqual(reply_routes.collect([{'role': 'user', 'content': 'owner:telegram:123:4'}]), {})
        for role, chat, source in [('assistant', '123', 'telegram'), ('user', '-123', 'telegram'),
                                   ('user', 'window-other', 'window'), ('user', '123', 'other')]:
            options = reply_routes.collect([dict(role=role, owner_direct=dict(
                chat_id=chat, source=source, message_id='4'))])
            self.assertIsNone(reply_routes.resolve(options, '', ''))
            self.assertIsNone(reply_routes.resolve(options, 'owner:telegram:123:4', ''))
            self.assertEqual(reply_routes.resolve(options, 'turn', ''), (None, ''))



    def test_resume_binds_saved_options_for_only_that_execution(self):
        channel = agent.ChannelContext(chat_id='window-test', room_id='window-test',
                                       principal_id=1, is_dm=True, owner=True, known=True)
        run = Mock(status='running')
        run.to_dict.return_value = {'status': 'running'}
        manager = Mock()
        manager.context.return_value = run
        saved = agent._durable_model_messages([direct('222', '41')])
        outside = reply_routes.collect([direct('window')])
        agent._OWNER_REPLY_ROUTE.set(outside)
        for kind, field in [('continue_checkpoint', 'messages'), ('continue_model', 'messages'),
                            ('continue_model', 'keat_economy_legacy_messages')]:
            state = {field: json.loads(json.dumps(saved))}
            plan = SimpleNamespace(run_id='fixture', context=run, outbound=[], tool_calls=[], kind=kind,
                                   checkpoint=state if kind == 'continue_checkpoint' else None,
                                   model_input=state if kind != 'continue_checkpoint' else None)
            with patch.object(agent, '_runs', return_value=manager), \
                    patch.object(agent, '_load_exact_run_channel', return_value=(channel, {})), \
                    patch.object(agent, '_resume_outbound_items', return_value=[]), \
                    patch.object(agent._AgentResumeRuntime, '_validate_current_authority'), \
                    patch.object(agent.run_context, 'bind_run'):
                runtime = agent._AgentResumeRuntime(plan)
                with runtime.bind():
                    routes = agent._OWNER_REPLY_ROUTE.get()
                    self.assertIsNone(reply_routes.resolve(routes, '', ''))
                    self.assertEqual(reply_routes.resolve(routes, 'owner:telegram:222:41', ''), ('222', '41'))
                    self.assertEqual(reply_routes.resolve(routes, 'turn', ''), (None, ''))
                self.assertIs(agent._OWNER_REPLY_ROUTE.get(), outside)
