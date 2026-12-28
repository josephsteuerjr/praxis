"""An edit may reuse only its own already persisted, unchanged projection."""
import asyncio
import os
from unittest.mock import patch

import memory_life as life
from test_coverage_vs_current import Base, ROOM, OTHER


class RevisionPass(Base):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, PRAXIS_EVENTS_CACHE="on")
        env.start()
        self.addCleanup(env.stop)
        self.initial = self._msg(301, "old")
        life.rebuild_state(ROOM)

    def write(self, proof, sid="301:edit:2", text="new"):
        return life.record_message(
            ROOM, "Николай: " + text, actor="Николай", direction="in",
            source_id=sid, dedupe_key=f"telegram:{ROOM}:{sid}:in", ts=1000,
            revision_order=int(sid.rsplit(":", 1)[-1]) if ":edit:" in sid else 0,
            _projection_out=proof)

    def project(self, proof, *, hit, mid=301, room=ROOM):
        with patch.object(life, "rebuild_state", wraps=life.rebuild_state) as rebuild:
            result = life.note_message_revision(room, mid, "Николай: new", **proof)
            self.assertEqual(rebuild.call_count == 0, hit)
            return result

    def test_exact_edit_once(self):
        ticket = {}
        self.write(ticket)
        self.assertTrue(ticket)
        before = life._load_state(ROOM)
        self.assertEqual(self.project(ticket, hit=True), {
            "chat_id": ROOM, "message_id": 301, "matched": True, "collapsed": 0})
        self.assertEqual(before, life._load_state(ROOM))
        self.project(ticket, hit=False)

    def test_delete_once_then_ordinary_call(self):
        ticket = {}
        self.write(ticket, "301:delete", "removed")
        self.project(ticket, hit=True)
        self.project({}, hit=False)

    def test_duplicate_and_dirty_retry(self):
        ticket = {}
        self.write(ticket)
        life._state_path(ROOM).with_suffix(".dirty").touch()
        self.write(ticket)
        self.assertFalse(ticket)
        self.project(ticket, hit=False)

    def test_crash_after_append(self):
        ticket = {}
        with patch.object(life, "_save_state", side_effect=OSError("power loss")):
            with self.assertRaises(OSError):
                self.write(ticket)
        self.assertFalse(ticket)
        dirty = life._state_path(ROOM).with_suffix('.dirty')
        self.assertTrue(dirty.exists())
        self.write(ticket)
        self.assertFalse(dirty.exists())
        self.assertFalse(ticket)
        self.project(ticket, hit=False)
        self.assertIn("new", life._load_state(ROOM)["hot"][-1]["line"])

    def test_direct_append_recovered_before_legacy_import_saves_state(self):
        row = life.append_event('conversation_message', chat_id=ROOM, text='direct', direction='in')
        dirty = life._state_path(ROOM).with_suffix('.dirty')
        self.assertTrue(dirty.exists())
        life.bootstrap_legacy(ROOM, ['legacy: entry'])
        self.assertFalse(dirty.exists())
        self.assertIn(row['id'], [item['id'] for item in life._load_state(ROOM)['hot']])

    def test_intervening_compact(self):
        ticket = {}
        row = self.write(ticket)
        self._compact([row])
        self.project(ticket, hit=False)

    def test_intervening_revision(self):
        ticket = {}
        self.write(ticket)
        self.write({}, "301:edit:3", "newer")
        self.project(ticket, hit=False)
        self.assertIn("newer", life._load_state(ROOM)["hot"][-1]["line"])

    def test_late_old_and_deleted_do_not_revive(self):
        self.write({}, "301:edit:3", "newer")
        ticket = {}
        self.write(ticket)
        self.project(ticket, hit=True)
        self.assertIn("newer", life._load_state(ROOM)["hot"][-1]["line"])
        self.write({}, "301:delete", "removed")
        self.write(ticket, "301:edit:1", "late")
        self.project(ticket, hit=True)
        self.assertNotIn("late", str(life._load_state(ROOM)["hot"]))

    def test_state_only_row_retained(self):
        ticket = {}
        self.write(ticket)
        st = life._load_state(ROOM)
        st["hot"].append(dict(id="manual", line="must survive"))
        life._save_state(st)
        self.project(ticket, hit=False)
        self.assertTrue(any(x.get("state_residual") for x in life._load_state(ROOM)["hot"]))

    def test_wrong_place_and_message(self):
        self._msg(301, "other", chat=OTHER)
        self._msg(302, "nearby")
        for mid, place, sid in ((302, ROOM, "301:edit:3"), (301, OTHER, "301:edit:4")):
            ticket = {}
            self.write(ticket, sid)
            self.project(ticket, mid=mid, room=place, hit=False)

    def test_routes_changed(self):
        ticket = {}
        self.write(ticket)
        members = life._member_keys(ROOM)
        with patch.object(life, "_member_keys", return_value=members+[ROOM+"__topic__1"]):
            self.project(ticket, hit=False)

    def test_stamp_failure_after_append_and_before_save(self):
        ticket = {}
        with patch.object(life.memory_provenance, "publication_evidence_stamp", side_effect=OSError):
            self.write(ticket)
        self.assertFalse(ticket)
        self.project(ticket, hit=False)

    def test_intervening_dirty_or_revocation(self):
        ticket = {}
        self.write(ticket)
        life._state_path(ROOM).with_suffix(".dirty").touch()
        self.project(ticket, hit=False)
        self.write(ticket, "301:edit:3")
        with patch.dict(os.environ, PRAXIS_KEAT_CAPTURE="on"), patch(
                "keat_live.invalidate_native", side_effect=OSError("no capture")):
            with self.assertRaises(OSError):
                self.project(ticket, hit=True)

    def test_runner_issues_proof_only_for_new_revision(self):
        from test_deep_group_context import runner
        async def record(d):
            return await runner._record_life_message_offloop(
                ROOM, "Николай: new", actor="Николай", direction="in",
                source_id="301:edit:4", is_dm=False, ts=8000,
                dedupe_key="telegram:test:301:edit", _projection_out=d)
        with patch.object(runner, "_persisted_life_sources", set()), patch.object(
                runner, "_LIFE_RECORD_LOCKS", {}):
            ticket = {}
            self.assertTrue(asyncio.run(record(ticket)))
            self.project(ticket, hit=True)
            self.assertTrue(asyncio.run(record(ticket)))
            self.assertFalse(ticket)

    def test_partial_read_does_not_hide_terminal_delete(self):
        life.record_message(ROOM, "removed", source_id="301:delete", ts=90000,
                            dedupe_key="telegram:prior:delete")
        ticket = {}
        original = life._event_file_records
        skip = False
        once = False
        rebuild = life.rebuild_state
        def read(path, **kw):
            nonlocal once
            if skip and path == life._event_file(90000) and not once:
                once = True
                return []
            return original(path, **kw)
        def rebuilding(*a, **k):
            nonlocal skip
            skip = True
            return rebuild(*a, **k)
        with patch.object(life, "_event_file_records", side_effect=read), patch.object(
                life, "rebuild_state", side_effect=rebuilding):
            self.write(ticket)
        self.assertTrue(once)
        self.project(ticket, hit=False)
        self.assertNotIn("Николай: new", str(life._load_state(ROOM)["hot"]))

    def test_transient_graph_read(self):
        self._compact([self.initial])
        ticket = {}
        with patch.object(life, "_both_graphs", return_value=({}, {}, False)):
            self.write(ticket)
        self.project(ticket, hit=False)

    def test_same_cached_days_no_second_materialization(self):
        ticket = {}
        self.write(ticket)
        with patch.object(life, "iter_events", wraps=life.iter_events) as events:
            self.project(ticket, hit=True)
        self.assertEqual(events.call_count, 0)

    def test_day_evicted_or_cache_disabled(self):
        ticket = {}
        self.write(ticket)
        with patch.object(life, "_EVENTS_CACHE", {}):
            self.project(ticket, hit=False)
        with patch.dict(os.environ, PRAXIS_EVENTS_CACHE="off"):
            self.write(ticket, "301:edit:4")
            self.project(ticket, hit=False)

    def test_read_error_during_day_check(self):
        ticket = {}
        self.write(ticket)
        original = life._event_paths
        def unreadable(*, strict=False):
            if strict:
                raise OSError("listing")
            return original(strict=strict)
        with patch.object(life, "_event_paths", side_effect=unreadable):
            self.project(ticket, hit=False)
