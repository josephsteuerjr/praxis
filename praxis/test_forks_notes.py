"""Read back her own words, not a classification from a memory index."""
import os
import unittest
from dataclasses import replace

import authored_notes
import run_context
import test_forks_navigation as nav


def lookup(action='search', **kw):
    return nav.lookup(action=action, corpus='notes', **kw)


def ref(row):
    return {key: row[key] for key in ('address', 'version')}


@unittest.skipUnless(os.name == 'posix', 'requires Store')
class Notes(unittest.TestCase):
    def setUp(self):
        self.turn = nav.Navigation()
        self.turn.setUp()
        self.addCleanup(self.turn.doCleanups)
        self.addCleanup(self.turn.tearDown)
        self.store = self.turn.start()
        self.ledger = authored_notes.AuthoredNoteLedger(self.store.root.parent)

    def test_same_length_replacement_stale_open_paging_and_closed(self):
        text = 'Ж' * 3001 + ' Гипотеза: поздняя квитанция сбрасывает решение.'
        first = self.ledger.write(text)
        page = lookup(query='ПоЗдНяя квитанция')
        hit, = page['results']
        self.assertTrue(hit['truncated'])
        self.assertTrue(page['coverage']['partial'])
        one, = lookup('open', **ref(hit))['results']
        two, = lookup('open', offset=one['next_offset'], **ref(hit))['results']
        self.assertEqual(one['text'] + two['text'], text)
        path = self.ledger.events_path
        path.write_bytes(path.read_bytes().replace('Гипотеза'.encode(), 'Проверка'.encode()))
        self.assertFalse(lookup('open', **ref(hit))['ok'])
        self.assertFalse(lookup(query='гипотеза')['results'])
        self.ledger.write('поздняя квитанция рядом')
        page = lookup(query='квитанция', limit=1)
        args = dict(query='квитанция', offset=page['next_offset'], link_version=page['link_version'])
        self.assertEqual(len(lookup(**args)['results']), 1)
        self.ledger.close(first['id'], reason='личная причина')
        self.assertFalse(lookup(**args)['ok'])
        closed, = lookup(query='проверка')['results']
        self.assertEqual(closed['status'], 'closed')
        self.assertNotIn('личная причина', str(closed))

    def test_scope_and_invalid_source(self):
        self.ledger.write('сигнал здесь', scope='chat', chat_id='42')
        self.ledger.write('сигнал там', scope='chat', chat_id='123')
        self.ledger.write('сигнал сейчас', scope='run', run_id=self.turn.current.run_id)
        self.ledger.write('сигнал потом', scope='run', run_id='other')
        hits = lookup(query='сигнал')['results']
        self.assertEqual({h['text'] for h in hits}, {'сигнал здесь','сигнал сейчас'})
        self.assertFalse(lookup(action='similar', **ref(hits[0]))['ok'])
        with run_context.bind_run(replace(self.turn.current, delivery_chat_id='55')):
            self.assertFalse(lookup('open', **ref(hits[0]))['ok'])
        path = self.ledger.events_path
        path.write_bytes(path.read_bytes() + b'{')
        self.assertFalse(lookup(query='сигнал')['ok'])
        path.unlink()
        self.assertFalse(lookup(query='сигнал')['ok'])
