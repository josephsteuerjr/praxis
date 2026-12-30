"""Installed private window + real provider adapter over an explicitly activated synthetic Store."""
from contextlib import contextmanager
import json
import os
from unittest.mock import patch

import agent
import forks_runtime
import frame_language
import memory_life as life
import run_context
import run_manager
from localharness import alarm_clock, continuity, owner_circle
from test_agent_read_admission_230 import sdk_fixture, response
from test_coverage_vs_current import Base


WINDOW = agent.ChannelContext(chat_id='window', owner=True, addressed=True)


class WindowSearch(Base):
    def setUp(self):
        super().setUp()
        self.config = self.tmp / 'helene.json'
        self.config.write_text('{"owner":{"name":"Offline"}}', encoding='utf8')
        self.manager = run_manager.RunManager(self.tmp)
        self.enterContext(patch.dict(os.environ, PRAXIS_TEST='1', PRAXIS_OWNER_ID='',
            PRAXIS_TOOLS_POINTERS='off', PRAXIS_FORKS_MINILM_DIR='', PRAXIS_KEAT_CAPTURE='off'))
        self.enterContext(patch.multiple(agent, BASE=self.tmp, _RUN_MANAGER=self.manager))
        self.enterContext(patch.object(agent, '_helene_continuity', None, create=True))
        for obj, attr in ((agent, '_create_durable_run'), (agent, 'resume_durable_run'),
                          (agent, '_is_human_owner'), (agent.run_snapshot, 'write'),
                          (agent._AgentResumeRuntime, '_validate_current_authority')):
            self.enterContext(patch.object(obj, attr, getattr(obj, attr)))
        self.adapter = continuity.Continuity(agent, None, self.config, lambda *args: None)
        self.adapter.install()
        self.adapter.alarm_clock = alarm_clock.AlarmClock(self.adapter, None)
        self.assertTrue(owner_circle.install_owner_identity(agent, lambda: True))
        self.seed = self._msg(77, 'Маяк ' + '眺望 ' * 1350 + 'конец', chat='42')
        self._compact([self.seed], chat='42', summary='Короткий пересказ.')
        for n in (1, 2):
            life.record_message('window', f'localword {n}', actor='Offline', direction='in',
                                source_id=f'offline-{n}', source='window', is_dm=True, ts=n)

    def tearDown(self):
        self.doCleanups()
        super().tearDown()

    @contextmanager
    def turn(self):
        run = agent._create_durable_run(ctx=WINDOW, kind='chat_turn', goal='search', conversation='offline', history=[])
        token = agent._TURN_CHANNEL.set(WINDOW)
        try:
            with run_context.bind_run(run), agent._bind_tool_catalog(WINDOW):
                yield run
        finally:
            agent._TURN_CHANNEL.reset(token)

    def activate(self):
        store = self.enterContext(forks_runtime.Store())
        store.import_room('window')
        self.enterContext(forks_runtime.activate(store))

    def test_native_dispatch_can_find_and_page_a_folded_original_without_telegram(self):
        with self.turn():
            self.assertNotIn('memory_navigate', agent._catalog_for_turn())
        self.activate()
        pieces = []
        calls = []

        def create(**kwargs):
            args = dict(corpus='places', mode='fts')
            if calls:
                result = next(b['content'] for b in kwargs['messages'][-1]['content'] if b['type'] == 'tool_result')
                page = json.JSONDecoder().raw_decode(result)[0]
                self.assertTrue(page['ok'], page)
                hit, = page['results']
                self.assertTrue(hit['covered'])
                args.update(action='open', address=hit['address'], version=hit['version'])
                if page['action'] == 'open':
                    pieces.append(hit['text'])
                    if hit['next_offset'] is None:
                        return response()
                    args['offset'] = hit['next_offset']
            else:
                args.update(action='search', query='маяк')
            calls.append(args)
            return response(call=dict(name='memory_navigate', id='lookup-' + str(len(calls)), input=args))

        with self.turn() as run, sdk_fixture(self.tmp, create):
            tools = [t for t in agent.offered_tools_for(WINDOW) if t.get('name') == 'memory_navigate']
            self.assertEqual(len(tools), 1)
            self.assertIn('memory_navigate', agent._hands_contract_text(WINDOW))
            self.assertEqual(agent._terminal_tool_loop(system='test', messages=[dict(role='user', content='маяк')],
                                                       tools=tools, max_iters=5), 'offline done')
        self.assertGreater(len(pieces), 1)
        self.assertEqual(''.join(pieces), self.seed['text'])
        receipts = [e for e in self.manager.iter_events(run.run_id) if e['kind'] == 'tool_result']
        self.assertEqual(len(receipts), len(calls))
        for row in receipts:
            self.assertEqual(row['metadata']['projection'], 'memory_navigate')

    def test_pointer_link_follow_and_stale_owner_revocation(self):
        self.activate()
        with patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='on'), self.turn():
            for lang in frame_language.LANGUAGES:
                with frame_language.use(lang):
                    for name in ('memory_navigate', 'memory_link'):
                        schema = json.loads(agent.tool_describe(name))
                        self.assertEqual(schema['name'], name)
                        self.assertNotIn('edition_private', schema['input_schema']['properties'])
                        self.assertNotIn('edition_botapi_account', schema['input_schema']['properties'])
            def call(name='memory_navigate', **args):
                return json.loads(agent.tool_call(name, json.dumps(args)))
            hits = call(action='search', corpus='history', mode='fts', query='localword')
            self.assertTrue(hits['ok'], hits)
            left, right = hits['results']
            link = dict(action='connect', address=left['address'], version=left['version'],
                        relation='reply', target=right['address'], target_version=right['version'])
            result = call('memory_link', **link)
            self.assertTrue(result['ok'], result)
            follow = call(action='follow', corpus='history', address=left['address'], version=left['version'])
            self.assertEqual(follow['results'][0]['address'], right['address'])
            self.config.write_text('{"owner":{"name":"Changed"}}', encoding='utf8')
            self.assertFalse(call(action='search', corpus='places', query='маяк')['ok'])
            self.assertFalse(call('memory_link', **link)['ok'])

    def test_window_word_search_uses_live_bot_account_and_rechecks_edits_and_deletes(self):
        from types import SimpleNamespace
        import botapi
        cfg = dict(owner=dict(name='Offline'), agent=dict(name='Helene'),
                   telegram=dict(owner_id='11', bot_token='fixture'))
        self.config.write_text(json.dumps(cfg), encoding='utf8')
        client = SimpleNamespace(call=lambda name: {'id': 99, 'username': 'fixture_bot'})
        with patch.object(botapi.BotClient, 'from_config', return_value=client), \
                patch.object(life, 'botapi_archive_guard', None):
            bot = botapi.BotTransport(agent, self.tmp, life, cfg)
            self.adapter.telegram = lambda: bot
            bot.refresh_identity()
            peer = '-100447'
            topic = peer + '__topic__17'
            for room in ('11', topic):
                bot.rooms.describe(room, is_dm=room.isdecimal(), title='Offline')
                bot.rooms.record(room, 'orchid ' + room, source_id='52', sender='Alex',
                                 outgoing=False, ts=1798000010)
            self.activate()
            with self.turn():
                def navigate(action='search', **args):
                    result = agent.tool_memory_navigate(action, corpus='places', mode='fts', **args)
                    return json.loads(result)

                page = navigate(query='orchid')
                self.assertTrue(page['ok'], page)
                hits = {r['chat']: r for r in page['results']}
                self.assertEqual(set(hits), {'11', topic}, page)
                refs = {chat: dict(address=row['address'], version=row['version']) for chat, row in hits.items()}
                for chat in refs:
                    self.assertIn('orchid ' + chat, navigate('open', **refs[chat])['results'][0]['text'])
                # Mutable Desk rows are not append-only Telegram reply receipts.
                self.assertEqual(navigate('replies', **refs[topic])['reason'],
                                 'direct_reply_evidence_unavailable')
                bot.rooms.record(topic, 'hibiscus', source_id='52', sender='Alex', outgoing=False,
                                 ts=1798000010, edited=True, edit_ts=1798000011)
                self.assertFalse(navigate('open', **refs[topic])['ok'])
                self.assertEqual([r['chat'] for r in navigate(query='orchid')['results']], ['11'])
                self.assertIn('hibiscus', navigate(query='hibiscus')['results'][0]['text'])
                bot.rooms.delete('11', [52])
                self.assertFalse(navigate('open', **refs['11'])['ok'])
                self.assertFalse(navigate(query='orchid')['results'])
                with patch.object(bot.rooms, 'account', '98'):
                    self.assertNotIn('hibiscus', str(navigate(query='hibiscus')))
