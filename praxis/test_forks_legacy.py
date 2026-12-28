"""Only synthetic inputs. Old FTS, vectors and the full registry stay offline."""
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

import forks_legacy as legacy
import forks_runtime as fr
import memory_catalog
import memory_fts as fts
import memory_index as idx
import memory_life as ml
from test_coverage_vs_current import Base, ROOM


@unittest.skipUnless(os.name == 'posix', 'offline POSIX experiment')
class Legacy(Base):
    def setUp(self):
        super().setUp()
        self.journal = ml.MEM_DIR / 'journal' / '2026-12-26.md'
        self.journal.parent.mkdir(parents=True)
        self.journal.write_text('cinnamon meeting')
        self.args = dict(base=self.tmp, memory_dir=ml.MEM_DIR, skills_dir=self.tmp/'soul/skills')
        scope = patch.multiple(idx, BASE=self.tmp, MEM_DIR=ml.MEM_DIR,
                               SKILLS_DIR=self.args['skills_dir'], PEOPLE_DIR=ml.MEM_DIR/'people')
        scope.start()
        self.addCleanup(scope.stop)

    @contextmanager
    def active(self):
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store):
                yield store

    @contextmanager
    def no_walk(self):
        with ExitStack() as stack:
            sentinels = [stack.enter_context(patch.object(obj, name, side_effect=AssertionError(name)))
                         for obj, name in [(Path, 'glob'), (Path, 'rglob'), (fts, 'iter_sources'),
                                           (fts, 'ensure'), (fts, 'rebuild'), (fts, 'request_refresh'),
                                           (fts, '_automatic_search'), (idx, '_vector_candidates'),
                                           (idx, '_all_chunks'), (idx, '_provenance'), (idx, '_load')]]
            yield
            for sentinel in sentinels:
                sentinel.assert_not_called()

    def test_manual_point_edit_delete_and_retained_mtime(self):
        untouched = ml.MEM_DIR/'another.md'
        untouched.write_text('independent unrelated')
        with self.active() as store, self.no_walk():
            before = idx.search('cinnamon')[0]
            self.assertIn(before['version'], before['provenance'][0])
            old = self.journal.stat()
            self.journal.write_text('tropical meeting')
            os.utime(self.journal, ns=(old.st_atime_ns, old.st_mtime_ns))
            self.assertFalse(idx.search('cinnamon'))
            with patch.object(legacy, '_read', wraps=legacy._read) as read:
                idx.upsert(self.journal)
                self.assertEqual(read.call_count, 1)
                self.assertEqual(read.call_args.args, (store, 'memory/journal/2026-12-26.md'))
            self.assertFalse(idx.search('cinnamon'))
            row = idx.search('tropical', purpose='audit')[0]
            self.assertEqual(row['text'], 'tropical meeting')
            self.assertNotEqual(row['version'], before['version'])
            self.assertFalse(row['automatic_canonical'])
            self.assertEqual(row['coverage'], idx.search_coverage())
            self.assertEqual(idx.search('tropical', purpose='automatic'), [])
            self.assertEqual(fts.search('tropical', purpose='automatic', **self.args), [])
            self.assertFalse(fts.upsert(ml.EVENTS_DIR/'2026-12-26.jsonl', **self.args)['indexed'])
            self.journal.unlink()
            idx.upsert(self.journal)
            self.assertFalse(idx.search('tropical'))
            self.assertEqual(idx.search('independent')[0]['path'], 'memory/another.md')
        self.assertEqual(idx.search_coverage(), '')
        self.assertFalse(fts._db_path(ml.MEM_DIR).exists())

    def test_active_maintenance_and_legacy_rollback(self):
        fts.request_refresh(memory_dir=ml.MEM_DIR)
        with self.active():
            self.assertFalse(fts.refresh_requested(memory_dir=ml.MEM_DIR))
            self.assertIsNone(fts.claim_refresh_request(memory_dir=ml.MEM_DIR))
            self.assertFalse(fts.request_refresh(memory_dir=ml.MEM_DIR))
            for fn in (idx.build, idx.rebuild_index_hooks, lambda: fts.rebuild(**self.args),
                       lambda: fts.ensure(**self.args), lambda: fts.iter_sources(**self.args),
                       lambda: memory_catalog.rebuild(memory_dir=ml.MEM_DIR)):
                with self.assertRaisesRegex(RuntimeError, 'offline'):
                    fn()
        self.assertTrue(fts.refresh_requested(memory_dir=ml.MEM_DIR))
        fts.rebuild(**self.args)
        self.assertEqual(fts.search('cinnamon', **self.args)[0]['text'], 'cinnamon meeting')

    def test_poison_replaced_file_and_disallowed_sources(self):
        private = ml.MEM_DIR/'people/person.md'
        private.parent.mkdir()
        private.write_text('[private] confidential\n\ncinnamon continuation')
        for rel in ('memory/maps/x.md', 'memory/life/claims/f.md', 'memory/INDEX.md',
                    'memory/runs/t/context.md', 'memory/_hidden.md', 'memory/groups/secret.md'):
            path = self.tmp/rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('cinnamon forbidden')
        secret = self.tmp/'noncanonical.md'
        secret.write_bytes(self.journal.read_bytes())
        with self.active() as store, self.no_walk():
            self.assertFalse(idx.search('cinnamon', scope='public'))
            self.assertEqual(len(idx.search('cinnamon')), 2)
            db = store.db
            key = db.execute("SELECT id FROM legacy_doc WHERE path LIKE 'memory/journal/%'").fetchone()[0]
            db.execute("UPDATE legacy_fts SET terms='injected cinnamon' WHERE rowid=?", (key,))
            self.assertFalse(idx.search('injected'))
            self.journal.unlink()
            self.journal.symlink_to(secret)
            self.assertFalse(idx.search('meeting'))
            db.execute("UPDATE legacy_doc SET path='memory/../noncanonical.md' WHERE id=?", (key,))
            self.assertFalse(idx.search('meeting'))
            self.journal.unlink()
            os.link(secret, self.journal)
            self.assertFalse(fts.upsert(self.journal, **self.args)['indexed'])
            db.execute('DROP TABLE legacy_fts')
            with self.assertRaises(sqlite3.OperationalError):
                idx.search('meeting')

    def test_rerank_revalidates_and_startup_reconciles(self):
        def edit(query, items):
            self.assertEqual(items[0]['text'], 'cinnamon meeting')
            self.journal.write_text('replacement agenda')
            return [1.0]
        with self.active(), self.no_walk(), patch.object(idx, '_semantic_rerank', side_effect=edit):
            self.assertFalse(idx.search('meeting', semantic=True))
        with fr.Store() as store, fr.activate(store), self.no_walk():
            self.assertFalse(idx.search('meeting'))
            self.assertEqual(idx.search('replacement')[0]['text'], 'replacement agenda')

    def test_recall_reports_coverage_and_no_delayed_legacy_timer(self):
        import agent
        with self.active(), self.no_walk(), patch.object(idx, '_semantic_rerank', return_value=[]), \
                patch.object(agent._threading, 'Timer', side_effect=AssertionError('timer')):
            for text in ('before', 'after'):
                self.journal.write_text(text)
                agent._reindex(self.journal)
                result = agent.tool_recall(text)
                self.assertIn(text, result)
                self.assertIn(legacy.COVERAGE, result)
            self.assertIn(legacy.COVERAGE, agent.tool_recall('none'))

    def test_app_payload_including_empty_search(self):
        import praxis_app
        service = praxis_app.PraxisAppService(self.tmp, owner_id=123456789, body_probe=lambda **_: {})
        viewer = praxis_app.Viewer('dev_' + 'a' * 32, 'device', ('praxis.snapshot',))
        with self.active(), self.no_walk():
            for q, expected in [('cinnamon', 1), ('none', 0)]:
                result = service.command(viewer, dict(domain='memory', action='search', query=q))
                self.assertEqual(result['coverage'], legacy.COVERAGE)
                self.assertEqual(len(result['results']), expected)
