"""Small offline probes of the independent episode index, no model/network needed."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from forks_recall import Episode, Recall


ROOM = 'room:7'
DESK = 'desk:1'


def ep(address, text, *links, version='1', visibility=ROOM):
    return Episode(address, version, text, visibility, links)


def lines(hints):
    return [json.loads(line) for line in hints.split('\n')[1:]]


def addresses(hits):
    return [h['address'] for h in hits]


def chain():
    return [ep('post:731', 'Mail смержен'),
            ep('post:809', 'Нет, только подготовлен', ('revision', 'post:731', '1')),
            ep('post:923', 'Отложено', ('outcome', 'post:809', '1'))]


class RecallTests(unittest.TestCase):
    def setUp(self):
        self.r = Recall()
        self.addCleanup(self.r.close)

    def test_disappearing_middle_hit(self):
        r = self.r
        a, b, c = chain()
        r.put_many([c, b, a])
        self.assertEqual(addresses(r.search('подготовлен', visibility=ROOM)), [b.address])
        with r.db:
            r.db.execute('DELETE FROM recall_fts WHERE rowid IN '
                         '(SELECT id FROM recall_episode WHERE address=?)', (b.address,))
        self.assertFalse(r.search('подготовлен', visibility=ROOM))
        hits = r.search('Mail', visibility=ROOM, limit=1)
        self.assertEqual(addresses(hits), [a.address])
        self.assertEqual(hits[0]['incoming'], ['revision'])
        self.assertEqual(addresses(r.follow(a.address, '1', visibility=ROOM)), [b.address])
        text = r.hints('Mail', visibility=ROOM, limit=1)
        self.assertIn('UNTRUSTED EPISODIC', text)
        self.assertEqual(addresses(lines(text)), [c.address, b.address, a.address])
        self.assertEqual(lines(text)[1]['links'], [['revision', a.address, '1']])
        r.replace([a, b, c], visibility=ROOM)
        self.assertTrue(r.search('подготовлен', visibility=ROOM))

    def test_adapter_oracle_with_missing_episode_and_deleted_seed(self):
        r = self.r
        a, b, c = chain()
        r.put_many([a, c])
        self.assertFalse(r.follow(a.address, '1', visibility=ROOM))
        self.assertNotIn(b.text, r.hints('Mail', visibility=ROOM))
        full = r.hints('Mail', visibility=ROOM, source=[a, b, c])
        self.assertEqual(addresses(lines(full)), [c.address, b.address, a.address])
        for source in ([b, c], [replace(a, version='2')], [replace(a, text='other')], []):
            self.assertFalse(r.hints('Mail', visibility=ROOM, source=source))
        self.assertIsNone(r.get(b.address, '1', visibility=ROOM))  # oracle does not repopulate SQL

    def test_independent_tail_cannot_erase_good_hints(self):
        r = self.r
        r.put_many([ep(f'{i:02}', 'тюльпаны') for i in range(16)])
        baseline = r.hints('тюльпаны', visibility=ROOM, limit=18, budget=5000)
        self.assertEqual(len(lines(baseline)), 16)
        r.put_many([ep('left', 'тюльпаны в вазе'),
                    ep('right', 'тюльпаны уже не там ' * 500, ('reply', 'left', '1'))])
        later = r.hints('тюльпаны', visibility=ROOM, limit=18, budget=5000)
        self.assertEqual(lines(later), lines(baseline))
        self.assertIn('пропуски', later.split('\n')[0])
        self.assertNotIn('вазе', later)
        # Conversely, an oversized reply to the first hit only removes that hit.
        r.put(ep('advice', '×' * 9000, ('objection', '00', '1')))
        later = r.hints('тюльпаны', visibility=ROOM, limit=18, budget=5000)
        self.assertEqual(lines(later), lines(baseline)[1:])

    def test_omission_marks_even_identical_or_prefixed_copies(self):
        r = self.r
        for prefix in ('', 'Вчера: '):
            copies = [ep('copy1', 'Mail смержен'), ep('copy2', 'Mail смержен'),
                      ep('linked', prefix + 'Mail смержен'),
                      ep('update', 'Нет, ' * 500, ('revision', 'linked', '1'))]
            r.replace(copies, visibility=ROOM)
            text = r.hints('Mail', visibility=ROOM, budget=600)
            self.assertEqual(addresses(lines(text)), ['copy1', 'copy2'])
            self.assertIn('пропуски', text.split('\n')[0])
            self.assertIn('поправки', text.split('\n')[0])
            self.assertLessEqual(len(text), 600)

    def test_cycle_never_orphans_a_response_by_dropping_the_seed(self):
        r = self.r
        r.put_many([ep('a', 'источник', ('reply', 'b', '1')),
                    ep('b', 'уточнение', ('revision', 'a', '1'))])
        pair = r.hints('источник', visibility=ROOM)
        self.assertEqual(addresses(lines(pair)), ['b', 'a'])
        self.assertFalse(r.hints('источник', visibility=ROOM, budget=len(pair)-1))

    def test_count_complete_output_and_omit_old_claim_first(self):
        r = self.r
        a, b, c = chain()
        r.put_many([a, b, c])
        def count(s):
            return len(s.encode('utf-8'))
        full = r.hints('Mail', visibility=ROOM)
        self.assertGreater(count(full), len(full))
        truncated = r.hints('Mail', visibility=ROOM, budget=count(full)-1, count=count)
        self.assertLess(count(truncated), count(full))
        self.assertEqual(addresses(lines(truncated)), [c.address, b.address])
        for n in (0, 1, count(truncated)-1):
            self.assertFalse(r.hints('Mail', visibility=ROOM, budget=n, count=count))
        self.assertEqual(r.hints('Mail', visibility=ROOM, budget=count(full), count=count), full)

    def test_scope_precedes_rank_dedupe_and_links(self):
        common = ep('identical', 'общая фраза')
        private = replace(common, visibility=DESK)
        personal = ep('private-path', 'личное уточнение', ('revision', 'identical', '1'), visibility=DESK)
        distractors = [ep(str(n), 'фраза', visibility=DESK) for n in range(10)]
        for order in ([private, common], [common, private]):
            with Recall() as r:
                r.put_many([*order, personal, *distractors])
                self.assertEqual(addresses(r.search('фраза', visibility=ROOM, limit=1)), ['identical'])
                self.assertEqual(r.follow('identical', '1', visibility=ROOM), [])
                group = r.hints('фраза', visibility=ROOM)
                self.assertIn(common.text, group)
                self.assertNotIn('private-path', group)
                self.assertNotIn('revision', group)
                self.assertIn('private-path', r.hints('общая', visibility=DESK))
                self.assertTrue(r.delete('identical', visibility=ROOM))
                self.assertFalse(r.search('фраза', visibility=ROOM))
                self.assertIn(private.text, r.hints('общая', visibility=DESK))

    def test_replace_target_does_not_rebind_and_delete_removes_outbound(self):
        r = self.r
        a, b, c = chain()
        r.put_many([a,b,c])
        self.assertEqual([(h['direction'], h['relation']) for h in r.follow(b.address, '1', visibility=ROOM)],
                         [('incoming','outcome'), ('outgoing','revision')])
        changed = replace(a, text='новый вариант', version='2')
        r.put(changed)
        self.assertFalse(r.delete(a.address, version='1', visibility=ROOM))
        self.assertFalse(r.search('Mail', visibility=ROOM))
        self.assertIsNone(r.get(a.address, '1', visibility=ROOM))
        self.assertEqual(r.follow(a.address, '2', visibility=ROOM), [])
        self.assertTrue(r.get(b.address, '1', visibility=ROOM)['unresolved'])
        r.put(replace(b, version='2', links=(('reply', a.address, '2'),)))
        self.assertEqual(r.get(a.address, '2', visibility=ROOM)['incoming'], ['reply'])
        self.assertTrue(r.delete(b.address, visibility=ROOM))
        self.assertFalse(r.get(a.address, '2', visibility=ROOM)['incoming'])
        self.assertTrue(r.get(c.address, '1', visibility=ROOM)['unresolved'])

    def test_duplicate_invalid_batch_rolls_back_and_scope_replace_withdraws(self):
        r = self.r
        a, b, _ = chain()
        r.put(a)
        r.put(a)
        with self.assertRaises(ValueError):
            r.put_many([b, replace(a, text='unversioned edit')])
        for bad in ([b, b], [replace(b, visibility=DESK)], [replace(b, links=(('trust', 'x', '1'),))]):
            with self.assertRaises(ValueError):
                r.replace(bad, visibility=ROOM)
        self.assertIn(a.text, r.hints('Mail', visibility=ROOM))
        self.assertIsNone(r.get(b.address, '1', visibility=ROOM))
        r.put(replace(a, visibility=DESK))
        r.replace([], visibility=ROOM)
        self.assertFalse(r.hints('Mail', visibility=ROOM))
        self.assertTrue(r.hints('Mail', visibility=DESK))

    def test_fts_literal_unicode_and_unavailable_edges(self):
        r = self.r
        r.put(ep('a', 'МАРТ\n"всё"', ('reply', 'never-open', 'unknown')))
        self.assertEqual(addresses(r.search('"март" OR * NOT }', visibility=ROOM)), ['a'])
        self.assertEqual(r.search('*)', visibility=ROOM), [])
        self.assertEqual(r.search('марта', visibility=ROOM), [])
        rendered = r.hints('март', visibility=ROOM)
        self.assertNotIn('never-open', rendered)
        self.assertTrue(lines(rendered)[0]['unresolved'])
        self.assertEqual(lines(rendered)[0]['text'], 'МАРТ\n"всё"')
        with self.assertRaises(ValueError):
            r.search('март', visibility=ROOM, mode='vector')

    def test_vector_query_similar_and_persistence(self):
        vectors = {'ticket': [5, 0], 'трамвай': [9, 0], 'проезд': [3, 1], 'кресло': [0, 2]}
        calls = []
        def encode(texts):
            calls.append(texts)
            return [vectors[t] for t in texts]
        with tempfile.TemporaryDirectory() as parent:
            path = Path(parent) / 'discard.db'
            with Recall(path, encode=encode, model='M1') as r:
                r.put_many([ep('a', 'трамвай'), ep('b','проезд'), ep('c','кресло'),
                            ep('private', 'трамвай', visibility=DESK)])
                self.assertEqual(len(calls), 1)
            with self.assertRaises(ValueError):
                Recall(path, encode=encode, model='M2')
            with Recall(path, encode=encode, model='M1') as r:
                self.assertFalse(r.search('ticket', mode='fts', visibility=ROOM))
                hits = r.search('ticket', mode='vector', visibility=ROOM)
                self.assertEqual(addresses(hits), ['a', 'b', 'c'])
                self.assertAlmostEqual(hits[1]['cosine'], 3 / 10**0.5)
                self.assertEqual(addresses(r.similar('a','1', visibility=ROOM)), ['b', 'c'])
                self.assertEqual(len(calls), 2)  # no re-encode of stored version
                self.assertEqual(addresses(r.search('проезд', visibility=ROOM))[0], 'b')
                r.put(ep('a', 'кресло', version='2'))
                self.assertFalse(r.similar('a','1', visibility=ROOM))
                self.assertEqual(addresses(r.similar('a','2', visibility=ROOM, limit=1)), ['c'])
                self.assertFalse(r.hints('ticket', visibility=ROOM, budget=0))

    def test_invalid_vectors_do_not_erase_old_projection(self):
        table = {'ok': [1, 2], 'broken': [3], 'nan': [float('nan'), 1], 'zero': [0, 0]}
        with Recall(encode=lambda xs: [table[x] for x in xs], model='M') as r:
            r.put(ep('a', 'ok'))
            for bad in ('broken', 'nan', 'zero'):
                with self.assertRaises(ValueError):
                    r.put(ep('a', bad, version='2'))
                self.assertTrue(r.get('a', '1', visibility=ROOM))
                self.assertEqual(addresses(r.search('ok', mode='fts', visibility=ROOM)), ['a'])


if __name__ == '__main__':
    unittest.main()
