"""Admission under archive growth, revision churn and retained triggers."""
import os
import unittest
from unittest import mock

import archive_repair as ar
import epoch_repair as er
import frame_epoch as fe
import group_context as gc
import llm
import memory_life as ml
import memory_provenance as mp
import mtproto_runner as runner
import telegram_routes as routes
import test_archive_repair_2710 as archive
import test_epoch_repair_2710 as queue
import test_epoch_tape_2010 as fixture


class Pressure(unittest.TestCase):
    setUp = archive.ArchiveRepair.setUp
    sources = archive.ArchiveRepair.sources
    prepare = archive.ArchiveRepair.prepare

    def full(self):
        self.enterContext(mock.patch.dict(os.environ, {er.LEVER: "1", er._EARLY: "1", er.EARLY_REPAIR: "1"}))
        self.enterContext(mock.patch.object(er, "_HINTS", {}))
        self.enterContext(mock.patch.object(er, "_COOLDOWN", {}))
        self.scope = self.enterContext(mock.patch.object(
            routes, "read_scope", return_value=routes.ReadScope(True, None, None, fixture.ROOM)))
        original = self.sources((10, 20) * 55)
        # Leave enough space for 40 additional edition rows while keeping
        # the initial tape above the 80% early-repair threshold.
        os.environ[fe.MAX_CHARS_ENV] = str(original["capacity"]["chars"] * 6 // 5)
        return self.prepare()

    @staticmethod
    def reply(*args, **kwargs):
        return llm.LLMResponse(text="Small factual technical recap", model="test-helper")

    def test_many_wakes_only_one_hint_and_no_early_voice_or_source_loss(self):
        original = self.full()
        raw = gc.archive_path(fixture.ROOM).read_bytes()
        with mock.patch.object(llm, "chat", side_effect=self.reply) as call:
            for _ in range(500):
                er.offer_archive_check(fixture.ROOM, original)
            call.assert_not_called()
            hint = er.next_archive_check()
            self.assertIsNone(er.next_archive_check())
            self.assertEqual(er.check_archive(hint)["state"], "progress")
            self.assertIsNone(er.check_archive(hint))
            call.assert_called_once()
        after = self.prepare()
        self.assertEqual(gc.archive_path(fixture.ROOM).read_bytes(), raw)
        self.assertIn("exact source 110", self.f.text(after))
        self.assertLess(after["capacity"]["chars"], original["capacity"]["chars"])
        self.assertEqual(len(after["residuals"]), 110)
        self.assertTrue(after["complete"])
        self.assertEqual(er.pending(), [])

    def test_provider_error_cooled_without_replaying_hint(self):
        original = self.full()
        er.offer_archive_check(fixture.ROOM, original)
        hint = er.next_archive_check()
        er.offer_archive_check(fixture.ROOM, original)
        with mock.patch.object(llm, "chat", side_effect=RuntimeError("busy")):
            with self.assertRaisesRegex(RuntimeError, "busy"):
                er.check_archive(hint)
        er.offer_archive_check(fixture.ROOM, original)
        self.assertIsNone(er.next_archive_check())
        self.assertEqual(er.pending(), [])

    def test_flood_during_recap_has_no_gap_and_latest_bytes_are_preserved(self):
        original = self.full()
        er.offer_archive_check(fixture.ROOM, original)

        hint = er.next_archive_check()
        self.assertIsNotNone(er._saved_archive(hint))
        def grow(*args, **kwargs):
            for i in range(111, 151):
                self.f.add(i, "fresh #"+str(i), topic=10, reply=99)
            updated = self.prepare()
            self.assertIsNotNone(er._saved_archive(hint), (updated["n"], updated["capacity"], hint))
            return self.reply()
        with mock.patch.object(llm, "chat", side_effect=grow):
            self.assertEqual(er.check_archive(hint)["state"], "progress")
        after = self.prepare()
        self.assertTrue(after["complete"])
        self.assertEqual(len(after["residuals"]), 150)
        for i in range(111, 151):
            self.assertEqual(self.f.text(after).count("fresh #" + str(i)), 1)

    def test_disabled_no_pressure_changed_scope_incomplete_and_unlimited(self):
        selected = self.full()
        for cap in (0, selected["capacity"]["chars"] * 2):
            er.offer_archive_check(fixture.ROOM, dict(selected, capacity=dict(selected["capacity"], cap=cap)))
        er.offer_archive_check(fixture.ROOM, dict(selected, complete=False))
        with mock.patch.dict(os.environ, {er._EARLY: "0"}):
            er.offer_archive_check(fixture.ROOM, selected)
        with mock.patch.dict(os.environ, {er.EARLY_REPAIR: "0"}):
            er.offer_archive_check(fixture.ROOM, selected)
        self.assertIsNone(er.next_archive_check())
        er.offer_archive_check(fixture.ROOM, selected)
        hint = er.next_archive_check()
        with mock.patch.object(llm, "chat", side_effect=AssertionError("not allowed")):
            with mock.patch.dict(os.environ, {er.LEVER: "0"}):
                self.assertIsNone(er.check_archive(hint))
            self.scope.return_value = routes.ReadScope(False, None, None, fixture.ROOM)
            self.assertIsNone(er.check_archive(hint))

    def test_privilege_revocation_during_call_discards_recap(self):
        original = self.full()
        er.offer_archive_check(fixture.ROOM, original)
        def revoke(*args, **kwargs):
            os.environ[er.LEVER] = "0"
            return self.reply()
        with mock.patch.object(llm, "chat", side_effect=revoke):
            self.assertIsNone(er.check_archive(er.next_archive_check()))
        self.assertEqual(ar.receipts(fixture.ROOM), [])

    def test_overflow_prefers_exact_archive_without_blocking_hot_writer(self):
        selected = self.full()
        os.environ[fe.MAX_CHARS_ENV] = str(selected["capacity"]["chars"] - 200)
        request = dict(id="r", chat=fixture.ROOM, selection=dict(scope=selected["scope"]))
        with mock.patch.object(ml, "prepare_repair_fold", side_effect=AssertionError("place lock")), \
                mock.patch.object(llm, "chat", side_effect=self.reply):
            self.assertEqual(er.repair_step(request)["state"], "progress")
            self.assertEqual(er.repair_step(request)["state"], "ready")
        self.assertIn("exact source 110", self.f.text(self.prepare()))


class Churn(unittest.TestCase):
    setUp = queue.DurableQueue.setUp
    park = queue.DurableQueue.park

    def test_retry_avoids_older_blocked_and_preserves_new_arrivals(self):
        self.park(1)
        old, = er.pending()
        er.note("blocked", request=old, reason="source_gap")
        self.park(2)
        q, = er.pending()
        self.park(3)
        er._defer_proof(q)
        self.assertEqual([r["wake"]["mid"] for r in er.pending()], [3])
        self.assertEqual([r["wake"]["mid"] for r in er.pending(now=float("inf"))], [2, 3])
        self.assertEqual(er.availability_status()["blocked"], 1)
        er.defer_error(q, "provider_error")
        self.assertEqual(er._rows()[-1]["consecutive_errors"], 1)
        self.assertEqual([r["wake"]["mid"] for r in er.pending(now=float("inf"))], [2, 3])
        self.assertEqual(er.availability_status()["blocked"], 1)

    def test_only_transient_publication_drift_gets_backoff(self):
        self.park()
        q, = er.pending()
        with mock.patch.object(er, "_selection", return_value=queue.selection()), \
             mock.patch.object(er, "_candidate_places", return_value=[queue.ROOM]), \
             mock.patch.object(ml, "prepare_repair_fold", return_value=dict(
                 ok=True, kind="hot", selection="a"*64, sources=[{}])), \
             mock.patch.object(er, "_recap", return_value=dict(
                 text="test", model="aux", prompt_sha256="b"*64, output_sha256="c"*64)), \
             mock.patch.object(ml, "apply_repair_fold") as apply:
            apply.return_value = dict(ok=False, reason="compact_evidence_unavailable")
            self.assertEqual(er.repair_step(q)["state"], "blocked")
            apply.return_value["proof_changed"] = True
            for delay in (30, 60, 120, 240, 300, 300):
                self.assertEqual(er.repair_step(q)["state"], "retry")
                row = er._rows()[-1]
                self.assertAlmostEqual(row["retry_at"] - row["at"], delay, delta=1)
                self.assertEqual(er.pending(), [])
                self.assertEqual(len(er.pending(now=row["retry_at"])), 1)

    def test_publication_drift_distinct_from_corrupt_data(self):
        with mock.patch.object(mp, "publication_evidence_stamp", side_effect=[(), ("changed",)]):
            with self.assertRaises(mp.PublicationEvidenceChanged):
                mp.publication_evidence_index(self.base)


@unittest.skipUnless(hasattr(runner, '_epoch_repair_once'),
                     "MTProto two-slot replay worker; desktop PendingInputs is covered in t_group_recovery_wave4")
class Worker(unittest.IsolatedAsyncioTestCase):
    async def test_no_second_worker_or_rebuild_for_armed_id(self):
        self.enterContext(mock.patch.object(runner, "_EPOCH_REPAIR_TASK", None))
        self.enterContext(mock.patch.object(runner, "_passing", set()))
        current = mock.Mock(epoch_repair_ids=("q",))
        with mock.patch.object(runner, "_group_wakes", {"test": current}), \
             mock.patch.object(er, "enabled", return_value=True), \
             mock.patch.object(er, "pending", return_value=[dict(id="q", chat="test")]), \
             mock.patch.object(er, "repair_step", side_effect=AssertionError("duplicate")) as repair:
            await runner._epoch_repair_once()
            await runner._EPOCH_REPAIR_TASK
            repair.assert_not_called()
            with mock.patch.object(runner, "_group_wakes", {}), \
                 mock.patch.object(runner, "_group_wakes_waiting", {"test": current}):
                await runner._epoch_repair_once()
                await runner._EPOCH_REPAIR_TASK
                repair.assert_not_called()

    async def test_opposite_authorities_and_media_do_not_share_adoption(self):
        from dataclasses import replace
        from types import SimpleNamespace
        self.enterContext(mock.patch.object(runner, "_EPOCH_REPAIR_TASK", None))
        for key in ("_group_wakes", "_group_wakes_waiting", "_meta"):
            self.enterContext(mock.patch.object(runner, key, {}))
        self.enterContext(mock.patch.object(runner, "_passing", set()))
        def row(mid, sender):
            return dict(id=str(mid), chat=queue.ROOM, wake=dict(queue.trigger(mid), sender_id=sender))
        own, foreign = row(10, 55), row(11, 77)
        refs = tuple(SimpleNamespace(path="f", message_id=i, sha256="test") for i in (10, 11))

        def rebuild(chat, **wake):
            mid = wake["mid"]
            return replace(queue._wake(mid=mid, ts=mid), owner=wake["is_owner"], media_snapshot=refs)
        def install(chat, wake):
            (runner._group_wakes if wake.owner else runner._group_wakes_waiting)[chat] = wake
            return True

        with mock.patch.object(runner, "OWNER_ID", 55), \
             mock.patch.object(er, "enabled", return_value=True), \
             mock.patch.object(er, "pending", return_value=[own, foreign]), \
             mock.patch.object(er, "repair_step", return_value={"state":"ready"}) as run, \
             mock.patch.object(runner, "_group_trigger_snapshot", side_effect=rebuild), \
             mock.patch.object(runner, "_install_group_wake", side_effect=install), \
             mock.patch.object(runner, "_persist_group_wake_state_offloop", new_callable=mock.AsyncMock), \
             mock.patch.object(runner, "_room_policy_for_state", return_value={}), \
             mock.patch.object(runner, "_arm"):
            for _ in range(3):
                await runner._epoch_repair_once()
                await runner._EPOCH_REPAIR_TASK
            self.assertEqual(run.call_count, 2)
            for reg, mid in [(runner._group_wakes, 10), (runner._group_wakes_waiting, 11)]:
                self.assertEqual(reg[queue.ROOM].epoch_repair_ids, (str(mid),))
                self.assertEqual([x.message_id for x in reg[queue.ROOM].media_snapshot], [mid])
