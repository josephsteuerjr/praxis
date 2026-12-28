"""Synthetic model, actual turn and WAL, no Telegram delivery or subprocesses."""
from __future__ import annotations

import json
import os
import unittest
from dataclasses import asdict, replace
from unittest.mock import patch

import agent
import forks_runtime as fr
import memory_fts
import run_context
import run_manager
from forks_recall import Recall
from forks_runs import RunSelection
from test_coverage_vs_current import Base, ROOM, OTHER
import test_group_compact_roundtrip as flow


def lookup(**args):
    return json.loads(agent.TOOL_IMPL['memory_navigate'](**args))


def call(cid, tool, **args):
    return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[
        dict(type='tool_use', id=cid, name=tool, input=args)])


def result(messages, cid):
    block, = [b for m in messages if isinstance(m['content'], list)
              for b in m['content'] if b.get('tool_use_id') == cid]
    return json.JSONDecoder().raw_decode(block['content'].lstrip())[0]


@unittest.skipUnless(os.name == 'posix', 'POSIX only')
class Navigation(Base):
    def setUp(self):
        super().setUp()
        self.ctx = agent.ChannelContext(chat_id='42', principal_id=42, owner=True)
        self.manager = run_manager.RunManager(self.tmp)
        self.enterContext(patch.object(agent, '_RUN_MANAGER', self.manager))
        self.enterContext(patch.object(agent.social, 'owner_id', return_value=42))
        self.enterContext(patch.object(agent, 'TOOL_CEILING_SEC', 0))
        self.current = run_context.RunContext.create(kind='chat_turn', goal='navigation',
            principal_id='42', scope='owner', origin_chat_id='42', delivery_chat_id='42')
        self.manager.create(self.current, 'fixture')
        self.manager.transition(self.current.run_id, 'running')
        self.current = self.manager.context(self.current.run_id)
        self.enterContext(run_context.bind_run(self.current))
        self.bind(self.ctx)

    def bind(self, ctx):
        token = agent._TURN_CHANNEL.set(ctx)
        self.addCleanup(agent._TURN_CHANNEL.reset, token)

    def start(self, **kwargs):
        store = self.enterContext(fr.Store(**kwargs))
        store.import_room(ROOM)
        self.enterContext(fr.activate(store))
        self.pins = store.root / '.state' / 'forks-runs.json'
        return store

    def recap(self, name, text, **extra):
        self.manager.create(replace(self.current, run_id=name, status='pending', **extra), 'fixture')
        self.manager.transition(name, 'running')
        self.manager.transition(name, 'done')
        manifest = self.manager.write_recap(name, text, promote=False)
        return RunSelection(name, manifest['recap']['sha256'])

    def select(self, *choices):
        self.pins.write_text(json.dumps(dict(schema='praxis.forks.runs.v1', owner_id='42',
                                             sources=[asdict(c) for c in choices])), 'utf-8')

    def test_closed_runs_incremental_revoke_duplicate_and_exact_paging(self):
        encoded = []
        def encode(texts):
            encoded.extend(texts)
            return [[1., 0.] for _ in texts]
        store = self.start(recall=self.enterContext(Recall(encode=encode, model='synthetic')))
        search = dict(action='search', corpus='runs', mode='fts', query='маримба')
        self.assertEqual(lookup(**search)['coverage'], 'no_selected_runs')
        text = 'Жёлтая маримба ' + '🎼' * 4100
        public = self.recap('ordinary', text)
        private = self.recap('private', text, work_id='case-desk-' + 'e' * 32)
        third = self.recap('third', 'план')
        self.select(private, public)
        page = lookup(**search)
        self.assertTrue(page['ok'], page)
        self.assertNotIn('run:private', str(page))
        hit, = page['results']
        self.assertEqual(hit['address'], public.address)
        self.assertTrue(hit['truncated'])
        self.assertEqual(encoded, [text + '\n'])
        self.select(public, private, third)
        self.assertEqual(lookup(**search)['results'], [hit])
        self.assertEqual(encoded, [text + '\n', 'план\n'])
        ref = dict(corpus='runs', address=hit['address'], version=hit['version'])
        one, = lookup(action='open', **ref)['results']
        two, = lookup(action='open', offset=one['next_offset'], **ref)['results']
        self.assertEqual(one['text'] + two['text'], text + '\n')
        self.assertIsNone(two['next_offset'])
        self.assertEqual(lookup(action='similar', **ref)['results'][0]['address'], third.address)
        self.assertFalse(store.recall.search('маримба', visibility='runs:private', mode='fts'))
        self.select(private, third)
        self.assertFalse(lookup(action='open', **ref)['ok'])
        self.assertFalse(lookup(**search)['results'])
        self.assertEqual(encoded, [text + '\n', 'план\n'])
        self.select(public, private)
        self.assertEqual(lookup(**search)['results'], [hit])
        (self.manager.path('ordinary') / 'RECAP.md').write_bytes(b'changed')
        self.assertFalse(lookup(action='open', **ref)['ok'])
        self.assertFalse(lookup(**search)['results'])

    def test_closed_runs_lexical_survives_native_failure_and_vectors_retry(self):
        import forks_recall
        self.enterContext(patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR='/synthetic'))
        load = self.enterContext(patch.object(forks_recall, 'LocalMiniLM', side_effect=LookupError('private path')))
        store = self.start()
        first = self.recap('ordinary', 'маримба')
        second = self.recap('additional', 'колокол')
        self.select(first)
        search = dict(action='search', corpus='runs', query='маримба')
        load.assert_not_called()
        hit, = lookup(**search, mode='fts')['results']
        self.assertEqual(hit['address'], first.address)
        self.select(first, second)
        page = lookup(**search)
        self.assertEqual((page['mode'], page['coverage']['error']), ('fts', 'vector_unavailable'))
        self.assertEqual(page['results'], [hit])
        self.assertNotIn('private path', str(page))
        self.assertEqual(lookup(**search, mode='vector'), dict(ok=False, reason='vector_unavailable'))
        load.side_effect = None
        load.return_value = lambda texts: [[1, 0] for _ in texts]
        similar = dict(action='similar', corpus='runs', address=first.address, version=hit['version'])
        self.assertEqual(lookup(**similar)['results'][0]['address'], second.address)
        self.select(second)
        self.assertFalse(lookup(**similar)['results'])
        self.assertFalse(store.recall.search('маримба', visibility='runs:private', mode='fts'))

    def test_no_owner_by_scope_or_legacy_globals(self):
        self.start()
        self.select(self.recap('ordinary', 'marimba'))
        search = dict(action='search', query='marimba', corpus='runs')
        self.assertTrue(lookup(**search)['results'])
        for ctx in [None, replace(self.ctx, is_dm=False), replace(self.ctx, unattended_mail=True),
                    replace(self.ctx, principal_id=43), replace(self.ctx, chat_id='43'),
                    replace(self.ctx, room_id='-123'), replace(self.ctx, owner=False, _scope_override='owner')]:
            self.bind(ctx)
            self.assertFalse(lookup(**search)['ok'])
        self.bind(self.ctx)
        for run in [None, replace(self.current, delivery_chat_id='-123'),
                    replace(self.current, scope='group'), replace(self.current, principal_id='43')]:
            with run_context.bind_run(run):
                self.assertFalse(lookup(**search)['ok'])
        self.bind(agent.ChannelContext(principal_id='praxis:self', _scope_override='owner'))
        with run_context.bind_run(replace(self.current, kind='wake', principal_id='praxis:self',
                                           origin_chat_id=None, delivery_chat_id=None)):
            self.assertTrue(lookup(**search)['results'])
        self.pins.write_text('{"secret":"malformed', 'utf-8')
        self.bind(self.ctx)
        failed = lookup(**search)
        self.assertFalse(failed['ok'])
        self.assertNotIn('secret', str(failed))

    def test_wal_projection_survives_nested_hand_and_cursor(self):
        self.start()
        marker = 'archivedgem'
        self.select(self.recap('ordinary', marker))
        outer = dict(run_id=self.current.run_id, call_id='outer', tool='python')
        self.manager.start_tool(self.current.run_id, 'outer', 'python', {})
        with agent._tool_scope(outer):
            bridge = agent._AgentHandRuntime(outer)
            result = bridge.dispatch('request', 'memory_navigate',
                                     dict(action='search', query=marker, corpus='runs'))
            self.assertIn(marker, result['content'])
            self.assertTrue(outer['_memory_projection'])
            self.assertNotIn(marker, agent._tool_trace_line('python', {}, result['content'], outer))
            metadata = agent._tool_result_metadata((), outer)
            ref = self.manager.store_result(self.current.run_id, result['content'], name='python',
                                            call_id='outer', metadata=metadata)
            agent._tool_trace_event('tool_model_response', text=result['content'])
        for index, key in enumerate((ref['path'], ref['result_id'], ref['path'].replace('/', '/./'))):
            cursor = dict(run_id=self.current.run_id, call_id=f'cursor-{index}', tool='read_run_result')
            with agent._tool_scope(cursor):
                page = agent.tool_read_run_result(key)
                self.assertIn(marker, page)
                self.assertTrue(cursor['_memory_projection'])
                agent._tool_trace_event('tool_model_response', text=page)
        self.manager.append_event(self.current.run_id, 'tool_model_response', text='ordinaryreply')
        path = self.manager.path(self.current.run_id) / 'events.jsonl'
        self.assertIn(marker, path.read_text('utf-8'))
        source = memory_fts.Source(path, path.relative_to(self.tmp).as_posix(), 'run_event', 'owner')
        chunks, errors = memory_fts._source_chunks(source)
        self.assertFalse(errors)
        self.assertIn('ordinaryreply', str(chunks))
        self.assertNotIn(marker, str(chunks))

    def test_links_after_first_page_and_deleted_source(self):
        root = self._msg(1, 'project')
        updates = [self._msg(i, f'reply {i}') for i in range(2, 6)]
        store = self.start()
        store.select(ROOM, [(root['id'], [])] + [(u['id'], [('reply', root['id'])]) for u in updates])
        self.bind(agent.ChannelContext(chat_id=ROOM, is_dm=False, principal_id=2))
        with run_context.bind_run(None):
            hit, = lookup(action='search', query='project')['results']
            args = dict(action='follow', address=hit['address'], version=hit['version'], limit=2)
            first = lookup(**args)
            second = lookup(**args, offset=first['next_offset'], link_version=first['link_version'])
            self.assertIsNone(second['next_offset'])
            self.assertCountEqual([r['text'] for r in first['results'] + second['results']],
                                  [u['text'] for u in updates])
            store.select(ROOM, [(root['id'], [])] + [(u['id'], [('reply', root['id'])]) for u in updates[1:]])
            changed = lookup(**args, offset=first['next_offset'], link_version=first['link_version'])
            self.assertEqual(changed['reason'], 'links_changed_restart_follow')
            self._delete(1)
            self.assertFalse(lookup(**args)['ok'])

    def test_schema_and_current_group_scope(self):
        a = self._msg(1, 'shared')
        b = self._msg(1, 'shared', chat=OTHER)
        self.assertNotIn('memory_navigate', {t.get('name') for t in agent.catalog_tools_for(self.ctx)})
        store = self.start()
        store.select(ROOM, [(a['id'], [])])
        store.select(OTHER, [(b['id'], [])])
        with run_context.bind_run(None):
            self.bind(agent.ChannelContext(chat_id=ROOM, is_dm=False, principal_id=2))
            hit, = lookup(action='search', query='shared')['results']
            self.assertEqual(hit['address'], 'life:' + a['id'])
            self.bind(agent.ChannelContext(chat_id=OTHER, is_dm=False, principal_id=2))
            self.assertFalse(lookup(action='open', address=hit['address'], version=hit['version'])['ok'])
            self.assertFalse(lookup(action='search', mode='vector', query='shared')['ok'])
        self.assertFalse(agent._tool_has_side_effect('memory_navigate', {}))
        self.assertNotIn('memory_navigate', {t.get('name') for t in agent.catalog_tools_for(
            replace(self.ctx, unattended_mail=True))})
        with patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off'):
            self.assertIn('memory_navigate', {t.get('name') for t in agent.offered_tools_for(self.ctx)})


@unittest.skipUnless(os.name == 'posix', 'POSIX only')
class GroupRoundTrip(unittest.TestCase):
    def test_schema_search_follow_open_at_model_boundary(self):
        group = flow.OrdinaryGroupCompact()
        group.setUp()
        self.addCleanup(group.doCleanups)
        self.addCleanup(group.tearDown)
        a = group._msg(1, 'Mail принят')
        b = group._msg(2, 'Пока только подготовлен')
        group._compact([a, b], summary='Вчера обсуждали проект.')
        group._msg(3, 'добрый день')
        flow.ml.record_message(ROOM, 'Praxis: привет', actor='Praxis', direction='out',
                               source_id='4', ts=4., is_dm=False)
        calls = []
        def provider(role, *, messages, tools, **kwargs):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                self.assertIn('memory_navigate', str(kwargs['system']))
                self.assertNotIn('Пока только', str(messages))
                return call('find', 'call', name='memory_navigate',
                            args_json=json.dumps(dict(action='search', query='Mail')))
            if len(calls) == 2:
                hit, = result(messages, 'find')['results']
                self.assertEqual(hit['incoming'], ['objection'])
                return call('next', 'call', name='memory_navigate', args_json=json.dumps(dict(
                    action='follow', address=hit['address'], version=hit['version'])))
            if len(calls) == 3:
                hit, = result(messages, 'next')['results']
                self.assertEqual(hit['relation'], 'objection')
                return call('read', 'call', name='memory_navigate', args_json=json.dumps(dict(
                    action='open', address=hit['address'], version=hit['version'])))
            self.assertEqual(result(messages, 'read')['results'][0]['text'], b['text'])
            return call('close', 'end_turn', outcome='done')
        with fr.Store() as store:
            store.import_room(ROOM)
            store.select(ROOM, [(a['id'], []), (b['id'], [('objection', a['id'])])])
            with fr.activate(store), patch.object(agent.llm, 'chat', provider):
                group._msg(5, 'Mail?')
                group.turn(5, 'Mail?')
            self.assertEqual(len(calls), 4)
