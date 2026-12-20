"""Admission shortcuts preserve the same revocations, text and detached read cut."""
import contextlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import frame_epoch as epoch
import group_context as group
import memory_life as life
import memory_provenance as provenance


PEER = "-100999997"
STAMP = "2026-12-11T00:00:00Z"


class Archive(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(group, GROUPS_DIR=base / "groups",
                                        STATE_DIR=base / "state", _KEY_CACHE={}))

    def say(self, mid, text="neighbor", **kw):
        return group.observe_message(peer_id=PEER, topic_id=2, message_id=mid, sender_id=3,
            sender_name="Probe", timestamp=STAMP, text=text, reply_to_message_id=None, **kw)

    def bundle(self, query=""):
        return group.orientation_bundle(PEER, current_topic=1, current_members=frozenset({1}),
            cross_topics="map", confirmed_forum=True, query=query)

    def test_only_a_warm_unseen_id_skips_the_archive(self):
        self.say(11)
        with patch.object(group, "_iter_lines", wraps=group._iter_lines) as read:
            self.assertIsNone(group.latest_message(PEER, 12))
            read.assert_not_called()
            self.assertEqual(group.latest_message(PEER, 11)["text"], "neighbor")
            self.assertEqual(read.call_count, 1)
            group._KEY_CACHE.clear()
            self.assertIsNone(group.latest_message(PEER, 12))
            self.assertEqual(read.call_count, 2)
        self.say(12, edited_at=STAMP)
        self.assertTrue(group.latest_message(PEER, 12)["edited_at"])
        group.observe_deletion(peer_id=PEER, message_id=13, timestamp=STAMP)
        self.assertEqual(group.latest_message(PEER, 13)["kind"], "deletion")

    def test_external_append_and_replacement_invalidate_absence(self):
        self.say(11)
        path = group.archive_path(PEER)
        raw = path.read_bytes()
        with path.open("ab") as out:
            out.write(raw.replace(b'"message_id":11', b'"message_id":12'))
        self.assertEqual(group.latest_message(PEER, 12)["text"], "neighbor")
        self.say(14)
        st = path.stat()
        tmp = path.with_suffix(".new")
        tmp.write_bytes(path.read_bytes().replace(b'"message_id":14', b'"message_id":15'))
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        tmp.replace(path)
        self.assertEqual(group.latest_message(PEER, 15)["message_id"], 15)

    def test_one_physical_scan_on_rebuild_and_no_persisted_preview_body(self):
        for mid, query in [(21, ""), (22, "neighbor")]:
            self.say(mid, "neighbor unique-probe-body")
            with patch.object(group, "_iter_lines", wraps=group._iter_lines) as read:
                rebuilt = self.bundle(query)
                read.assert_called_once()
            self.assertIn("unique-probe-body", rebuilt)
            self.assertEqual(rebuilt, self.bundle(query))
            self.assertNotIn("unique-probe-body", group.projection_path(PEER).read_text())

    def test_deletion_between_map_and_preview_forces_a_fresh_read(self):
        self.say(21, "neighbor vanished-text")
        real = group.map_text
        def interleave(*args, **kw):
            text = real(*args, **kw)
            group.observe_deletion(peer_id=PEER, message_id=21, timestamp=STAMP)
            return text
        with patch.object(group, "map_text", interleave):
            self.assertNotIn("vanished-text", self.bundle("neighbor"))


class Snapshot(unittest.TestCase):
    def test_projection_is_detached_and_join_keeps_superseded_revisions(self):
        def row(n, source, ts):
            return dict(id=str(n), chat_id=PEER, source="telegram", source_id=source, ts=ts,
                        kind="conversation_message", direction="in", text=str(n), meta={"is_dm": False})
        rows = [row(1, "7", 1), row(2, "7:edit:x", 8), row(3, "7:edit:y", 5),
                row(4, "7:delete", 7), row(5, "8", 2), row(6, "synthetic", 4)]
        rows[1]["chat_id"] += "__topic__4"
        detached = []
        @contextlib.contextmanager
        def guard(_):
            yield
            detached.append(True)
        def require_guard(*a, **k):
            self.assertFalse(detached)
            return {"hot": []}
        real = provenance.current_conversation_events
        def project(events, **kw):
            self.assertEqual(detached, [True])
            return real(events, **kw)
        with (patch.object(life, "_state_write_guard", guard), patch.object(life, "place_key", str),
              patch.object(life, "_member_keys", return_value=[PEER]),
              patch.object(life, "iter_events", return_value=rows),
              patch.object(life, "_both_graphs", return_value=({}, {}, False)),
              patch.object(life, "_load_state", side_effect=require_guard),
              patch.object(provenance, "current_conversation_events", project),
              patch.object(provenance, "event_row_indexable", return_value=True),
              patch.object(provenance, "telegram_revision", wraps=provenance.telegram_revision) as parse):
            cut = life.epoch_snapshot(PEER, tape_peer=PEER)
            self.assertEqual(parse.call_count, len(rows))
        self.assertEqual(cut["current_event_ids"], ["4", "5", "6"])
        self.assertEqual(cut["telegram_rows"], life.epoch_telegram_rows(rows, PEER))
        self.assertEqual([(r[0], r[3]) for r in cut["telegram_rows"]],
                         [(7, False), (7, False), (7, False), (7, True), (8, False)])
        self.assertEqual(real([rows[5], rows[5]]), [rows[5], rows[5]])

    def test_bound_envelope_skips_the_store_but_not_the_capacity_guard(self):
        selected = dict(n=1, boundary="a", chat=PEER, cursor={"x": 4}, bootstrap_cursor={},
                        selection="frozen", complete=True, gaps=[],
                        capacity=dict(within=True, chars=3, cap=9),
                        envelope=dict(blocks=[["room", "json", "abc"]], anchor=3, n=1,
                                      frozen_at=1, reason="new", chars=3))
        with (patch.object(epoch, "tape_store_guard", side_effect=AssertionError("store lock")),
              patch.object(epoch, "load", side_effect=AssertionError("disk read")),
              epoch.bind(PEER, 3, tape=selected)):
            frozen, receipt = epoch.serve(PEER, 3, [("room", "json", "new")])
            self.assertEqual(frozen, [("room", "json", "abc")])
            self.assertIn("room", receipt["drift"])
            epoch.bound_tape(PEER)["capacity"]["within"] = False
            with self.assertRaises(epoch.EpochUnavailable):
                epoch.serve(PEER, 3, [])
