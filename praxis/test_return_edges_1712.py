"""Second review. Failures must straddle real writes, dispatch and acknowledgement."""
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import agent
import forge
import forge_review
import run_context
from core import events
import work_bridge
import work_lifecycle as work
import work_receipts as receipts
import work_return as ret
import test_work_lifecycle_1612 as turns
import test_work_receipts_1612 as fx
from test_work_receipts_1612 import ROOT, WORKER, CHILD, RID, CRITICS, change, save


def read(path):
    return json.loads(path.read_bytes())


def saved_linked_model(h, ctx, use, seed):
    """The generic resume fixture omits the Forge metadata written by agent._model_call."""
    from test_agent_resume_runtime import AgentResumeRuntimeTests
    store = h.manager.store_result
    keys = list(agent._model_wake_keys())
    assert keys and keys == h.row()["claim"]["wakes"]

    def with_publications(*args, **kw):
        if kw.get("event_kind") == "model_input":
            kw["metadata"] = {"wake_keys_v1": keys}
        return store(*args, **kw)

    with patch.object(h.manager, "store_result", with_publications):
        AgentResumeRuntimeTests._model(h, ctx, blocks=[use], stop_reason="tool_use",
                                       text="", messages=[dict(role="user", content=seed)])


class Edges(unittest.TestCase):
    def setUp(self):
        h = self.h = turns.Work("test_actual_worker_event_and_repair_return_once")
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.start()
        h.root, h.child = h.tasks / ROOT, h.tasks / CHILD
        h.review = h.root / "reviews" / RID
        self.unit = h.root / "agents" / WORKER

    def test_f1_stale_after_running_capture_cannot_settle(self):
        h = self.h
        h.emit(h.worker())
        h.wait()
        def voice(*args, **kw):
            h.voice(*args, **kw)
            self.assertEqual("running", ret.capture(h.base, ROOT, h.manager, h.voices[-1]))
            self.assertTrue(h.row()["claim"]["proof"])
            (self.unit / "result.json").unlink()
            return ""
        with patch.object(agent, "_voice", voice):
            h.pump()
        self.assertEqual("uncertain", h.row()["phase"])
        self.assertTrue(h.row()["claim"])
        self.assertTrue(events.undelivered(ret.KINDS))
        self.assertFalse(any(x.get("settled") for x in h.row()["results"].values()))

    def _stale_poll(self):
        h = self.h
        h.worker()
        h.wait()
        h.manager.create(h.ctx, "fixture")
        h.manager.transition(h.ctx.run_id, "running")
        args = dict(action="poll", task_id=ROOT, agent_id=WORKER)
        with turns.bound(
                h.ctx, "coding_agent", args, "poll"):
            text = agent.tool_coding_agent(**args)
        self.assertIn("linked-result:", text)
        h.input(h.ctx.run_id, [dict(role="tool", tool_call_id="poll", content=text)])
        (self.unit / "checkpoint.json").unlink()
        return h

    def test_f1_inline_status_changed_before_sync(self):
        h = self._stale_poll()
        ret.sync_polls(h.base, ROOT, h.manager)
        self.assertEqual("uncertain", h.row()["phase"])
        self.assertFalse(any(v.get("settled") for v in h.row()["results"].values()))

    def test_f1_inline_status_changed_before_reserve(self):
        h = self._stale_poll()
        self.assertIsNone(h.reserve())
        self.assertEqual("uncertain", h.row()["phase"])
        self.assertFalse(any(v.get("settled") for v in h.row()["results"].values()))

    def test_f2_real_emitter_same_second_different_generation(self):
        h = self.h
        h.worker()
        original = read(self.unit / "result.json")
        req = read(self.unit / "request.json")
        forge.emit_unit_event(ROOT, WORKER, original, req)
        old, = events.forge_publications(set())
        self.assertTrue(receipts.resolve(h.base, old)["verified"])
        digest = change(self.unit / "result.json", generation="b"*32, result="new")
        change(self.unit / "checkpoint.json", generation="b"*32, result_sha256=digest)
        forge.emit_unit_event(ROOT, WORKER, read(self.unit / "result.json"), req)
        _, new = events.forge_publications(set())
        self.assertFalse(receipts.resolve(h.base, old)["verified"])
        self.assertEqual(digest, new["payload"]["result_sha256"])
        self.assertEqual("b"*32, new["payload"]["generation"])
        self.assertTrue(receipts.resolve(h.base, new)["verified"])
        for attr in ("generation", "result_sha256"):
            self.assertFalse(receipts.resolve(h.base, dict(new, payload={
                k:v for k,v in new["payload"].items() if k != attr}))["verified"])

    def _pending_send(self):
        from test_agent_resume_runtime import AgentResumeRuntimeTests
        h = self.h
        h.emit(h.worker())
        h.wait()

        class Interrupted(BaseException):
            pass

        def crash(seed, *args, **kw):
            ctx = run_context.current_run()
            self.assertIn(ret.MARK, seed)
            use = dict(type="tool_use", id="saved-call", name="send_message",
                       input=dict(text="test", to="42"))
            saved_linked_model(h, ctx, use, seed)
            raise Interrupted

        with patch.object(agent, "_voice", crash), self.assertRaises(Interrupted):
            h.pump()
        rid = h.row()["claim"]["run_id"]
        h.manager.recover(run_ids=[rid])
        self.assertEqual("paused", h.manager.manifest(rid)["status"])
        self.assertFalse(h.manager.outstanding_tools(rid))
        self.enterContext(patch.object(agent, "guard_outbound_reply",
                          side_effect=AgentResumeRuntimeTests._guard_passthrough))
        # Keep the durable model_input/model_output pair. Only replace the provider.
        self.enterContext(patch.object(agent.llm, "chat", return_value=agent.llm.LLMResponse(
            blocks=[dict(type="text", text="ok")], stop_reason="end_turn")))
        send = Mock(return_value="local-only")
        self.enterContext(patch.dict(agent.TOOL_IMPL, send_message=send))
        return rid, send

    def test_r1_saved_call_waits_for_enabled_restart(self):
        h = self.h
        rid, send = self._pending_send()
        with patch.dict(os.environ, PRAXIS_LINKED_WORK="off"):
            agent.resume_durable_runs(limit=1)
            report = agent.resume_durable_run(rid)
            send.assert_not_called()
            self.assertFalse(report["lease_acquired"])
            self.assertEqual("paused", h.manager.manifest(rid)["status"])
            self.assertFalse(any(e["kind"] == "tool_started" for e in h.manager.iter_events(rid)))
        agent.resume_durable_runs(limit=1)
        agent.resume_durable_runs(limit=1)
        send.assert_called_once()
        self.assertEqual("done", h.manager.manifest(rid)["status"])

    def test_missing_saved_final_output_never_replays_the_completed_send(self):
        rid, send = self._pending_send()
        with patch.object(agent, "_model_call", return_value=SimpleNamespace(
                blocks=[], text="", stop_reason="end_turn")):
            for _ in range(2):
                report = agent.resume_durable_run(rid)
                self.assertEqual("failed", report["status"])
                self.assertEqual("paused", self.h.manager.manifest(rid)["status"])
        send.assert_called_once()

    def test_r1_saved_call_rechecks_source_before_lease(self):
        rid, send = self._pending_send()
        (self.unit / "result.json").unlink()
        report = agent.resume_durable_run(rid)
        send.assert_not_called()
        self.assertFalse(report["lease_acquired"])

    def test_r2_cancelled_condition_does_not_release_held_result(self):
        h = self.h
        first = h.worker()
        target = json.loads(h.wait())["target"]
        other = "agent-55667788"
        second = h.worker(other)
        h.wait(other, "second")
        h.choice("defer", resume_on=target)
        h.emit(second)
        with patch.object(ret, "repair"):
            h.pump()
        self.assertTrue(next(iter(h.row()["results"].values()))["paused"])
        sha = change(self.unit / "result.json", status="stopped")
        change(self.unit / "checkpoint.json", result_sha256=sha)
        first["payload"].update(forge_status="stopped", status="cancelled", result_sha256=sha,
                                causality={"cancelled_by": "praxis"})
        self.assertTrue(receipts.resolve(h.base, first)["quiet"])
        h.emit(first)
        h.pump()
        h.pump()
        self.assertFalse(h.voices)
        self.assertEqual("deferred", h.row()["phase"])
        self.assertEqual(target, h.row()["resume_on"])
        self.assertEqual("cancelled", work.last_decision(h.row())["condition"])
        self.assertIn("Пауза сохранена", work_bridge.agenda(h.base, h.owner))
        h.choice("resume", call="resume")
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        for item in h.row()["results"].values():
            self.assertEqual(item["fact"]["target"] != target, bool(item["shown"]))

    def test_r3_real_inline_publication_stays_quiet(self):
        h = self.h
        event = h.worker()
        sha = change(self.unit / "result.json", reported_inline=True)
        change(self.unit / "checkpoint.json", result_sha256=sha)
        event["payload"].update(result_sha256=sha, reported_inline=True)
        h.wait()
        h.emit(event)
        h.pump()
        self.assertFalse(h.voices)
        self.assertTrue(next(iter(h.row()["results"].values()))["quiet"])
        self.assertFalse(events.undelivered(ret.KINDS))

    def test_r4_gap_keeps_exact_published_findings_without_ordinal(self):
        h = self.h
        self._aggregate("stopped")
        change(h.review / "record.json", previous_review_id="review-aaaaaaaaaaaaaaaa")
        out = self._review_lines("override")
        self.assertIn("Порядок редакций не подтверждён", out)
        self.assertIn("Есть замечания.", out)
        self.assertIn("с отступлением", out)
        self.assertNotIn("первой версии", out)
        marker, = (h.review / "completion-events").glob("*.json")
        marker.unlink()
        self.assertNotIn("Есть замечания.", self._review_lines("override"))

    def test_r3_journal_cancellation_alone_cannot_suppress_reservation(self):
        h = self.h
        event = h.worker()
        h.wait()
        ret.repair(h.base, ROOT)
        self.assertTrue(h.reserve())
        event["payload"]["causality"] = {"cancelled_by":"praxis"}
        h.emit(event)
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        self.assertIsNone(h.row()["claim"])
        self.assertFalse(next(iter(h.row()["results"].values()))["quiet"])
        self.assertFalse(events.undelivered(ret.KINDS))

    def test_f3_inline_repair_without_publication_stays_quiet(self):
        h = self.h
        h.worker()
        sha = change(self.unit / "result.json", reported_inline=True)
        change(self.unit / "checkpoint.json", result_sha256=sha)
        h.wait()
        h.pump()
        self.assertFalse(h.voices)
        self.assertTrue(next(iter(h.row()["results"].values()))["muted"])

    def test_r3_journal_inline_alone_cannot_suppress_wait(self):
        h = self.h
        event = h.worker()
        h.wait()
        event["payload"]["reported_inline"] = True
        h.emit(event)
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        self.assertFalse(next(iter(h.row()["results"].values()))["quiet"])
        self.assertFalse(events.undelivered(ret.KINDS))

    def test_f4_stamped_unprojected_work_stays_owned_on_rollback(self):
        h = self.h
        h.emit(h.worker())
        with patch.dict(os.environ, PRAXIS_LINKED_WORK="off"), patch.object(work, "roots", return_value=[]):
            self.assertEqual([],ret.ordinary_page(h.base,set()))
        self.assertTrue(events.undelivered(ret.KINDS))

    def test_f5_explicit_narration_uses_ordinary_routing(self):
        h = self.h
        h.record()
        claim = h.reserve()
        seen = []
        def voice(*args, **kw):
            with patch.object(forge,"task_origin",return_value="") as origin, patch.dict(
                    os.environ, PRAXIS_NARRATION="1"), patch.object(agent, "_TELETHON", {}):
                agent.tool_narrate("Сверяю результат", ROOT)
                seen.append(origin.called)
            return h.voice(*args, **kw)
        with patch.object(agent, "_voice", voice):
            h.pump()
        self.assertEqual([claim["run_id"]], h.voices)
        self.assertEqual([True], seen)

    def test_f6_bad_tests_do_not_block_backfill(self):
        h = self.h
        event = h.worker()
        for bad in ([1], {"passed":"3"}, {"failed":{}}, {"failed":-1}):
            h.emit(dict(event, payload=dict(event["payload"],tests=bad)))
        self.assertNotIn(event["dedup_key"], events.known_keys(include_delivered=True))
        h.emit(event)
        normal, = events.undelivered(ret.KINDS)
        self.assertNotIn("tests", normal["payload"])
        self.assertEqual(5,len(events.JOURNAL.read_text().splitlines()))

    def _aggregate(self, status):
        h = self.h
        fx.ReceiptTest.review_event(h)
        h.marker.unlink()
        change(h.child / "task.json", status="done")
        unit = h.child/"agents"/CRITICS[1]
        if status in ("lost","unknown"):
            (unit / "result.json").unlink()
            if status=="unknown":
                save(unit / "stop.json", dict(state="unresolved"))
            else:
                change(unit / "request.json", supervisor_pid=99999999, supervisor_started_at="T0")
        else:
            save(unit / "result.json", dict(status=status))
        record = read(h.review/"record.json")
        subject = read(h.review/"subject.json")
        # Use the real producer for the critic rows, verdict, digest, journal and marker.
        # The synthetic fixture has no checkout and cannot grant merge eligibility.
        def observe(*_):
            return forge_review._critic_outcome(record, subject)[0]
        with patch.object(forge_review,"status",side_effect=observe):
            if status == "unknown":
                self.assertEqual(0, forge_review.tick())
                self.assertEqual([], events.forge_publications(set()))
                # Reproduce an already issued pre-Outcome marker using the
                # unchanged ordinary producer. Do not remove it on refinement.
                with patch.object(forge, "get", return_value={"id": ROOT}):
                    self.assertEqual(1, forge_review.tick())
            else:
                self.assertEqual(1,forge_review.tick())
        msg, = events.forge_publications(set())
        self.assertEqual(msg["payload"]["verdict"],"findings")
        return msg, unit

    def test_review_lost_critic_completes_named_wait_once(self):
        h = self.h
        msg, unit = self._aggregate("lost")
        args = dict(kind="wake",goal="проверить",after_forge_task=CHILD,after_forge_agent=CRITICS[0])
        with turns.bound(h.ctx,"remind_self",args,"review"):
            self.assertIn("target",agent.tool_remind_self(**args))
        found = receipts.resolve(h.base,msg)
        self.assertTrue(found["verified"],found)
        self.assertEqual(found["key"],receipts.recover(h.base,CHILD,CRITICS[1])["key"])
        h.pump()
        h.pump()
        self.assertEqual(1,len(h.voices))
        self.assertFalse(events.undelivered(ret.KINDS))
        save(unit/"result.json",dict(status="error"))
        self.assertFalse(receipts.resolve(h.base,msg)["verified"])

    def test_review_unknown_needs_matching_publication(self):
        h = self.h
        msg, _ = self._aggregate("unknown")
        found = receipts.resolve(h.base,msg)
        self.assertFalse(found["verified"] or found["terminal"], found)
        self.assertEqual("critic_not_terminal", found["reason"])
        for path in (h.review / "completion-events").glob("*.json"):
            path.unlink()
        self.assertFalse(receipts.review_status(h.base,ROOT,RID)["verified"])

    def test_review_stalled_with_no_finished_field(self):
        msg, _ = self._aggregate("stalled")
        self.assertTrue(receipts.resolve(self.h.base,msg)["verified"])

    def _review_lines(self, decision):
        h = self.h
        record = read(h.review/"record.json")
        save(h.review/"author-disposition.json",
             dict(decision=decision,subject_sha256=record["subject_sha256"]))
        return work_bridge.agenda(h.base,h.owner).split(chr(10)+"{")[0]

    def test_f7_published_findings_visible_without_card_projection(self):
        self._aggregate("stopped")
        out = self._review_lines("override")
        self.assertIn("Есть замечания.",out)
        self.assertIn("с отступлением",out)
        self.assertIn("Решение о продолжении не записано.",out)

    def test_f7_reject_without_marker_does_not_finish_review(self):
        h = self.h
        fx.ReceiptTest.review_event(h)
        change(h.child / "task.json", status="active")
        h.marker.unlink()
        out = self._review_lines("reject")
        self.assertIn("Версия отклонена",out)
        self.assertNotIn("версии завершено",out)
        self.assertIn("не подтвержден",out.lower().replace("ё","е"))

    def test_f7_override_visible_while_critics_pending(self):
        h = self.h
        fx.ReceiptTest.review_event(h)
        change(h.child / "task.json", status="active")
        h.marker.unlink()
        self.assertIn("с отступлением",self._review_lines("override"))

    def test_f7_replaced_subject_invalidates_disposition(self):
        h = self.h
        self._aggregate("failed")
        change(h.review/"subject.json",scope="changed")
        self.assertNotIn("Версия отклонена",self._review_lines("reject"))
