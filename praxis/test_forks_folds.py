"""Synthetic Life Markdown/JSONL and in-memory SQL. No running agent or model."""
import sqlite3
from unittest.mock import patch

import forks_events
import forks_folds as folds
import memory_life as life
from test_coverage_vs_current import Base, ROOM


class FoldProjection(Base):
    def setUp(self):
        super().setUp()
        self.db = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute('BEGIN')
        forks_events.init(self.db)
        folds.init(self.db)
        self.assertTrue(self.db.in_transaction)

    def project(self):
        snapshot = life.epoch_snapshot(ROOM)
        shown, coverage, _ = life._both_graphs(ROOM)
        self.db.executemany("INSERT INTO ev(id,place,current,body) VALUES(?,?,?,'{}')",
                            ((row['id'], ROOM, row['id'] in snapshot['current_event_ids'])
                             for row in snapshot['events']))
        for meta, text in sorted(coverage.values(), key=lambda pair: pair[0]['depth']):
            self.assertEqual(folds.put(self.db, ROOM, meta, text), meta['id'] in shown)
        folds.prime(self.db, ROOM, members=life._member_keys(ROOM))
        self.compare()
        return dict(snapshot, boundary=folds.boundary(self.db, ROOM))

    def compare(self):
        snapshot = life.epoch_snapshot(ROOM)
        shown, coverage, _ = life._both_graphs(ROOM)
        self.assertEqual(folds.boundary(self.db, ROOM),
                         folds.reference_boundary(ROOM, life._member_keys(ROOM), coverage))
        self.assertEqual(folds.summary(self.db, ROOM), snapshot['summary'])
        self.assertEqual([r[0] for r in self.db.execute('SELECT id FROM ev WHERE covered ORDER BY id')],
                         snapshot['covered_event_ids'])
        self.assertEqual({r[0] for r in self.db.execute('SELECT id FROM fold WHERE presentable')},
                         set(shown))
        self.assertEqual({r[0] for r in self.db.execute('SELECT id FROM fold')}, set(coverage))

    def revise(self, old, new):
        self.db.execute('UPDATE ev SET current=0 WHERE id=?', (old['id'],))
        self.db.execute("INSERT INTO ev(id,place,current,body) VALUES(?,?,1,'{}')", (new['id'], ROOM))
        folds.invalidate(self.db, [old['id'], old['id']])
        self.compare()

    def test_rolling_and_shared_child_retire_only_last_shown_parent(self):
        a, b, c, d, e = [self._msg(i, str(i)) for i in range(1, 6)]
        left = self._compact([a, b], summary='устаревающая')
        common = self._compact([c], summary='общий потомок')
        right = self._compact([d], summary='правая')
        top = life._write_compact(ROOM, {'summary': 'левый родитель'}, tier=2, depth=2,
                  source_events=[], source_compacts=[left['id'], common['id']], event_count=3,
                  continued=False, first_ts=a['ts'], last_ts=c['ts'])
        life._write_compact(ROOM, {'summary': 'продолжение'}, tier=2, depth=3,
                  source_events=[e['id']], source_compacts=[top['id']], event_count=4,
                  continued=True, first_ts=a['ts'], last_ts=e['ts'])
        life._write_compact(ROOM, {'summary': 'правый родитель'}, tier=2, depth=2,
                  source_events=[], source_compacts=[common['id'], right['id']], event_count=2,
                  continued=False, first_ts=c['ts'], last_ts=d['ts'])
        original = self.project()
        self.assertIn('продолжение', original['summary'])
        self.assertIn('правый родитель', original['summary'])
        self.revise(a, self._edit(1, 'исправлено'))
        text = folds.summary(self.db, ROOM)
        self.assertNotIn('общий потомок', text)
        self.assertNotIn('продолжение', text)
        self.assertIn('правый родитель', text)
        self.revise(d, self._delete(4))
        self.assertIn('общий потомок', folds.summary(self.db, ROOM))
        self.assertEqual(folds.boundary(self.db, ROOM), original['boundary'])

    def test_already_stale_on_import_widest_recent_and_cache_hits(self):
        rows = [self._msg(i, 'реплика') for i in range(1, 7)]
        self._compact(rows[:2], summary='широкий ' + 'ю' * 500)
        self._compact(rows[2:3], summary='запрещённая старая версия')
        self._compact(rows[3:4], summary='вытесненная ' + 'x' * 12000)
        self._compact(rows[4:5], summary='новая')
        self._edit(3, 'новая редакция')
        original = self.project()
        self.assertNotIn('запрещённая', original['summary'])
        self.assertIn('широкий', original['summary'])
        self.assertIn('новая', original['summary'])
        self.assertIn('БЮДЖЕТОМ', original['summary'])
        graph, _, _ = life._both_graphs(ROOM)
        for limit in (-1, 42, 500, 1400, 25000, None):
            self.assertEqual(folds.summary(self.db, ROOM, limit),
                             life.render_context_summary(graph, limit))
        sql = []
        self.db.set_trace_callback(sql.append)
        with patch.object(life, 'render_context_summary', side_effect=AssertionError('cache miss')):
            folds.invalidate(self.db, [rows[5]['id']])  # a hot event has no fold dependents
            self.assertEqual(folds.summary(self.db, ROOM), original['summary'])
            self.assertEqual(folds.boundary(self.db, ROOM), original['boundary'])
        self.db.set_trace_callback(None)
        self.assertNotIn('fold_body', ' '.join(sql))

    def test_new_compact_changes_both_caches_and_rollback_restores_them(self):
        a = self._msg(1, 'до')
        original = self.project()
        self.assertEqual(original['summary'], '')
        meta = self._compact([a], summary='первая свёртка')
        _, coverage, _ = life._both_graphs(ROOM)
        self.db.execute('SAVEPOINT import_node')
        self.assertTrue(folds.put(self.db, ROOM, *coverage[meta['id']]))
        self.compare()
        self.assertNotEqual(original['boundary'], folds.boundary(self.db, ROOM))
        self.db.execute('ROLLBACK TO import_node')
        self.assertEqual(folds.summary(self.db, ROOM), '')
        self.assertEqual(folds.boundary(self.db, ROOM), original['boundary'])
        self.assertEqual(self.db.execute('SELECT covered FROM ev').fetchone()[0], 0)

    def test_reject_incomplete_or_foreign_proof_input(self):
        a = self._msg(1, 'источник')
        meta = self._compact([a])
        self.db.execute("INSERT INTO ev(id,place,current,body) VALUES(?,?,1,'{}')", (a['id'], '-99'))
        with self.assertRaises(ValueError):
            folds.put(self.db, ROOM, meta, 'чужая запись')
        self.db.rollback()

    def test_deep_roll_has_no_recursive_or_repeated_history_walk(self):
        # Synthetic projector-level fixture, deliberately deeper than Python's stack.
        n = 1200
        self.db.executemany("INSERT INTO ev(id,place,current,body) VALUES(?,?,1,'{}')",
                            ((str(i), ROOM) for i in range(n)))
        for i in range(n):
            meta = dict(id=f'c{i}', tier=1, depth=i+1, event_count=i+1,
                        continued=True, degraded=False, source_event_ids=[str(i)],
                        source_compact_ids=[f'c{i-1}'] if i else [])
            self.assertTrue(folds.put(self.db, ROOM, meta, f'recap {i}'))
        folds.prime(self.db, ROOM)
        cut = folds.boundary(self.db, ROOM)
        self.assertIn('recap 1199', folds.summary(self.db, ROOM))
        self.db.execute("UPDATE ev SET current=0 WHERE id='1198'")
        with patch.object(life, 'render_context_summary', wraps=life.render_context_summary) as render:
            folds.invalidate(self.db, ['1198'])
            self.assertIn('recap 1197', folds.summary(self.db, ROOM))
            self.assertEqual(list(render.call_args.args[0]), ['c1197'])
        self.db.execute("UPDATE ev SET current=0 WHERE id='0'")
        folds.invalidate(self.db, ['0'])
        self.assertEqual(folds.summary(self.db, ROOM), '')
        self.assertEqual(folds.boundary(self.db, ROOM), cut)

    def node(self, cid, *, children=(), leaves=None, date=1, text=None):
        if leaves is None:
            leaves = [] if children else [cid + ':source']
        self.db.executemany("INSERT INTO ev(id,place,current,body) VALUES(?,?,1,'{}')",
                            ((eid, ROOM) for eid in leaves))
        meta = dict(id=cid, tier=2 if children else 1, depth=2 if children else 1,
                    source_event_ids=list(leaves), source_compact_ids=list(children),
                    event_count=len(children) + len(leaves), continued=False,
                    first_ts=date, last_ts=date, degraded=False)
        text = text or 'память ' + cid
        self.assertTrue(folds.put(self.db, ROOM, meta, text))
        return meta, text

    def test_members_body_provenance_and_order_bind_boundary(self):
        members = [ROOM, ROOM + '__topic__6']
        self.db.execute('SAVEPOINT empty')
        ids = ['a', 'z', 'c', 'ё'] + [str(i) for i in range(100)]
        graph = {cid: self.node(cid) for cid in ids}
        local = folds.boundary(self.db, ROOM)
        folds.prime(self.db, ROOM, members=members)
        cut = folds.boundary(self.db, ROOM)
        self.assertNotEqual(local, cut)
        self.assertEqual(cut, folds.reference_boundary(ROOM, members, graph))
        self.db.execute('ROLLBACK TO empty')
        for cid in reversed(ids):
            self.node(cid)
        folds.prime(self.db, ROOM, members=reversed(members))
        self.assertEqual(cut, folds.boundary(self.db, ROOM))
        shared = folds.boundary(self.db, ROOM, shared_room='-33')
        folds.prime(self.db, '-33', members=['-33', '-33__topic__7'])
        self.assertNotEqual(shared, folds.boundary(self.db, ROOM, shared_room='-33'))
        self.assertEqual(cut, folds.boundary(self.db, ROOM))
        meta, text = graph['a']
        for alt in ((meta, text + '!'), (dict(meta, source_event_ids=['other']), text)):
            self.assertNotEqual(cut, folds.reference_boundary(ROOM, members, dict(graph, a=alt)))

    def test_disclosure_including_huge_utf8_block_and_equal_timestamps(self):
        graph = {'z': self.node('z', text='а😀ю' * 12000),
                 'y': self.node('y', text='новая'), 'x': self.node('x', date=2)}
        for budget in (0, 35, 90, 327, 560, 2000, 50000):
            self.assertEqual(folds.summary(self.db, ROOM, budget),
                             life.render_context_summary(graph, budget))
        self.db.execute("UPDATE ev SET current=0 WHERE id='x:source'")
        folds.invalidate(self.db, ['x:source'])
        del graph['x']
        for budget in (78, 79, 80, 108, 333, 600, 7000, 50000):
            self.assertEqual(folds.summary(self.db, ROOM, budget),
                             life.render_context_summary(graph, budget))

    def test_no_unprovable_input(self):
        self.db.execute("INSERT INTO ev(id,place,current,body,unprovable) VALUES('e',?,1,'{}',1)",
                        (ROOM,))
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            folds.put(self.db, ROOM, dict(id='c', source_event_ids=['e'], source_compact_ids=[]), 'x')

    def test_rewrite_hidden_and_visible_cut_matches_reimport_and_rollback(self):
        graph = {cid: self.node(cid, date=2 if cid == 'x' else 1) for cid in ('x', 'y', 'z')}
        graph['p'] = self.node('p', children=['x', 'y'])
        folds.prime(self.db, ROOM)
        before = folds.boundary(self.db, ROOM)
        initial = folds.summary(self.db, ROOM)
        self.db.execute('SAVEPOINT rewrite')
        for cid in ('x', 'p'):
            meta, _ = graph[cid]
            text = 'замена ' + cid + '😺' * 500
            folds.rewrite(self.db, ROOM, meta, text)
            graph[cid] = meta, text
            self.assertEqual(folds.boundary(self.db, ROOM),
                             folds.reference_boundary(ROOM, [ROOM], graph))
            self.assertNotEqual(before, folds.boundary(self.db, ROOM))
            self.assertEqual(folds.summary(self.db, ROOM), life.render_context_summary(graph))
            if cid == 'x':
                self.assertEqual(folds.summary(self.db, ROOM), initial)
        self.db.execute("UPDATE ev SET current=0 WHERE id='y:source'")
        folds.invalidate(self.db, ['y:source'])
        del graph['y'], graph['p']
        self.assertIn('замена x', folds.summary(self.db, ROOM, 420))
        self.assertEqual(folds.summary(self.db, ROOM, 420), life.render_context_summary(graph, 420))
        self.db.execute('ROLLBACK TO rewrite')
        self.assertEqual(folds.boundary(self.db, ROOM), before)
        self.assertEqual(folds.summary(self.db, ROOM), initial)
        for room, meta in (('-1', graph['x'][0]), (ROOM, dict(graph['x'][0], tier=99))):
            with self.assertRaisesRegex(ValueError, 'invalid compact rewrite'):
                folds.rewrite(self.db, room, meta, 'не заменять')

    def measure(self, n):
        self.db.execute('SAVEPOINT empty')
        for i in range(n):
            self.node(f'i{i:05d}', date=i + 1, text='ё' * 250)
        self.node('left', date=30001)
        self.node('right', date=30002)
        self.node('shared', date=30000)
        self.node('p', children=['shared', 'left'], date=30000)
        self.node('q', children=['shared', 'right'], date=30000)
        folds.prime(self.db, ROOM, 850)
        self.assertIn('память q', folds.summary(self.db, ROOM, 850))
        before = folds.boundary(self.db, ROOM)
        for sql, index in ((folds._WIDEST, 'fold_widest'), (folds._NEWEST, 'fold_frontier')):
            plan = ' '.join(r[3] for r in self.db.execute('EXPLAIN QUERY PLAN ' + sql, (ROOM,)))
            self.assertIn('SEARCH', plan)
            self.assertIn(index, plan)
            self.assertNotIn('TEMP B-TREE', plan)
        steps = 0
        def tick():
            nonlocal steps
            steps += 1
        self.db.set_progress_handler(tick, 1)
        try:
            with patch.object(folds, '_read_block', wraps=folds._read_block) as bodies:
                self.db.execute("UPDATE ev SET current=0 WHERE id='shared:source'")
                folds.invalidate(self.db, ['shared:source'])
                self.assertEqual(before, folds.boundary(self.db, ROOM))
                now = folds.summary(self.db, ROOM, 850)
                self.assertNotIn('память q', now)
                self.assertNotIn('память p', now)
                self.assertIn('память left', now)
                self.assertIn('память right', now)
                self.assertIn(f'из {n + 2} ', now)
                edit = steps, bodies.call_count
                # Lexically first: a linear ordered hash would replay every row.
                meta, _ = self.node('a', date=40000)
                folds.prime(self.db, ROOM, 850)
                self.assertNotEqual(before, folds.boundary(self.db, ROOM))
                now = folds.summary(self.db, ROOM, 850)
                self.assertIn('память a', now)
                self.assertIn(f'из {n + 3} ', now)
                publish = steps - edit[0], bodies.call_count - edit[1]
                mark, reads = steps, bodies.call_count
                old = folds.boundary(self.db, ROOM)
                folds.rewrite(self.db, ROOM, meta, 'новая версия a')
                self.assertNotEqual(old, folds.boundary(self.db, ROOM))
                now = folds.summary(self.db, ROOM, 850)
                self.assertIn('новая версия a', now)
                self.assertNotIn('память a', now)
                rewrite = steps - mark, bodies.call_count - reads
        finally:
            self.db.set_progress_handler(None, 0)
        self.db.execute('ROLLBACK TO empty')
        self.db.execute('RELEASE empty')
        return edit, publish, rewrite

    def test_edit_and_publish_cost_do_not_scale_with_unrelated_frontier(self):
        small = self.measure(100)
        large = self.measure(10_000)
        for (base, bodies), (steps, reads) in zip(small, large):
            self.assertGreater(base, 0)
            self.assertLess(steps, 2 * base, (small, large))
            self.assertEqual(reads, bodies, (small, large))
            self.assertLessEqual(reads, 5)
