"""One remembered word, no known place, selection, annotation, model or network."""
import json
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

import agent
import archive_repair
import forks_runtime as runtime
import group_context as archive
import memory_life as life
import run_context
import telegram_routes as routes
import test_forks_navigation as navigation
from test_coverage_vs_current import ROOM, OTHER

MOVIE = 'В воскресенье идём в кино?'
POOL = 'В воскресенье идём в бассейн?'
REPLY = 'Билетов нет, давай в среду'
EDIT = 'Билетов нет, давай в четверг'
SEARCH = dict(action='search', query='воскресенье', limit=1)


def ref(hit):
    return dict(address=hit['address'], version=hit['version'])


def navigate(action, **args):
    return json.loads(agent.tool_memory_navigate(action, corpus='places', mode='fts', **args))


@unittest.skipUnless(os.name == 'posix', 'Life projection requires flock')
class BlindJourney(unittest.TestCase):
    def setUp(self):
        self.turn = navigation.Navigation()
        self.turn.setUp()  # synthetic owner DM, running RunContext and isolated Life
        self.addCleanup(self.turn.doCleanups)
        self.addCleanup(self.turn.tearDown)
        self.enterContext(patch.multiple(archive, BASE=life.BASE, MEM_DIR=life.MEM_DIR,
            STATE_DIR=routes.DIR, GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}, _MAP_SIGNATURES={}))
        self.enterContext(patch.object(archive_repair, 'BASE', life.BASE))
        self.enterContext(patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR='', PRAXIS_KEAT_CAPTURE='off'))
        for peer in (ROOM, OTHER):
            routes.observe(peer, kind='get_forum_topics_ok', message_id=1)

    def record(self, peer, mid, text, *, reply=None, edited_at=None):
        # Incoming replies need the producer's explicit Life stamp. The line itself
        # deliberately does not contain a quote or a synthetic link to its parent.
        chat = peer + '__topic__17'
        stamp = 1_700_000_000 + mid + (100 if peer == OTHER else 0)
        order = 1 if edited_at else None
        source = None if edited_at else dict(source_id=str(mid), direction='in', line='Николай: ' + text)
        self.assertTrue(archive.observe_message(peer_id=peer, topic_id=17, message_id=mid,
            timestamp=stamp, sender_id=2, sender_name='Николай', reply_to_message_id=reply,
            text=text, origin='live', life_source=source, edited_at=edited_at, revision_order=order,
            reply_scope='local'))
        sid, direction, line = archive.epoch_life_signature(archive.latest_message(peer, mid))
        event = life.record_message(chat, line, actor='Николай', direction=direction, is_dm=False,
            ts=edited_at or stamp, source_id=sid, revision_order=order,
            dedupe_key=f'telegram:{chat}:{sid}:{direction}')
        if edited_at:
            life.note_message_revision(chat, mid, line, actor='Николай', ts=edited_at)
        return event

    def page(self, **args):
        response = navigate(**args)
        self.assertTrue(response['ok'], response)
        self.assertIs(response['coverage']['partial'], True)
        return response

    def one(self, action, hit):
        result, = self.page(action=action, **ref(hit))['results']
        return result

    def test_partial_archive_write_does_not_block_other_peer_open(self):
        self.record(ROOM, 31, MOVIE)
        self.record(ROOM, 33, REPLY, reply=31)
        self.record(OTHER, 31, POOL)
        self.turn.start()
        pool, movie = self.page(action='search', query='воскресенье')['results']
        self.assertTrue(archive.observe_message(peer_id=OTHER, topic_id=17, message_id=31,
            timestamp=1_700_000_131, sender_id=2, sender_name='Николай', reply_to_message_id=None,
            text='Задержка', origin='live', edited_at=1_700_000_300, revision_order=1))
        self.assertFalse(navigate(**SEARCH)['ok'])
        self.assertFalse(navigate('open', **ref(pool))['ok'])
        self.assertIn(REPLY, self.one('replies', movie)['text'])

    def test_one_word_to_folded_movie_then_reply_without_the_word(self):
        seed = self.record(ROOM, 31, MOVIE)
        self.turn._compact([seed], chat=seed['chat_id'], summary='Обсуждали планы.')
        self.record(ROOM, 32, 'А я уехал.')  # proximity alone is not a reply
        self.record(ROOM, 33, REPLY, reply=31)
        self.record(OTHER, 31, POOL)
        self.record(OTHER, 33, 'Дорожка свободна', reply=31)
        store = self.enterContext(runtime.Store())
        store.import_room('42')  # neither group is the initial warm cut
        self.enterContext(runtime.activate(store))

        first = self.page(**SEARCH)
        pool, = first['results']
        self.assertIn(POOL, pool['text'])
        self.assertEqual(first['next_offset'], 1)
        self.assertTrue(first['link_version'])
        last = self.page(**SEARCH, offset=first['next_offset'], link_version=first['link_version'])
        self.assertIsNone(last['next_offset'])
        movie, = last['results']
        self.assertIn(MOVIE, movie['text'])
        self.assertTrue(movie['covered'])
        self.assertNotEqual(pool['chat'], movie['chat'])
        self.assertEqual(pool['source_id'], movie['source_id'])

        # From here on the only inputs are exact references returned by the tool.
        original = self.one('open', movie)
        self.assertEqual(original['text'], seed['text'])
        reply = self.one('replies', original)
        self.assertEqual((reply['relation'], reply['direction']), ('telegram_reply', 'incoming'))
        self.assertEqual((reply['chat'], reply['source_id']), (original['chat'], '33'))
        self.assertEqual(self.one('open', reply)['text'], 'Николай: ' + REPLY)
        self.assertIn('Дорожка свободна', self.one('replies', pool)['text'])

        changed = self.record(ROOM, 33, EDIT, reply=31, edited_at=1_700_000_200)
        stale = navigate('open', **ref(reply))
        self.assertFalse(stale['ok'])
        self.assertEqual(stale['reason'], 'source_missing_changed_or_withdrawn')
        self.assertNotIn(REPLY, str(stale))
        current = self.one('replies', original)
        self.assertNotEqual(ref(current), ref(reply))
        self.assertEqual(self.one('open', current)['text'], changed['text'])
        self.assertIn(EDIT, current['text'])
        self.assertEqual(self.one('open', movie)['text'], seed['text'])
        self.assertEqual(navigate(**SEARCH, offset=1, link_version=first['link_version'])['reason'],
                         'places_changed_restart_search')

        # Even the owner speaking in a group cannot reuse the private references.
        group = replace(self.turn.ctx, chat_id=pool['chat'], room_id=OTHER, is_dm=False)
        self.turn.bind(group)
        with run_context.bind_run(replace(self.turn.current, scope=group.scope,
                origin_chat_id=group.chat_id, delivery_chat_id=group.chat_id)):
            local = json.loads(agent.tool_memory_navigate(**SEARCH, corpus='history', mode='fts'))
            self.assertTrue(local['ok'], local)
            self.assertEqual(local['coverage']['conversation'], pool['chat'])
            self.assertIs(local['coverage']['partial'], True)
            self.assertEqual([ref(hit) for hit in local['results']], [ref(pool)])
            for request in (SEARCH, dict(action='open', **ref(movie)), dict(action='replies', **ref(movie))):
                refused = navigate(**request)
                self.assertFalse(refused['ok'], refused)
                for text in (MOVIE, POOL, REPLY, EDIT):
                    self.assertNotIn(text, str(refused))
