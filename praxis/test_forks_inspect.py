"""Manual inspection and authoring on disposable originals, without legacy scans."""
import contextlib
import json
import os
import unittest
from unittest.mock import patch

import forks_runtime as runtime
import group_context as gc
import memory_life as life
import memory_provenance as proof
import telegram_routes as routes
from test_coverage_vs_current import Base, ROOM, OTHER


@contextlib.contextmanager
def no_scan():
    with contextlib.ExitStack() as stack:
        for module, names in [(life,('_member_keys','iter_events','_rebuild_state_locked','_load_state',
                                     '_parse_place_compacts','_event_paths')),
                              (proof,('claim_evidence_index','publication_evidence_index','_publication_paths'))]:
            for name in names:
                stack.enter_context(patch.object(module,name,side_effect=AssertionError(name)))
        yield


@unittest.skipUnless(os.name == 'posix','requires flock')
class Inspect(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=self.tmp,MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR/'groups',_KEY_CACHE={}))

    def test_archive_list_read_debt_rewrite_and_restart(self):
        a,b,c = [self._msg(i,str(i)) for i in range(1,4)]
        old = self._compact([a,b],summary='obsolete')['id']
        new = self._compact([c],summary='fresh')['id']
        self._compact([self._msg(5,'elsewhere',chat=OTHER)],chat=OTHER)
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                self._edit(1,'correction')
                rows = life.list_compacts(ROOM)
                self.assertEqual([(r['id'],r['presentable']) for r in rows],[(old,False),(new,True)])
                self.assertEqual(life.list_compacts(ROOM,limit=1),rows[1:])
                self.assertEqual(life.list_compacts(ROOM,since=b['ts']),rows)
                self.assertEqual(life.list_compacts('all',tier=2),[])
                self.assertEqual(len(life.list_compacts('all',tier=1)),3)
                self.assertFalse(life.read_compact(old,OTHER)['ok'])
                self.assertFalse(life.read_compact(old)['meta']['presentable'])
                self.assertEqual(life.compact_text(new,ROOM),'fresh')
                self.assertTrue(life.rewrite_compact_text(new,'revised',chat_id=ROOM)['ok'])
                self.assertEqual(life.list_compacts(ROOM)[1]['head'],'revised')
                self.assertEqual(life.read_compact(new,ROOM)['recap'],'revised')
                before = life.status()
                self.assertEqual((before['events'],before['compacts']),(6,3))
                debt = life.refresh_debt(ROOM)
                status = life.stream_status(ROOM)
                self.assertEqual(status['compacts'],dict(covered=2,presentable=1,needs_refresh=1))
                self.assertEqual((status['hot'],status['frontier']),(1,1))
        self.assertEqual(debt,life.refresh_debt(ROOM))
        life.rebuild_state(ROOM)
        self.assertEqual(status,life.stream_status(ROOM))
        with runtime.Store() as store, runtime.activate(store), no_scan():
            self.assertEqual(life.status(),before)
            self.assertEqual(life.refresh_debt(ROOM),debt)

    def test_tier_and_partial_refresh(self):
        for i in range(1,life.TIER_HI+1):
            self._compact([self._msg(i,str(i))])
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                draft = life.prepare_authored_fold(ROOM,limit=2)
                self.assertEqual(draft['kind'],'tier')
                tier = life.apply_authored_fold(ROOM,draft['selection'],'tier recap')
                self.assertTrue(tier['ok'],tier)
                self.assertEqual(life.list_compacts(ROOM,tier=2)[0]['id'],tier['compact_id'])
                self._edit(1,'new')
                self._delete(2)
                self.assertEqual(life.refresh_debt(ROOM)['needs_refresh'],3)
                for i in [1,0]:
                    draft = life.prepare_authored_fold(ROOM,limit=1,compact_id=tier['compact_id'])
                    self.assertEqual(draft['kind'],'refresh')
                    out = life.apply_authored_fold(ROOM,draft['selection'],'repair '+str(i))
                    self.assertTrue(out['ok'],out)
                    self.assertEqual(out.get('remaining_count'),i,out)
                debt = life.refresh_debt(ROOM)
                self.assertEqual((debt['needs_refresh'],debt['resolved_stale']),(0,3))
        self.assertEqual(life.refresh_debt(ROOM),debt)
        with runtime.Store() as store, runtime.activate(store):
            self.assertEqual(life.refresh_debt(ROOM),debt)

    def test_ordinary_tool_and_changed_selection(self):
        import agent
        dm='213'
        with runtime.Store() as store:
            store.import_room(dm)
            with runtime.activate(store), no_scan():
                for i in range(1,4):
                    self._msg(i,str(i),chat=dm)
                tool = agent.tool_memory_compact
                draft = json.loads(tool('prepare',place=dm,source_kind='hot',limit=1))
                a = json.loads(tool('fold',place=dm,selection=draft['selection'],text='first'))
                self.assertTrue(a['ok'],a)
                self.assertIn('first',tool('read',place=dm,compact_id=a['compact_id']))
                draft = json.loads(tool('prepare',place=dm,source_kind='hot'))
                self.assertEqual(draft['previous_compact']['recap'],'first')
                self._edit(2,'updated',chat=dm,ts=2.5)
                conflict = json.loads(tool('fold',place=dm,selection=draft['selection'],text='wrong now'))
                self.assertFalse(conflict['ok'])
                self.assertEqual(conflict['retained_text'],'wrong now')
                draft = json.loads(tool('prepare',place=dm,source_kind='hot'))
                b = json.loads(tool('fold',place=dm,selection=draft['selection'],text='second'))
                self.assertEqual(b['merged_compact_id'],a['compact_id'])
                self.assertEqual(life.status()['episodes'],2)
                self._delete(1,chat=dm)
                self.assertIn('архив',tool('list',place=dm))
                self.assertIn('архив',tool('read',place=dm,compact_id=b['compact_id']))
        with runtime.Store() as store, runtime.activate(store):
            self.assertEqual(life.status()['episodes'],2)
            self.assertEqual(life.stream_status(dm)['compacts']['presentable'],0)

    def test_merged_place_split_and_legacy(self):
        alias = ROOM+'__topic__50'
        life.bind_place(ROOM,[alias])
        a = self._compact([self._msg(9,'root')])
        b = self._compact([self._msg(10,'alias',chat=alias)],chat=alias)
        old = life._write_compact(ROOM,dict(summary='flat'),tier=1,depth=1,source_events=[],
                                  source_compacts=[],event_count=0,continued=False,legacy=True)
        routes.observe(ROOM,kind='get_forum_topics_ok',message_id=1)
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                self.assertEqual([r['id'] for r in life.list_compacts(alias)],[b['id']])
                self.assertFalse(life.read_compact(a['id'],alias)['ok'])
                self.assertFalse(life.rewrite_compact_text(a['id'],'foreign',chat_id=alias)['ok'])
                self.assertEqual(life.refold_plan(alias),[(alias,b['id'])])
                self.assertEqual([r['id'] for r in life.list_compacts(ROOM)],[old['id'],a['id']])
                self.assertFalse(life.read_compact(old['id'],ROOM)['meta']['presentable'])
                self.assertEqual(life.status()['compacts'],3)
                self.assertEqual(life.refresh_debt(ROOM)['covered'],2)

    def test_archive_correction_precedes_manual_read(self):
        cid = self._compact([self._msg(17,'before')])['id']
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                gc.observe_message(peer_id=ROOM,message_id=17,topic_id=None,text='after',
                                   timestamp=17,sender_name='Николай',sender_id=42,
                                   edited_at=90,origin='backfill',reply_to_message_id=None)
                self.assertEqual(life.status()['pending_revision_peers'],[ROOM])
                self.assertFalse(life.read_compact(cid,ROOM)['meta']['presentable'])
                self.assertNotIn('pending_revision_peers',life.status())
                self.assertEqual(life.refresh_debt(ROOM)['needs_refresh'],1)
                self.assertIn('after',str(life.prepare_authored_fold(ROOM)['sources']))

    def test_offer_repair_and_predecessor_conflict(self):
        dm = '215'
        with runtime.Store() as store:
            store.import_room(dm)
            with runtime.activate(store), no_scan(), patch.multiple(life,HOT_LO=2,HOT_HI=3,HOT_HARD_HI=4):
                for i in range(1,7):
                    self._msg(i,str(i),chat=dm)
                self.assertTrue(life.compact_if_due(dm)['offered'])
                draft = life.prepare_authored_fold(dm,source_kind='offer',limit=1)
                first = life.apply_authored_fold(dm,draft['selection'],'started')
                self.assertTrue(first['ok'],first)
                draft = life.prepare_authored_fold(dm,source_kind='hot')
                self.assertTrue(life.rewrite_compact_text(first['compact_id'],'changed',chat_id=dm)['ok'])
                conflict = life.apply_authored_fold(dm,draft['selection'],'not published')
                self.assertEqual(conflict['reason'],'previous_compact_changed')
                repair = life.prepare_repair_fold(dm)
                self.assertFalse(life.apply_authored_fold(dm,repair['selection'],'not mine')['ok'])
                fixed = life.apply_repair_fold(dm,repair['selection'],'repair',model='synthetic',prompt_sha256='a'*64)
                self.assertTrue(fixed['ok'],fixed)
                self.assertIn('Mechanical availability repair',life.read_compact(fixed['compact_id'],dm)['text'])
                self.assertEqual(life.stream_status(dm)['hot'],1)

    def test_interrupted_publication_not_returned_as_retry(self):
        self._msg(1,'first')
        self._msg(2,'second')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                draft = life.prepare_authored_fold(ROOM,source_kind='hot')
                with patch.object(runtime,'_sync',side_effect=OSError('after link')):
                    out = life.apply_authored_fold(ROOM,draft['selection'],'committed?')
                self.assertEqual(out['reason'],'linked_reconciliation_required')
                self.assertTrue(out['linked'])
                self.assertTrue((life.BASE/out['path']).is_file())
                with self.assertRaises(RuntimeError):
                    life.status()

    def test_no_walk_on_one_edit_and_list(self):
        def steps(store):
            count = 0
            def tick():
                nonlocal count
                count += 1
                return 0
            store.db.set_progress_handler(tick,1)
            try:
                with no_scan():
                    life.stream_status(ROOM)
                    life.status()
                    life.list_compacts(ROOM,limit=2)
                    life.list_compacts(ROOM,tier=1,since='2099',limit=2)
            finally:
                store.db.set_progress_handler(None,0)
            return count
        self._compact([self._msg(1,'only changed')])
        self._edit(1,'correction')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                first = steps(store)
        for i in range(2,103):
            self._compact([self._msg(i,'unrelated')])
        runtime.Store.rebuild(ROOM)
        with runtime.Store() as store, runtime.activate(store):
            self.assertLess(steps(store),first+300)
