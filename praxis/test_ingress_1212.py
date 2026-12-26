"""Cold ingress, day ownership and short STATE regression checks."""
import os
from pathlib import Path
from unittest.mock import patch

import capabilities as caps
import memory_life as life
from test_coverage_vs_current import Base as RoomCase, ROOM
from test_capabilities import Base as CapsCase


class Ingress(RoomCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, PRAXIS_EVENTS_CACHE="on", PRAXIS_WARM_INGRESS="1")
        env.start()
        self.addCleanup(env.stop)
        for name in ("_EVENTS_CACHE", "_EVENT_LOOKUPS"):
            active = patch.object(life, name, {})
            active.start()
            self.addCleanup(active.stop)

    def test_only_appended_row_ranked_and_old_reader_unchanged(self):
        self._msg(11, "first", ts=1000)
        self._msg(12, "second", ts=90000)
        life.warm_ingress()
        path = life._event_file(1000)
        old = life._event_file_records(path)
        keys = old.conversation_rows()
        historical = life._event_file_records(life._event_file(90000))
        self.assertIn(str(path), life._EVENT_LOOKUPS)
        with patch.object(life, "_epoch", wraps=life._epoch) as stamp:
            self._msg(13, "third", ts=1001)
            new = life._event_file_records(path)
            self.assertEqual(len(new.conversation_rows()), 2)
            self.assertIs(keys[0], new.conversation_rows()[0])
            self.assertNotIn((keys[0][-1]["ts"],), [c.args for c in stamp.call_args_list])
        self.assertEqual(len(old), 1)
        self.assertEqual(len(keys), 1)
        self.assertIs(historical, life._event_file_records(life._event_file(90000)))
        self.assertEqual(len(life._lookup_events(native_id=13)), 1)

    def test_external_replacement_and_removal(self):
        self._msg(11, "first", ts=1000)
        life.warm_ingress()
        path = life._event_file(1000)
        copy = path.with_suffix(".tmp")
        copy.write_bytes(path.read_bytes().replace(b"first", b"FRESH"))
        copy.replace(path)
        self.assertIn("FRESH", life._lookup_events(native_id=11)[0]["text"])
        self.assertIn("FRESH", life.iter_events(chat_id=ROOM, kinds={"conversation_message"})[0]["text"])
        path.unlink()
        self.assertEqual(life._lookup_events(native_id=11), [])

    def test_transient_read_not_published(self):
        self._msg(11, "first")
        life._EVENT_LOOKUPS.clear()
        life._EVENTS_CACHE.clear()
        with patch.object(Path, "open", side_effect=PermissionError()):
            self.assertEqual(life._lookup_events(native_id=11), [])
        self.assertFalse(life._EVENT_LOOKUPS)
        self.assertEqual(len(life._lookup_events(native_id=11)), 1)

    def test_warm_disabled_and_failure_do_not_own_state(self):
        with patch.object(life, "_event_paths", side_effect=OSError()) as read:
            with patch.dict(os.environ, PRAXIS_WARM_INGRESS="0"):
                life.warm_ingress()
            read.assert_not_called()
            with self.assertLogs(life.log, level="WARNING"):
                life.warm_ingress()
            read.assert_called_once()
        self.assertFalse(life.STATE_DIR.exists())
        self._msg(11, "first")
        self.assertEqual(len(life._lookup_events(native_id=11)), 1)

    def test_edit_then_delete_match_fresh_rebuild_once(self):
        self._msg(11, "first")
        life.warm_ingress()
        for i, kind in enumerate(("edit:1", "delete")):
            key = "11:" + kind
            with patch.object(life, "_save_state", wraps=life._save_state) as save:
                rec = life.record_message(ROOM, kind, source_id=key, ts=12+i, dedupe_key=key)
            self.assertEqual(save.call_count, 1)
            state = life._load_state(ROOM, rebuild=False)
            self.assertEqual([x["id"] for x in state["dedupe"]].count(rec["id"]), 1)
            self.assertEqual([x["source_id"] for x in state["hot"]], [key])
            life._EVENT_LOOKUPS.clear()
            life._EVENTS_CACHE.clear()
            life.note_message_revision(ROOM, 11, kind)
            after = life._load_state(ROOM, rebuild=False)
            for field in ("dedupe", "hot", "frontier"):
                self.assertEqual(state[field], after[field])

    def test_unterminated_day_and_torn_tail_keep_delete(self):
        self._msg(11, "first")
        path = life._event_file(11)
        prefix = path.read_bytes() + b'{"bad"'
        path.write_bytes(prefix)
        # Reproduce a restart with an incomplete day on disk.
        life._EVENT_LOOKUPS.clear()
        life._EVENTS_CACHE.clear()
        life.warm_ingress()
        self.assertNotIn(str(path), life._EVENT_LOOKUPS)
        self.assertNotIn(str(path), life._EVENTS_CACHE)
        rec = life.record_message(ROOM, "gone", source_id="11:delete", ts=12, dedupe_key="gone")
        self.assertTrue(path.read_bytes().startswith(prefix+b"\n"))
        life._EVENT_LOOKUPS.clear()
        life._EVENTS_CACHE.clear()
        self.assertEqual(life._lookup_events(native_id=11)[-1]["id"], rec["id"])
        self.assertEqual([x["id"] for x in life.rebuild_state(ROOM)["hot"]], [rec["id"]])
        with self.assertRaises(ValueError):
            life._event_file_records(path, strict=True)

    def test_short_write_and_missing_revision_stay_dirty(self):
        self._msg(11, "first")
        dirty = life._state_path(ROOM).with_suffix(".dirty")
        real_write = os.write
        def short(fd, data):
            return 2 if b"praxis.life.event.v1" in data else real_write(fd, data)
        with patch.object(life.os, "write", side_effect=short):
            with self.assertRaises(OSError):
                life.record_message(ROOM, "bad", source_id="11:edit:1", ts=12)
        self.assertTrue(dirty.exists())
        life.rebuild_state(ROOM)
        with patch.object(life, "_lookup_events", return_value=[]):
            with self.assertRaises(OSError):
                life.record_message(ROOM, "gone", source_id="11:delete", ts=13)
        self.assertTrue(dirty.exists())
        self.assertEqual([x["source_id"] for x in life.rebuild_state(ROOM)["hot"]], ["11:delete"])


class State(CapsCase):
    def test_short_view_matches_full_and_does_not_probe(self):
        for on in (True, False):
            with patch.object(caps.work_loop, "reply_hand_enabled", return_value=on), \
                    patch.object(caps.mailer, "configured", return_value=on), \
                    patch.object(caps, "_web_search_on", return_value=on):
                caps._CACHE.update(fp=None, snap=None)
                full = caps.snapshot()
                with patch.object(caps, "snapshot", side_effect=AssertionError) as probe, \
                        patch.object(caps, "_fingerprint", side_effect=AssertionError) as walk:
                    small = caps.state_snapshot()
                    line = caps.state_line()
                    self.assertTrue(line)
                    probe.assert_not_called()
                    walk.assert_not_called()
                for key in ("base", "owner", "self"):
                    self.assertEqual(small["tools"][key], full["tools"][key])
                for key in ("web_search", "mail"):
                    self.assertIs(small["tools"]["gates"][key], on)
                self.assertEqual(small["limits"]["max_tool_iters"], full["limits"]["max_tool_iters"])
                self.assertEqual(small["autonomy"]["merge_mode"], full["autonomy"]["merge_mode"])
                with patch.object(caps, "state_snapshot", return_value=full):
                    self.assertEqual(line, caps.state_line())
