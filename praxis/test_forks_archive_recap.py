"""Historical non-bootstrap summaries excluded by the old coverage proof."""
import contextlib
import os
import unittest
from unittest.mock import patch

import forks_runtime as runtime
import forks_service as service
import group_context as gc
import memory_life as life
import telegram_routes as routes
from test_coverage_vs_current import Base, ROOM
from test_forks_inspect import no_scan


@unittest.skipUnless(os.name == 'posix', 'requires flock')
class ArchiveRecap(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR / 'groups', _KEY_CACHE={},
                                         STATE_DIR=life.MEM_DIR / '.state/group_context'))

    def rejected(self, alias=ROOM):
        a, b = self._msg(20, 'first'), self._msg(30, 'second', chat=alias)
        # Historical writer emitted a reversed interval. The parent's header
        # is well formed, but its only dependency was never valid coverage.
        child = life._write_compact(ROOM, {'summary': 'bad child'}, tier=1, depth=1,
                source_events=[a['id'], b['id']], source_compacts=[], event_count=2,
                continued=False, first_ts=b['ts'], last_ts=a['ts'])
        parent = life._write_compact(alias, {'summary': 'dependent parent'}, tier=2, depth=2,
                source_events=[], source_compacts=[child['id']], event_count=2,
                continued=False, first_ts=a['ts'], last_ts=b['ts'])
        return child, parent

    def test_rejected_child_and_parent_are_read_only_through_reentry(self):
        import agent
        child, parent = self.rejected()
        paths = {life.BASE / m['path'] for m in (child, parent)}
        originals = {p: p.read_bytes() for p in paths}
        service.maintain('enable')
        with service.service() as store, no_scan(), patch.object(life, '_history_dir', side_effect=AssertionError):
            self.assertEqual(life.refold_plan('all'), [])
            self.assertEqual(life.refold_plan(ROOM), [])
            self.assertEqual([r['id'] for r in life.list_compacts(ROOM, since=child['first_ts'])], [parent['id']])
            self.assertEqual(len(life.hot_records(ROOM)), 2)
            self.assertFalse(life.refresh_debt(ROOM)['covered'])
            self.assertIn('только чтение', agent.tool_memory_compact('list', place=ROOM))
            for item in (child, parent):
                cid = item['id']
                read = life.read_compact(cid, ROOM)
                self.assertTrue(read['meta']['archive_only'])
                self.assertFalse(read['meta']['legacy'])
                self.assertFalse(read['meta']['presentable'])
                self.assertIn('только чтение', agent.tool_memory_compact('read', place=ROOM, compact_id=cid))
                for where in (ROOM, None, 'all'):
                    result = life.rewrite_compact_text(cid, 'not allowed', chat_id=where)
                    self.assertEqual(result, {'ok': False, 'reason': 'legacy_archive_only'})
                path = life.BASE / item['path']
                staged = path.with_suffix('.md.tmp')
                self.assertFalse(staged.exists())
                staged.write_text(life._replace_recap(read['text'], 'not allowed', None), encoding='utf8')
                with self.assertRaisesRegex(ValueError, 'not an admitted'):
                    store.replace_recap(ROOM, item, path, staged)
                self.assertTrue(staged.exists())
                staged.unlink()
                self.assertEqual(store.check()['status'], 'ready')
            self.assertEqual(life.status()['events'], 2)
        self.assertFalse(life._history_dir().exists())
        with service.service():
            self.assertEqual(life.refold_plan(), [])
        service.maintain('rollback')
        service.maintain('enable')
        with service.service():
            self.assertEqual({r['id'] for r in life.list_compacts('all') if r['archive_only']},
                             {child['id'], parent['id']})
            self.assertEqual({p: p.read_bytes() for p in paths}, originals)

    def test_narrow_scope_has_no_unproved_preview_and_keeps_real_bootstrap(self):
        alias = ROOM + '__topic__50'
        life.bind_place(ROOM, [alias])
        admitted = self._compact([self._msg(1, 'valid')])
        old = life._write_compact(alias, {'summary': 'true bootstrap'}, tier=1, depth=1,
                source_events=[], source_compacts=[], event_count=0, continued=False, legacy=True)
        child, parent = self.rejected(alias)
        with runtime.Store() as store:
            store.import_room(ROOM, legacy_cut=True)
            with runtime.activate(store), no_scan():
                self.assertEqual(len(life.list_compacts(ROOM)), 4)
                routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
                for where, expected in [(ROOM, admitted), (alias, old)]:
                    for limit in (1, 20):
                        self.assertEqual([r['id'] for r in life.list_compacts(where, limit=limit)], [expected['id']])
                    for cid in [child['id'], parent['id']]:
                        self.assertFalse(life.read_compact(cid, where)['ok'])
                        self.assertEqual(life.compact_text(cid, where), '')
                        self.assertEqual(life.compact_meta(cid, where), {})
                        self.assertEqual(life.rewrite_compact_text(cid, 'x', chat_id=where)['reason'], 'unknown_compact')
                        self.assertTrue(life.read_compact(cid, 'all')['meta']['archive_only'])
                self.assertEqual(life.refold_plan('all', limit=1), [(ROOM, admitted['id'])])
                self.assertEqual(life.refold_plan(alias), [])
                self.assertEqual(life.rewrite_compact_text(old['id'], 'x', chat_id=alias)['reason'], 'legacy_archive_only')

    def test_scope_narrows_while_rewrite_waits_and_stale_admitted_still_writable(self):
        alias = ROOM + '__topic__50'
        life.bind_place(ROOM, [alias])
        meta = self._compact([self._msg(10, 'topic', chat=alias)], chat=alias)
        cid = meta['id']
        state = life._state_write_guard

        @contextlib.contextmanager
        def narrowed(place):
            routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
            with state(place):
                yield

        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                self.assertTrue(life.read_compact(cid, ROOM)['ok'])
                with patch.object(life, '_state_write_guard', narrowed):
                    self.assertFalse(life.rewrite_compact_text(cid, 'neighbour', chat_id=ROOM)['ok'])
                self.assertFalse(life._history_dir().exists())
                self._edit(10, 'revision', chat=alias)
                self.assertFalse(life.read_compact(cid, alias)['meta']['presentable'])
                self.assertEqual(life.refold_plan(alias), [(alias, cid)])
                self.assertTrue(life.rewrite_compact_text(cid, 'stale recap', chat_id=alias)['ok'])
                self.assertEqual(life.compact_text(cid, alias), 'stale recap')
                self.assertFalse(life.read_compact(cid, alias)['meta']['presentable'])
