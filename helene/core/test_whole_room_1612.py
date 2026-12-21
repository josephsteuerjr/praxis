"""A whole-room read includes proven root folds without adopting the topic."""
import os
from unittest import mock

import frame_epoch as fe
import group_context as gc
import memory_life as ml
import telegram_routes as tr
from test_coverage_vs_current import Base, ROOM, OTHER

LOCAL = ROOM + "__topic__1329"
ALIAS = ROOM + "__topic__898"


class SharedRoomRead(Base):
    def setUp(self):
        super().setUp()
        for module, key, value in ((fe, "STORE", self.tmp / "epochs"),
                                   (gc, "GROUPS_DIR", self.tmp / "groups"),
                                   (gc, "_KEY_CACHE", {})):
            self.enterContext(mock.patch.object(module, key, value))
        self.enterContext(mock.patch.dict(os.environ, {fe.MAX_CHARS_ENV: "400000"}))
        self.addCleanup(fe.reset)
        self.assertEqual(ml.bind_place(ROOM, [ALIAS]), 1)

    def archive(self, mid, text, topic=898):
        gc.observe_message(peer_id=ROOM, topic_id=topic, message_id=mid,
                           sender_id=12, sender_name="Николай", reply_to_message_id=None,
                           timestamp="2026-01-01T00:00:00Z", text=text, origin="live",
                           life_source=dict(source_id=str(mid), direction="in",
                                            line="Николай: " + text))

    def prepare(self, whole=True):
        return fe.prepare_tape(LOCAL, peer_id=ROOM, topic_id=1329, whole_room=whole,
                               members=None if whole else [1329])

    def test_shared_coverage_reconciles_old_tape_and_preserves_local_memory(self):
        sources = []
        for mid in range(1, 9):
            text = f"folded {mid} " + "x"*2000
            sources.append(self._msg(mid, text, chat=ALIAS))
            self.archive(mid, text)
        shared = self._compact(sources, chat=ROOM, summary="shared recap")
        local = self._compact([self._msg(10, "local first", chat=LOCAL)],
                              chat=LOCAL, summary="local recap")
        self._msg(11, "still here", chat=LOCAL)
        self.archive(12, "orphan without proof")
        self.archive(2, "different event bytes", topic=37)
        self._msg(13, "another group", chat=OTHER)
        bindings = ml.bindings()
        raw = {p:p.read_bytes() for d in (gc.GROUPS_DIR, ml.EVENTS_DIR, ml.COMPACTS_DIR,
                                           ml.STATE_DIR) for p in d.rglob("*") if p.is_file()}
        with mock.patch.object(ml, "_shared_epoch_root", return_value=None, create=True):
            large = self.prepare()
        self.assertGreater(large["capacity"]["chars"], 16000)
        small = self.prepare()
        self.assertGreater(small["n"], large["n"])
        self.assertLess(small["capacity"]["chars"], 6000)
        self.assertTrue(small["complete"])
        for receipt in (shared, local):
            self.assertIn(receipt["id"], small["summary"])
        text = "\n".join(r["line"] for r in small["rows"])
        self.assertNotIn("folded 1", text)
        self.assertNotIn("another group", text)
        self.assertIn("still here", text)
        self.assertIn("orphan without proof", text)
        self.assertIn("different event bytes", text)
        self.assertEqual(self.prepare()["rows"], small["rows"])
        self.assertEqual(self.prepare()["n"], small["n"])
        self.assertEqual({p:p.read_bytes() for p in raw}, raw)
        self.assertEqual(ml.bindings(), bindings)
        self.assertEqual(ml.place_key(LOCAL), LOCAL)
        self.assertNotIn("shared recap", ml.epoch_snapshot(LOCAL)["summary"])
        self.assertNotIn("local recap", ml.epoch_snapshot(ROOM)["summary"])

    def test_cross_place_revision_and_outbound_attribution(self):
        self._msg(14, "old in root", chat=ROOM)
        self._delete(14, chat=LOCAL)
        self._msg(15, "old in topic", chat=LOCAL)
        self._edit(15, "revision in sibling", chat=ALIAS)
        for chat, mid, text in ((ALIAS, 16, "there"), (LOCAL, 17, "here")):
            ml.record_message(chat, "Praxis: " + text, actor="Praxis", direction="out",
                              ts=20000+mid, source_id=str(mid),
                              dedupe_key=f"telegram:{chat}:{mid}:out")
        selected = self.prepare()
        rows = selected["rows"]
        lines = "\n".join(r["line"] for r in rows)
        self.assertNotIn("old in", lines)
        self.assertIn("revision in sibling", lines)
        self.assertIn("deleted #14", lines)
        self.assertEqual([r["role_line"] for r in rows if r["self"]], ["here"])
        self.assertEqual([r["line"] for r in rows if r.get("other_topic")], ["Praxis: there"])
        self.assertEqual(self.prepare()["rows"], rows)

    def test_restricting_the_scope_removes_room_rows_and_summary(self):
        self._compact([self._msg(20, "early", chat=ROOM)], chat=ROOM, summary="root-only block")
        self._msg(21, "only in sibling", chat=ALIAS)
        self._msg(22, "local line", chat=LOCAL)
        wide = self.prepare()
        self.assertIn("root-only block", wide["summary"])
        self.assertIn("only in sibling", str(wide["rows"]))
        narrow = self.prepare(False)
        self.assertNotIn("root-only block", narrow["summary"])
        self.assertNotIn("only in sibling", str(narrow["rows"]))
        self.assertIn("local line", str(narrow["rows"]))
        self.assertNotEqual(wide["boundary"], narrow["boundary"])

    def test_proven_forum_and_mismatched_route_cannot_import_room(self):
        self._msg(23, "room source", chat=ROOM)
        self._msg(24, "local", chat=LOCAL)
        self._msg(25, "elsewhere", chat=OTHER)
        tr.observe(ROOM, kind="get_forum_topics_ok", message_id=1)
        self.assertFalse(tr.read_scope(ROOM, 1329).whole_room)
        self.assertNotIn("room source", str(self.prepare()["rows"]))
        for peer, topic in ((OTHER, 1329), (ROOM, 9000)):
            snap = ml.epoch_snapshot(LOCAL, tape_peer=peer, whole_topic=topic)
            self.assertFalse(snap.get("shared_room"))
            self.assertEqual([row["chat"] for row in snap["hot"]], [LOCAL])

    def test_unbound_group_is_not_flattened(self):
        key = OTHER + "__topic__1329"
        self._msg(31, "private room row", chat=OTHER)
        self._msg(32, "own", chat=key)
        snap = ml.epoch_snapshot(key, tape_peer=OTHER, whole_topic=1329)
        self.assertEqual([row["chat"] for row in snap["hot"]], [key])
        self.assertNotIn(key, ml.bindings())

    def test_a_new_root_fold_invalidates_an_existing_combined_boundary(self):
        self._msg(40, "local", chat=LOCAL)
        first = self._msg(41, "previous room hot", chat=ROOM)
        old = self.prepare()
        self.assertIn("previous room hot", str(old["rows"]))
        self._compact([first], chat=ROOM, summary="new root block")
        new = self.prepare()
        self.assertIn("new root block", new["summary"])
        self.assertNotIn("previous room hot", str(new["rows"]))
        self.assertNotEqual(new["boundary"], old["boundary"])
        self.assertEqual(self.prepare()["n"], new["n"])

    def test_large_root_cannot_displace_the_local_recap(self):
        self._compact([self._msg(50, "local", chat=LOCAL)], chat=LOCAL,
                      summary="local continuity " * 40)
        self._compact([self._msg(51, "room1", chat=ROOM), self._msg(52, "room2", chat=ROOM)],
                      chat=ROOM, summary="wide memory " * 400)
        local = ml.epoch_snapshot(LOCAL, summary_max_chars=2400)
        joined = fe.prepare_tape(LOCAL, peer_id=ROOM, topic_id=1329, whole_room=True,
                                 summary_max_chars=2400)
        self.assertIn("local continuity", local["summary"])
        self.assertIn(local["summary"], joined["summary"])
        self.assertIn("wide memory", joined["summary"])
        self.assertLessEqual(len(joined["summary"]), 2400)

    def test_scope_change_does_not_override_a_proven_topic(self):
        self._msg(53, "other branch", chat=ALIAS)
        self._msg(54, "same thread", chat=LOCAL)
        broad = self.prepare()
        tr.observe(ROOM, kind="get_forum_topics_ok", message_id=1)
        restricted = self.prepare(False)
        self.assertNotEqual(broad["n"], restricted["n"])
        self.assertNotIn("other branch", str(restricted["rows"]))
        self.assertIn("same thread", str(restricted["rows"]))
        self.assertEqual(ml.place_key(LOCAL), LOCAL)
