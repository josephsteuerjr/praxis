"""Single-process migration checks with real Life Markdown in a disposable tree."""
import json
import sqlite3
from unittest.mock import patch

import forks_events as events
import forks_folds as graph
from forks_import import load_folds
import memory_life as life
import memory_provenance as proof
from test_coverage_vs_current import Base, OTHER, ROOM


class FoldImport(Base):
    def setUp(self):
        super().setUp()
        self.root = life.MEM_DIR.resolve()
        self.db = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        events.init(self.db)
        graph.init(self.db)
        import forks_compact
        forks_compact.init(self.db)
        self.seals = {}
        self.bindings = {}
        self.resolve = lambda key: self.bindings.get(key, key)

    def seal(self, path, raw):
        self.assertTrue(self.db.in_transaction)
        self.seals[path] = raw

    def load(self, *rows, paths=None):
        self.db.execute('BEGIN')
        try:
            for row in rows:
                events.put(self.db, self.resolve(row['chat_id']), row)
            if paths is None:
                paths = proof._publication_paths(self.root)[1]
            with patch.object(proof, 'claim_evidence_index', side_effect=AssertionError('full index')):
                places = load_folds(self, iter(paths))
            self.assertTrue(self.db.in_transaction)
            return places
        except BaseException:
            self.db.rollback()
            raise

    def parent(self, *children, chat=ROOM):
        return life._write_compact(chat, {'summary': 'сводка'}, tier=1+max(c['tier'] for c in children),
                                   depth=1+max(c['depth'] for c in children), continued=False,
                                   source_events=[], source_compacts=[c['id'] for c in children],
                                   first_ts=min(c['first_ts'] for c in children),
                                   last_ts=max(c['last_ts'] for c in children),
                                   event_count=sum(c['event_count'] for c in children))

    def test_alias_dag_and_stale_rolling_match_life_even_parents_first(self):
        alias = ROOM + '__topic__120'
        a = self._msg(1, 'раньше', chat=alias)
        left = self._compact([a], chat=alias)
        life.bind_place(ROOM, [alias])
        self.bindings = {alias: ROOM}
        b, c, d = [self._msg(i, str(i)) for i in (2, 3, 4)]
        shared = self._compact([b])
        first = self.parent(left, shared)
        self.parent(shared, self._compact([c]))
        last = life._write_compact(ROOM, {'summary': 'вчера'}, tier=2, depth=3, continued=True,
                                   source_events=[d['id']], source_compacts=[first['id']],
                                   event_count=3, first_ts=a['ts'], last_ts=d['ts'])
        other = self._msg(1, 'другая', chat=OTHER)
        foreign = self._compact([other], chat=OTHER)
        revised = self._edit(1, 'сегодня')
        paths = [life.BASE / last['path'], life.BASE / foreign['path']]
        paths.extend(p for p in proof._publication_paths(self.root)[1] if p not in paths)
        self.assertEqual(self.load(a, b, c, d, other, revised, paths=paths), {ROOM, OTHER})
        self.assertEqual(self.seals, {p: p.read_bytes() for p in paths})
        shown, covered, _ = life._both_graphs(ROOM)
        self.assertEqual(len(covered), 6)
        self.assertNotIn(last['id'], shown)
        self.assertEqual({r[0] for r in self.db.execute('SELECT id FROM fold WHERE place=?', (ROOM,))},
                         set(covered))
        self.assertEqual({r[0] for r in self.db.execute(
            'SELECT id FROM fold WHERE place=? AND presentable=1', (ROOM,))}, set(shown))
        self.assertEqual([r['id'] for r in events.hot(self.db, ROOM)], [revised['id']])
        self.assertEqual(graph.summary(self.db, ROOM), life.context_summary(ROOM))
        self.assertEqual(graph.summary(self.db, OTHER), life.context_summary(OTHER))
        self.assertFalse(self.db.execute("SELECT name FROM sqlite_temp_master WHERE type='table'").fetchall())

    def test_same_live_place_without_historical_binding_does_not_prove_alias(self):
        alias = ROOM + '__topic__120'
        self.resolve = lambda _: ROOM
        event = self._msg(1, 'спор', chat=alias)
        self._compact([event], chat=ROOM)
        with self.assertRaisesRegex(ValueError, 'unproved'):
            self.load(event)

    def test_reject_shared_child_reconverging_above_independent_parents(self):
        a, b, c = [self._msg(i, str(i)) for i in range(1, 4)]
        one, shared, two = [self._compact([e]) for e in (a, b, c)]
        self.parent(self.parent(one, shared), self.parent(shared, two))
        with self.assertRaisesRegex(ValueError, 'repeated transitive'):
            self.load(a, b, c)
        self.assertEqual(self.db.execute('SELECT count(*) FROM fold').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM ev').fetchone()[0], 0)

    def test_reject_rolling_same_event_twice(self):
        a = self._msg(1, 'дважды')
        left = self._compact([a])
        life._write_compact(ROOM, {'summary': 'ложная связь'}, tier=1, depth=2, continued=True,
                            source_events=[a['id']], source_compacts=[left['id']], event_count=2,
                            first_ts=a['ts'], last_ts=a['ts'])
        with self.assertRaisesRegex(ValueError, 'repeated transitive'):
            self.load(a)

    def test_reject_two_revisions_in_a_leaf_but_allow_them_in_different_children(self):
        a = self._msg(1, 'вчера')
        b = self._edit(1, 'сегодня')
        bad = self._compact([a, b])
        with self.assertRaisesRegex(ValueError, 'unproved'):
            self.load(a, b)
        (life.BASE / bad['path']).unlink()
        self.parent(self._compact([a]), self._compact([b]))
        self.assertEqual(self.load(a, b), {ROOM})
        self.assertEqual(events.hot(self.db, ROOM), [])

    def test_reject_missing_or_unproved_event_and_missing_child(self):
        a = self._msg(1, 'текст')
        leaf = self._compact([a])
        with self.assertRaisesRegex(ValueError, 'unproved'):
            self.load()
        with self.assertRaisesRegex(ValueError, 'unproved'):
            self.load(dict(a, text='x'*20_001))
        top = self.parent(leaf)
        with self.assertRaisesRegex(ValueError, 'missing'):
            self.load(a, paths=[life.BASE / top['path']])

    def test_reject_duplicate_id_torn_or_mirrored_links_bad_depth_and_bounds(self):
        a, b = self._msg(1, 'да'), self._msg(2, 'нет')
        leaf = self._compact([a, b])
        path = life.BASE / leaf['path']
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.load(a, b, paths=[path, path])
        text = path.read_text(encoding='utf8')
        for altered in [text[:-4], text.replace('- Events: ', '- Compacts: '),
                        text.replace('praxis-compact:', 'praxis-episode:'),
                        text.replace('{"schema":', '{"depth":1,"schema":')]:
            path.write_bytes(altered.encode())
            with self.assertRaises(ValueError):
                self.load(a, b)
        for changes in (dict(depth=2), dict(first_ts=b['ts']), dict(event_count=3)):
            head = '<!-- praxis-compact: ' + json.dumps(dict(leaf, **changes)) + ' -->\n'
            path.write_bytes((head + text.partition('\n')[2]).encode())
            with self.assertRaisesRegex(ValueError, 'unproved'):
                self.load(a, b)

    def test_legacy_is_archived_but_never_proves_coverage(self):
        meta = life._write_compact(ROOM, {'summary': 'до журнала'}, tier=1, depth=1, continued=False,
                            source_events=[], source_compacts=[], event_count=0, legacy=True)
        self.assertEqual(self.load(), set())
        row = self.db.execute('SELECT meta,recap FROM fold_legacy').fetchone()
        self.assertEqual(json.loads(row[0]), meta)
        self.assertIn('до журнала', row[1])
        self.assertIn(life.BASE / meta['path'], self.seals)
        self.assertFalse(self.db.execute('SELECT 1 FROM fold').fetchone())

    def test_exact_origin_with_postscript_is_sealed_but_not_extended(self):
        event = self._msg(1,'первое')
        item = self._compact([event])
        path = life.BASE / item['path']
        raw = path.read_bytes() + b'\n## Later note\nnot part of the recap\n'
        path.write_bytes(raw + b'- Events: something else\n')
        with self.assertRaisesRegex(ValueError,'inconsistent'):
            self.load(event)
        path.write_bytes(raw)
        self.assertEqual(self.load(event), {ROOM})
        self.assertEqual(self.seals[path], raw)
        self.assertNotIn('Later note', graph.summary(self.db,ROOM))
