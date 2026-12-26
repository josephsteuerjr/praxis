"""Admission under archive growth, revision churn and retained triggers."""
import asyncio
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
        self.enterContext(mock.patch.dict(os.environ, {er.LEVER: "1"}))
        self.enterContext(mock.patch.object(er.addressed_replies, "BASE", self.f.base))
        self.scope = self.enterContext(mock.patch.object(
            routes, "read_scope", return_value=routes.ReadScope(True, None, None, fixture.ROOM)))
        return self.sources((10, 20) * 55)

    def park_overflow(self, selected):
        os.environ[fe.MAX_CHARS_ENV] = str(selected["capacity"]["chars"] - 200)
        with self.assertRaises(fe.EpochUnavailable) as refusal:
            fe.require_servable(self.prepare())
        rid = er.park(fixture.ROOM, queue.trigger(110), refusal.exception.selection,
                      str(refusal.exception))
        request, = er.pending()
        self.assertEqual(request["id"], rid)
        return request

    async def worker_tick(self):
        with mock.patch.object(runner, "_EPOCH_REPAIR_TASK", None), \
             mock.patch.object(runner, "_passing", set()), \
             mock.patch.object(runner, "_group_wakes", {}), \
             mock.patch.object(runner, "_group_wakes_waiting", {}):
            await runner._epoch_repair_once()
            task = runner._EPOCH_REPAIR_TASK
            if task is not None:
                await task
            return task

    @staticmethod
    def reply(*args, **kwargs):
        return llm.LLMResponse(text="Small factual technical recap", model="test-helper")

    def test_admitted_tape_does_not_start_idle_helper_or_change_archive(self):
        original = self.full()
        cap = original["capacity"]["chars"] * 11 // 10
        os.environ[fe.MAX_CHARS_ENV] = str(cap)
        raw = gc.archive_path(fixture.ROOM).read_bytes()
        route = mock.Mock(peer_id=fixture.ROOM, topic_id=None)
        with mock.patch.object(runner, "_route_from_state", return_value=route), \
             mock.patch.object(runner.agent, "_summary_context_budget", return_value=7000), \
             mock.patch.object(llm, "chat", side_effect=self.reply) as call:
            self.assertTrue(er.enabled())
            for _ in range(2):
                frozen = {}
                text, _ = runner._group_context_frozen(fixture.ROOM, {}, epoch_sink=frozen)
                self.assertIn("exact source 1 ", text)
                self.assertIn("exact source 110 ", text)
                self.assertTrue(frozen["capacity"]["within"])
                self.assertGreater(5 * frozen["capacity"]["chars"], 4 * cap)
            self.assertIsNone(asyncio.run(self.worker_tick()))
            call.assert_not_called()
        self.assertEqual(gc.archive_path(fixture.ROOM).read_bytes(), raw)
        self.assertEqual(ar.receipts(fixture.ROOM), [])
        self.assertEqual(er.pending(), [])

    def test_provider_error_defers_retained_request_without_idle_retry(self):
        request = self.park_overflow(self.full())
        with mock.patch.object(llm, "chat", side_effect=RuntimeError("busy")) as call:
            self.assertIsNotNone(asyncio.run(self.worker_tick()))
            row = er._rows()[-1]
            self.assertEqual((row["event"], row["id"], row["consecutive_errors"]),
                             ("retry", request["id"], 1))
            self.assertIsNone(asyncio.run(self.worker_tick()))
            call.assert_called_once()
        self.assertEqual([r["id"] for r in er.pending(now=row["retry_at"])], [request["id"]])
        self.assertEqual(ar.receipts(fixture.ROOM), [])

    def test_flood_during_recap_has_no_gap_and_latest_bytes_are_preserved(self):
        request = self.park_overflow(self.full())
        raw = gc.archive_path(fixture.ROOM).read_bytes()

        def grow(*args, **kwargs):
            for i in range(111, 151):
                self.f.add(i, "fresh #"+str(i), topic=10, reply=99)
            updated = self.prepare()
            self.assertEqual(updated["n"], request["selection"]["n"])
            self.assertFalse(updated["capacity"]["within"])
            return self.reply()

        with mock.patch.object(llm, "chat", side_effect=grow) as call:
            self.assertEqual(er.repair_step(request)["state"], "progress")
            call.assert_called_once()
        after = self.prepare()
        self.assertTrue(after["complete"])
        fe.require_servable(after)
        self.assertEqual(len(after["residuals"]), 150)
        self.assertTrue(gc.archive_path(fixture.ROOM).read_bytes().startswith(raw))
        for i in range(111, 151):
            self.assertEqual(self.f.text(after).count("fresh #" + str(i)), 1)

    def test_disabled_and_changed_scope_do_not_call_helper(self):
        request = self.park_overflow(self.full())
        with mock.patch.object(llm, "chat", side_effect=AssertionError("not allowed")) as call:
            with mock.patch.dict(os.environ, {er.LEVER: "0"}):
                self.assertIsNone(asyncio.run(self.worker_tick()))
            self.scope.return_value = routes.ReadScope(False, None, None, fixture.ROOM)
            result = er.repair_step(request)
            self.assertEqual(result["state"], "retry")
            self.assertEqual(result["reason"], "archive_scope_or_state_changed")
            call.assert_not_called()
        self.assertEqual(ar.receipts(fixture.ROOM), [])

    def test_privilege_revocation_during_call_discards_recap(self):
        request = self.park_overflow(self.full())

        def revoke(*args, **kwargs):
            os.environ[er.LEVER] = "0"
            return self.reply()

        with mock.patch.object(llm, "chat", side_effect=revoke) as call:
            self.assertEqual(er.repair_step(request)["reason"], "archive_changed")
            call.assert_called_once()
        self.assertEqual(er._rows()[-1]["event"], "proof_retry")
        self.assertEqual(ar.receipts(fixture.ROOM), [])

    def test_new_capacity_admits_tape_during_recap_without_publishing_it(self):
        original = self.full()
        request = self.park_overflow(original)

        def raise_cap(*args, **kwargs):
            size = original["capacity"]["chars"]
            os.environ[fe.MAX_CHARS_ENV] = str(size * 11 // 10)
            return self.reply()

        with mock.patch.object(llm, "chat", side_effect=raise_cap) as call:
            self.assertEqual(er.repair_step(request)["reason"], "archive_changed")
            self.assertEqual(er.repair_step(request)["state"], "ready")
            call.assert_called_once()
        self.assertEqual(ar.receipts(fixture.ROOM), [])

    def test_overflow_prefers_exact_archive_without_blocking_hot_writer(self):
        request = self.park_overflow(self.full())
        raw = gc.archive_path(fixture.ROOM).read_bytes()
        with mock.patch.object(ml, "prepare_repair_fold", side_effect=AssertionError("place lock")), \
                mock.patch.object(llm, "chat", side_effect=self.reply) as call:
            self.assertEqual(er.repair_step(request)["state"], "progress")
            self.assertEqual(er.repair_step(request)["state"], "ready")
            call.assert_called_once()
        after = self.prepare()
        self.assertEqual(gc.archive_path(fixture.ROOM).read_bytes(), raw)
        self.assertIn("exact source 110", self.f.text(after))
        self.assertEqual(len(after["residuals"]), 110)
        self.assertTrue(after["complete"])
        self.assertEqual([r["id"] for r in er.pending()], [request["id"]])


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
