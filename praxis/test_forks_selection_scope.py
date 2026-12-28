"""One historical place, two current Telegram topics. Synthetic sources only."""
import os
import unittest
from unittest.mock import patch

import agent
import forks_runtime as runtime
import forks_selection as selection
import group_context as gc
import memory_life as life
import run_context
import telegram_routes as routes
import test_group_compact_roundtrip as flow
from forks_recall import Recall
from test_coverage_vs_current import Base, ROOM
from test_forks_navigation import call, lookup, result

ALIAS = ROOM + '__topic__49'


@unittest.skipUnless(os.name == 'posix', 'Store uses POSIX locks')
class SelectionScope(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}))
        self.enterContext(run_context.bind_run(None))

    def wake(self, chat):
        ctx = agent.ChannelContext(chat_id=chat, room_id=ROOM, is_dm=False, principal_id=2)
        token = agent._TURN_CHANNEL.set(ctx)
        self.addCleanup(agent._TURN_CHANNEL.reset, token)

    def test_two_way_split_whole_packet_open_follow_search_similar_and_hints(self):
        north = self._msg(60, 'northmarker', chat=ALIAS)
        south = self._msg(61, 'southmarker')
        claim = self._msg(62, 'claimmarker')
        dissent = self._msg(63, 'dissentmarker', chat=ALIAS)
        life.bind_place(ROOM, [ALIAS])
        cache = self.enterContext(Recall(encode=lambda texts: [[1., 0.] for _ in texts], model='fake'))
        store = self.enterContext(runtime.Store(recall=cache, hint_budget=5000))
        store.import_room(ROOM)
        self.enterContext(runtime.activate(store))
        store.select(ROOM, [(north['id'], []), (south['id'], []), (claim['id'], []),
                            (dissent['id'], [('objection', claim['id'])])])
        self.wake(ROOM)
        query = 'northmarker southmarker claimmarker dissentmarker'
        hits = lookup(action='search', corpus='room', query=query, mode='fts')['results']
        refs = {hit['address'][5:]: dict(address=hit['address'], version=hit['version']) for hit in hits}
        self.assertEqual(len(refs), 4)
        self.assertIn(dissent['id'], str(lookup(action='follow', **refs[claim['id']])))
        routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
        for chat, visible, hidden in [(ROOM, south, north), (ALIAS, north, south)]:
            self.wake(chat)
            expected = [visible['text']]
            for mode in ('fts', 'hybrid', 'vector'):
                by_tool = lookup(action='search', query=query, mode=mode)['results']
                direct = selection.navigate(store, chat, action='search', query=query, mode=mode)
                for rows in (by_tool, direct):
                    self.assertEqual([row['text'] for row in rows], expected)
            hint = store.hints(chat, query)
            self.assertIn(visible['id'], hint)
            self.assertFalse(store.hints(chat, hidden['text'].split()[-1]))
            self.assertFalse(store.hints(chat, 'claimmarker'))
            self.assertEqual(lookup(action='open', **refs[visible['id']])['results'][0]['text'], visible['text'])
            self.assertFalse(lookup(action='similar', **refs[visible['id']])['results'])
            for blocked in (claim, dissent, hidden):
                self.assertNotIn(blocked['id'], hint)
                self.assertNotIn(blocked['text'], hint)
                for action in ('open', 'follow', 'similar'):
                    page = lookup(action=action, **refs[blocked['id']])
                    self.assertFalse(page['ok'])
                    self.assertEqual(page['reason'], 'source_missing_changed_or_withdrawn')
        routes.observe_branches(ROOM, {49: None})
        self.assertIn(dissent['id'], store.hints(ROOM, 'claimmarker'))
        self.assertIn(claim['id'], str(lookup(action='follow', **refs[dissent['id']])))

    def test_scope_precedes_both_rankings_and_one_word_overflow(self):
        seed = self._msg(1, 'seed')
        visible = self._msg(2, 'shared a much longer visible message')
        hidden = [self._msg(i, 'shared privateword', chat=ALIAS) for i in [*range(3, 19), 21]]
        mixed = self._msg(19, 'privateword')
        dissent = self._msg(20, 'no', chat=ALIAS)
        life.bind_place(ROOM, [ALIAS])
        def encode(texts):
            return [[1., 1.] if text == visible['text'] else [1., 0.] for text in texts]
        cache = self.enterContext(Recall(encode=encode, model='synthetic'))
        store = self.enterContext(runtime.Store(recall=cache, hint_budget=30000))
        store.import_room(ROOM)
        self.enterContext(runtime.activate(store))
        store.select(ROOM, [(r['id'], []) for r in [seed, visible, *hidden, mixed]] +
                     [(dissent['id'], [('objection', mixed['id'])])])
        self.wake(ROOM)
        original = lookup(action='search', mode='fts', query='seed')['results'][0]
        ref = dict(address=original['address'], version=original['version'])
        routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
        self.assertFalse(lookup(action='search', mode='fts', query='privateword')['results'])
        # A valid seed is itself a vector candidate. Exclude it for similar;
        # for search the seed and the weaker visible match must both survive.
        for mode in ('fts', 'hybrid', 'vector'):
            hits = lookup(action='search', query='shared', mode=mode, limit=2)['results']
            expected = [visible] if mode == 'fts' else [visible, seed]
            self.assertCountEqual([hit['text'] for hit in hits], [r['text'] for r in expected])
        hit, = lookup(action='similar', limit=1, **ref)['results']
        self.assertEqual(hit['text'], visible['text'])
        self.assertTrue(store.revoke(ROOM, seed['id']))
        self.assertIsNone(selection.navigate(store, ROOM, action='similar', **ref))
        self.assertFalse(lookup(action='similar', **ref)['ok'])

    def test_hybrid_failure_rechecks_live_scope_and_marks_lexical_fallback(self):
        hidden = self._msg(60, 'trolley hiddenmarker', chat=ALIAS)
        visible = self._msg(61, 'trolley allowedmarker')
        life.bind_place(ROOM, [ALIAS])
        def encode(texts):
            if store.lock.depth or routes._LOCK.locked():
                raise AssertionError('encoder called under lock')
            routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
            raise LookupError('backenddetails')
        cache = self.enterContext(Recall(encode=encode, model='fake'))
        store = self.enterContext(runtime.Store(recall=cache))
        store.import_room(ROOM)
        self.enterContext(runtime.activate(store))
        store.select(ROOM, [(hidden['id'], []), (visible['id'], [])])
        self.wake(ROOM)
        page = lookup(action='search', query='trolley')
        self.assertEqual(page['mode'], 'fts')
        self.assertEqual(page['coverage'], dict(partial=True, error='vector_unavailable',
                         scope='selected_packets_here_only',
                         alternative='history with mode=fts for indexed Life in this conversation'))
        self.assertEqual([row['text'] for row in page['results']], [visible['text']])
        self.assertNotIn('backenddetails', str(page))
        self.assertEqual(lookup(action='search', query='trolley', mode='vector'),
                         dict(ok=False, reason='vector_unavailable'))

    def test_credential_in_source_id_excludes_original_and_tracked_edit(self):
        fake = 'ghp_' + 'X' * 32
        bad = self._msg(fake, 'inadmissible', ts=1.)
        clean = self._msg(2, 'tracked')
        with runtime.Store(hint_budget=1500) as store:
            store.import_room(ROOM)
            with self.assertRaisesRegex(ValueError, 'unavailable selection'):
                store.select(ROOM, [(bad['id'], [])])
            store.select(ROOM, [(clean['id'], [])], follow_current=True)
            self.assertIn(clean['id'], store.hints(ROOM, 'tracked'))
            with runtime.activate(store):
                life.record_message(ROOM, 'tracked edit', actor='Lee', direction='in',
                                    source_id='2:edit:' + fake, ts=10000.)
            self.assertFalse(store.hints(ROOM, 'tracked'))
        with runtime.Store(hint_budget=1500) as store:
            self.assertFalse(store.hints(ROOM, 'tracked'))
            self.assertFalse(selection.navigate(store, ROOM, action='search', query='tracked'))


@unittest.skipUnless(os.name == 'posix', 'Store uses POSIX locks')
class ScopedFrame(unittest.TestCase):
    def test_scoped_hints_and_nested_navigation_at_provider_boundary(self):
        group = flow.OrdinaryGroupCompact()
        group.setUp()
        self.addCleanup(group.doCleanups)
        self.addCleanup(group.tearDown)
        hidden = group._msg(60, 'trolley hiddenmarker', chat=ALIAS)
        visible = group._msg(61, 'trolley allowedmarker')
        life.bind_place(ROOM, [ALIAS])
        life.record_message(ROOM, 'Praxis: hello', actor='Praxis', direction='out',
                            source_id='62', is_dm=False, ts=62.)
        seen = []
        def provider(role, *, messages, system, **kwargs):
            seen.append(str((system, messages)))
            if len(seen) == 1:
                return call('find', 'call', name='memory_navigate',
                            args_json='{"action":"search","corpus":"room","query":"trolley"}')
            rows = result(messages, 'find')['results']
            self.assertEqual([row['text'] for row in rows], [visible['text']])
            return call('close', 'end_turn', outcome='done')
        with runtime.Store(hint_budget=2500) as store:
            store.import_room(ROOM)
            store.select(ROOM, [(hidden['id'], []), (visible['id'], [])])
            self.assertIn(hidden['id'], store.hints(ROOM, 'trolley'))
            routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
            with runtime.activate(store), patch.object(agent.llm, 'chat', provider):
                group._msg(63, 'trolley?')
                group.turn(63, 'trolley?')
        self.assertEqual(len(seen), 2)
        self.assertIn('life:' + visible['id'], seen[0])
        self.assertNotIn('hiddenmarker', str(seen))
        self.assertNotIn(hidden['id'], str(seen))
