"""Current originals without words; one disclosure cut across both rankings."""
from contextlib import contextmanager
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import agent
import archive_repair
import forks_history as history
import forks_runtime as runtime
import forks_semantic as semantic
import group_context as gc
import memory_life as life
import run_context
import telegram_routes as routes
from test_coverage_vs_current import Base, ROOM, OTHER
from test_forks_navigation import lookup
from test_forks_semantic import Fake


class BrowseIndex(unittest.TestCase):
    def test_sparse_deep_alias_seek_after_analyze(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        history.init(db)
        cut = history.View(ROOM, ROOM, ('A', 'B'), (1, 2), {})
        db.executemany('INSERT INTO history_item(eid,place,chat,version) VALUES(?,?,?,?)',
                       ((str(i), ROOM, 'A' if i == 2 else 'B' if i == 7 else 'other', 'v')
                        for i in range(1, 10001)))
        db.execute('ANALYZE')
        steps = []
        db.set_progress_handler(lambda: steps.append(1), 1)
        self.assertEqual(history._browse(db, cut, 8000, 3), [7, 2])
        self.assertEqual(history._browse(db, cut, 7, 3), [2])
        db.set_progress_handler(None, 0)
        self.assertLess(len(steps), 500)


def nav(action, **kwargs):
    return lookup(action=action, corpus='history', **kwargs)


def cursor(page):
    return dict(offset=page['next_offset'], link_version=page['link_version'])


@unittest.skipUnless(os.name == 'posix', 'Store uses POSIX locks')
class HistoryPages(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))
        self.enterContext(patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR=''))
        self.enterContext(run_context.bind_run(None))
        self.ctx = agent.ChannelContext(chat_id=ROOM, is_dm=False, principal_id=2)
        token = agent._TURN_CHANNEL.set(self.ctx)
        self.addCleanup(agent._TURN_CHANNEL.reset, token)

    def start(self):
        store = self.enterContext(runtime.Store())
        store.import_room(ROOM)
        self.enterContext(runtime.activate(store))
        return store

    def test_real_schema_cursor_and_proof_of_folded_tokenless_original(self):
        marker = life.record_message(ROOM, '✈️', actor='Аня', source_id='1', ts=1.)
        self._compact([marker])
        self._msg(2, 'tram')
        self._msg(3, 'tram')
        self._msg(5, 'ghp_' + 'X' * 32)
        self.start()
        with patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off'):
            tool, = [t for t in agent.offered_tools_for(self.ctx) if t.get('name') == 'memory_navigate']
            self.assertIn('browse', tool['input_schema']['properties']['action']['enum'])
        with patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='on'):
            described = json.loads(agent.tool_describe('memory_navigate'))
            self.assertEqual(described['input_schema'], tool['input_schema'])
            args = dict(action='browse', corpus='history', limit=2)
            block, dispatched, note = agent._unwrap_dispatch(dict(name='call', input=dict(
                name='memory_navigate', args_json=json.dumps(args))))
            self.assertTrue(dispatched, note)
            first = json.loads(agent.TOOL_IMPL[block['name']](**block['input']))
        self.assertTrue(first['ok'], first)
        self.assertEqual(first['coverage']['indexed'], 3)
        self.assertEqual(first['coverage']['searchable'], 2)
        self.assertEqual([h['source_id'] for h in first['results']], ['3', '2'])
        self.assertFalse(nav('search', mode='fts', query='tram', **cursor(first))['ok'])
        self.assertFalse(nav('browse', offset=2)['ok'])
        self._msg(4, 'foreign', chat=OTHER)
        last = nav('browse', **cursor(first))
        self.assertIsNone(last['next_offset'])
        hit, = last['results']
        self.assertTrue(hit['covered'])
        self.assertEqual(hit['address'], 'life:' + marker['id'])
        ref = dict(address=hit['address'], version=hit['version'])
        self.assertEqual(nav('open', **ref)['results'][0]['text'], '✈️')
        for corpus in ('room', 'profile', 'runs'):
            self.assertFalse(lookup(action='browse', corpus=corpus)['ok'])
        self._edit(1, 'changed')
        self.assertFalse(nav('open', **ref)['ok'])
        self.assertFalse(nav('browse', **cursor(first))['ok'])
        self._delete(1)
        self.assertEqual([h['source_id'] for h in nav('browse')['results']], ['3', '2'])

    def test_no_words_requires_vector_or_explicit_browse(self):
        life.record_message(ROOM, '✈️', actor='Аня', source_id='1', ts=1.)
        self._msg(2, 'tram')
        store = self.start()
        for mode in ('hybrid', 'fts'):
            response = nav('search', query='✈️', mode=mode)
            self.assertFalse(response['ok'])
            self.assertIn('browse', response['reason'])
        store._semantic_encoder = Fake()
        self.assertFalse(nav('search', query='✈️')['ok'])
        semantic.drain(store, ROOM)
        found = nav('search', query='✈️', limit=1)
        self.assertEqual(found['mode'], 'vector')
        self.assertEqual(found['results'][0]['text'], '✈️')
        self.assertEqual(found['coverage']['semantic']['ready'], 2)
        self.assertNotIn('link_version', found)
        mixed = nav('search', query='tram', limit=1)
        self.assertEqual(mixed['mode'], 'hybrid')
        self.assertEqual(mixed['results'][0]['source_id'], '2')
        self.assertNotIn('link_version', mixed)

    def test_status_and_disabled_fallback_report_one_cut(self):
        self._msg(1, 'tram')
        self.start()
        scope = history.scope
        cuts = []

        @contextmanager
        def append_between_reads(*args, **kwargs):
            with scope(*args, **kwargs) as view:
                cuts.append(view)
                yield view
            self._msg(len(cuts) + 1, 'tram')

        with patch.object(history, 'scope', append_between_reads):
            for count, action in enumerate(('status', 'search'), 1):
                page = nav(action, **(dict(query='tram') if action == 'search' else {}))
                self.assertEqual(len(cuts), count)
                self.assertEqual(page['coverage']['indexed'], count)
                self.assertEqual(page['coverage']['semantic']['total'], count)

    def test_topic_narrowing_during_rank_and_across_pages(self):
        alias = ROOM + '__topic__49'
        self._msg(1, 'tram elsewhere', chat=alias)
        self._msg(2, 'tram here')
        life.bind_place(ROOM, [alias])
        store = self.start()
        store._semantic_encoder = Fake()
        semantic.drain(store, ROOM)
        first = nav('browse', limit=1)
        score = semantic._scores

        def narrow(rows, query):
            self.assertEqual(store.lock.depth, 0)
            routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
            return score(rows, query)

        with patch.object(semantic, '_scores', narrow):
            result = nav('search', query='tram')
        self.assertEqual(result['mode'], 'fts')
        self.assertEqual(result['coverage']['indexed'], 1)
        progress = result['coverage']['semantic']
        self.assertEqual((progress['total'], progress['ready']), (1, 1))
        self.assertTrue(progress['gaps'] and progress['partial'])
        self.assertNotIn('elsewhere', str(result))
        self.assertFalse(nav('browse', **cursor(first))['ok'])
        self.assertEqual([r['chat'] for r in nav('browse')['results']], [ROOM])

    def test_edit_and_reencode_during_rank(self):
        self._msg(1, 'tram before')
        self._msg(2, 'tram other')
        store = self.start()
        store._semantic_encoder = Fake()
        semantic.drain(store, ROOM)
        score = semantic._scores

        def change(rows, query):
            self._edit(1, 'tram after')
            semantic.drain(store, ROOM)
            return score(rows, query)

        with patch.object(semantic, '_scores', change):
            page = nav('search', query='tram')
        self.assertEqual(page['mode'], 'hybrid')
        self.assertNotIn('before', str(page))
        self.assertIn('after', str(page['results']))
        coverage = page['coverage']
        progress = coverage['semantic']
        self.assertEqual((coverage['events'], progress['events'], progress['ready']), (3, 3, 2))
        self.assertTrue(progress['partial'] and progress['gaps'])
