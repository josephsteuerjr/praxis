"""Grouped admission, peer-wide revision proof and emergency compaction."""
import os
from unittest import mock

import epoch_repair as er
import frame_epoch as fe
import group_context as gc
import memory_life as ml
import memory_provenance as mp
import telegram_routes as tr
from test_coverage_vs_current import Base, ROOM, OTHER
from test_epoch_repair_2710 import selection, trigger

TOPIC = ROOM + "__topic__37"


class PeerRevision(Base):
    def conflicting(self):
        for i in range(1, 5):
            self._msg(i, "original %s" % i)
        for i in (2, 3, 4):
            self._delete(i, ts=12)
        for i in (2, 3, 4):
            self._delete(i, chat=TOPIC, ts=12)
        for i in (5, 6, 7):
            self._msg(i, "new %s" % i, ts=20+i)

    def test_maintenance_publishes_only_current_events_keeps_raw(self):
        self.conflicting()
        old = {p: p.read_bytes() for p in ml.EVENTS_DIR.glob("*.jsonl")}
        plan = ml.prepare_repair_fold(ROOM)
        ids = [row["source_id"] for row in plan["sources"]]
        self.assertEqual(ids, ["1", "5", "6"])
        result = ml.apply_repair_fold(ROOM, plan["selection"], "Factual summary",
                                      model="aux", prompt_sha256="b"*64)
        self.assertTrue(result["ok"], result)
        proof, _ = mp.publication_evidence_index(ml.MEM_DIR)
        self.assertTrue(mp.compact_evidence(result["compact_id"], proof)["valid"])
        self.assertTrue(mp.compact_coverage(result["compact_id"], proof)["valid"])
        for path, data in old.items():
            self.assertTrue(path.read_bytes().startswith(data))
        remaining = ml.rebuild_state(ROOM)["hot"]
        self.assertEqual({row["source_id"] for row in remaining}, {"2:delete", "3:delete", "4:delete", "7"})

    def test_new_same_place_event_during_proof_retries_without_publishing(self):
        self.conflicting()
        self.enterContext(mock.patch.object(er, "BASE", self.tmp))
        drift = mp.publication_drift
        def append(*args, **kwargs):
            ml.append_event("test_observation", chat_id=ROOM, ts=86401.0)
            return drift(*args, **kwargs)
        selected = dict(complete=True, rows=[], capacity=dict(within=False))
        req = dict(chat=ROOM, id="retained")
        with mock.patch.object(er, "_selection", return_value=selected), \
                mock.patch.object(er, "_recap", side_effect=EmergencyCompaction.recap), \
                mock.patch.object(mp, "publication_drift", side_effect=append):
            result = er.repair_step(req)
        self.assertEqual(result["state"], "retry")
        self.assertEqual(result["reason"], "proof_changed")
        self.assertEqual(er._rows()[-1]["event"], "proof_retry")
        self.assertFalse(list(ml.COMPACTS_DIR.glob("*/*.md")))
        plan = ml.prepare_repair_fold(ROOM)
        published = ml.apply_repair_fold(ROOM, plan["selection"], "Revalidated",
                                         model="aux", prompt_sha256="b"*64)
        self.assertTrue(published["ok"], published)

    def test_invalid_readback_does_not_authorize_indefinite_retry(self):
        self.conflicting()
        prepared = ml.prepare_repair_fold(ROOM)
        with mock.patch.object(mp, "publication_drift", side_effect=ValueError("file rewritten")):
            refused = ml.apply_repair_fold(ROOM, prepared["selection"], "Untrusted",
                                           model="aux", prompt_sha256="b"*64)
        self.assertEqual(refused["reason"], "compact_readback_failed")
        self.assertFalse(refused.get("proof_changed"))
        self.assertFalse(list(ml.COMPACTS_DIR.glob("*/*.md")))

    def test_authored_uses_same_scope_without_importing_other_topic(self):
        self.conflicting()
        plan = ml.prepare_authored_fold(ROOM, source_kind="hot")
        self.assertEqual([x["source_id"] for x in plan["sources"]], ["1", "5", "6"])
        self.assertTrue(ml.apply_authored_fold(ROOM, plan["selection"], "Authored")["ok"])

    def test_late_cross_place_revision_invalidates_prepared_batch(self):
        for i in range(1, 6):
            self._msg(i, "source %s" % i)
        self._delete(2, chat=OTHER)
        self._delete(3, ts=30)
        self._delete(3, chat=TOPIC, ts=29)
        self._msg(6, "tail", ts=32)
        plan = ml.prepare_repair_fold(ROOM)
        self.assertIn("2", [x["source_id"] for x in plan["sources"]])
        self.assertIn("3:delete", [x["source_id"] for x in plan["sources"]])
        self._edit(2, "edited elsewhere", chat=TOPIC, ts=33)
        result = ml.apply_repair_fold(ROOM, plan["selection"], "Obsolete", model="aux", prompt_sha256="b"*64)
        self.assertEqual(result["reason"], "state_changed")
        fresh = ml.prepare_repair_fold(ROOM)
        self.assertNotEqual(fresh["selection"], plan["selection"])
        self.assertNotIn("2", [x["source_id"] for x in fresh["sources"]])
        self.assertFalse(list(ml.COMPACTS_DIR.glob("*/*.md")))


class EmergencyCompaction(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(fe, "STORE", self.tmp / "epochs"))
        self.enterContext(mock.patch.object(gc, "GROUPS_DIR", self.tmp / "groups"))
        self.enterContext(mock.patch.object(er, "BASE", self.tmp))
        self.enterContext(mock.patch.object(er.addressed_replies, "BASE", self.tmp))
        self.enterContext(mock.patch.dict(os.environ, {er.LEVER: "1", fe.MAX_CHARS_ENV: "0"}))
        self.enterContext(mock.patch.object(fe, "room_enabled", return_value=True))
        self.enterContext(mock.patch.object(
            tr, "read_scope", return_value=tr.ReadScope(True, None, None, ROOM)))
        self.addCleanup(fe.reset)
        for mid in range(1, 30):
            self._msg(mid, "row %d " % mid + "x"*600)
        probe = dict(chat=ROOM, selection=selection())
        chars = er._selection(probe)["capacity"]["chars"]
        os.environ[fe.MAX_CHARS_ENV] = str(chars - 200)
        self.selected = er._selection(probe)
        with self.assertRaises(fe.EpochUnavailable) as refusal:
            fe.require_servable(self.selected)
        er.park(ROOM, trigger(29), refusal.exception.selection, str(refusal.exception))
        self.req, = er.pending()

    @staticmethod
    def recap(*args):
        return dict(text="A short attributed summary.", model="aux",
                    prompt_sha256="a"*64, output_sha256="b"*64)

    def test_emergency_hot_fold_preserves_originals_and_latest_source(self):
        frozen = [r["line"] for r in self.selected["rows"]]
        raw = {p: p.read_bytes() for p in ml.EVENTS_DIR.glob("*.jsonl")}
        with mock.patch.object(er, "_recap", side_effect=self.recap) as recap:
            self.assertEqual(er.repair_step(self.req)["state"], "progress")
            self.assertEqual(er.repair_step(self.req)["state"], "ready")
            recap.assert_called_once()
        after = er._selection(self.req)
        fe.require_servable(after)
        self.assertLess(after["capacity"]["chars"], self.selected["capacity"]["chars"])
        self.assertIn("row 29 ", after["rows"][-1]["line"])
        self.assertEqual([r["line"] for r in self.selected["rows"]], frozen)
        for path, data in raw.items():
            self.assertTrue(path.read_bytes().startswith(data))
        self.assertEqual([r["id"] for r in er.pending()], [self.req["id"]])
        self.assertEqual([(row["event"], row["id"]) for row in er._rows()],
                         [("parked", self.req["id"]), ("batch", self.req["id"])])

    def test_unlimited_or_incomplete_tape_does_not_call_helper(self):
        with mock.patch.object(er, "_recap", side_effect=AssertionError("no helper")) as recap:
            with mock.patch.dict(os.environ, {fe.MAX_CHARS_ENV: "0"}):
                self.assertEqual(er.repair_step(self.req)["state"], "ready")
            with mock.patch.object(er, "_selection", return_value=dict(self.selected, complete=False)):
                result = er.repair_step(self.req)
            self.assertEqual((result["state"], result["reason"]), ("blocked", "incomplete_source"))
            recap.assert_not_called()

    def test_edit_during_recap_cannot_publish_stale_hot_plan(self):
        def revise(*args):
            self._edit(1, "Revised during the helper call")
            return self.recap()

        with mock.patch.object(er, "_recap", side_effect=revise) as call:
            self.assertEqual(er.repair_step(self.req)["reason"], "state_changed")
            call.assert_called_once()
        self.assertFalse(list(ml.COMPACTS_DIR.glob("*/*.md")))
        self.assertEqual([r["id"] for r in er.pending()], [self.req["id"]])
