"""Root-local regressions for the two independent audits, using real receipt and pump paths."""
from datetime import datetime, timedelta, timezone
import contextlib
import json
import os
import unittest
from unittest.mock import patch

import agent
import forge
import forge_review
import forge_verify_remote
import run_context
import run_manager
import work_bridge
import work_lifecycle as work
import work_receipts as receipts
import work_return as ret
from core import events
from forge_outcome import Artifact, Execution, Outcome
import test_work_lifecycle_1612 as helpers
import test_work_overview_1612 as ot
import work_overview as ov
import test_work_receipts_1612 as fixtures
from test_work_receipts_1612 import ROOT, WORKER, CHILD, RID, CRITICS, STAND, VID, save, change
import test_work_revision_1612 as revision
import test_return_edges_1712 as edges


class Checks(unittest.TestCase):
    def overview(self):
        o = ot.Overview("test_empty_and_call_validation")
        o.setUp()
        self.addCleanup(o.doCleanups)
        o.review()
        return o

    def test_P1_settled_stop_keeps_defer_and_held_B(self):
        case = revision.Acceptance("test_f1_verification_changed_after_reservation")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        fixtures.ReceiptTest.verification(h)
        args = dict(kind="wake", goal="Inspect", after_forge_task=STAND, after_forge_agent=VID)
        with helpers.bound(h.ctx, "remind_self", args, "stand"):
            target = json.loads(agent.tool_remind_self(**args))["target"]
        other = "agent-55667788"
        event = h.worker(other)
        h.wait(other, "second")
        h.choice("defer", resume_on=target)
        self.assertEqual(h.row()["phase"], "deferred")
        b = receipts.resolve(h.base, event)
        held = work.observe(h.base, b)
        self.assertTrue(held["paused"] and held["muted"])
        unit = h.tasks / STAND / "verifications" / VID
        digest = change(unit / "result.json", status="stopped",
                        finished="2026-12-17T17:00:00+00:00", skipped=0, failed=0,
                        checks=[dict(id="c1", command="tests", status="stopped")])
        save(unit / "stop.json", dict(state="settled", result_sha256=digest))
        a = receipts.recover(h.base, STAND, VID)
        self.assertTrue(a["verified"] and a["terminal"])
        row_a = work.observe(h.base, a)
        row = h.row()
        self.assertEqual(("deferred", target, False, True, True),
                         (row["phase"], row["resume_on"], row_a["via_condition"],
                          row_a["muted"], row["results"][b["key"]]["muted"]))

    def test_P2_cycle_does_not_certify_an_unrelated_tip(self):
        rows = [dict(id=f"review-{i:016x}", subject_sha256=str(i)*64, decision="override",
                     previous_review_id=f"review-{prev:016x}" if prev else "")
                for i, prev in [(1, 2), (2, 1), (3, None)]]
        self.assertFalse(ov._chain(rows))
        self.assertFalse(ov._review_path(rows, True), "disconnected cycle with a lone tip")

    def test_P3_unreadable_successor_does_not_promote_older_review(self):
        o = self.overview()
        bad = "review-2000000000000002"
        p = f".forge/tasks/{ot.ROOT}/reviews/{bad}/"
        o.write(p+"record.json", dict(id=bad, task_id=ot.ROOT, kind="review",
                subject_sha256="e"*64, previous_review_id=ot.RID))
        o.write(p+"subject.json", dict(schema=1, id=bad, task_id=ot.ROOT))
        report = o.report()
        self.assertTrue(report["issues"])
        row = next(i for i in report["items"] if i.get("reviews"))
        summary = ov._pilot_lines(row, None, ot.NOW)[0]
        self.assertNotIn("Версия отклонена.", summary, summary)

    def test_P4_missing_report_cannot_prove_version(self):
        o = self.overview()
        vid = "verify-01010101"
        o.unit(ot.STAND, "verifications", vid, "passed")
        base = o.memory / ".forge/tasks" / ot.STAND / "verifications" / vid
        change(base / "request.json", checks=[dict(id="other", command="different suite")])
        self.assertFalse((o.memory/".forge/tasks"/ot.ROOT/"reviews"/ot.RID/
                          "verification/report.json").exists())
        summary = ov.render(o.report())
        self.assertNotIn("Успешная проверка относится к этой версии.", summary, summary)

class Architecture(unittest.TestCase):
    def acceptance(self):
        case = revision.Acceptance("test_f1_verification_changed_after_reservation")
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case.h

    def worker_case(self):
        case = helpers.Work("test_actual_worker_event_and_repair_return_once")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.start()
        return case


    def test_n1_error_without_report_can_end_wait_but_never_finish(self):
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        target = self.named(h, STAND, VID)
        unit = h.tasks / STAND / "verifications" / VID
        save(unit / "result.json", dict(status="error", finished="2026-12-17T18:00:00+00:00",
                                        error="RuntimeError: supervisor aborted"))
        (h.review / "verification/report.json").unlink()
        (h.review / "verification/evidence/report.json").unlink()
        self.assertEqual("error", forge._unit_state(unit)["status"])
        save(unit / "stop.json", dict(state="unresolved"))
        h.pump()
        self.assertIn(target, h.row()["waits"])
        (unit / "stop.json").unlink()
        fact = receipts.recover(h.base, STAND, VID)
        outcome = Outcome.read(fact)
        self.assertEqual((Execution.FAILED, Artifact.ABSENT), (outcome.execution, outcome.artifact))
        self.assertTrue(outcome.can_finish_wait and outcome.can_release_pause)
        self.assertFalse(outcome.can_prove_criterion)
        self.restart(h)
        self.assertFalse(h.row()["waits"])
        self.assertEqual([fact["key"]], list(h.row()["results"]))
        key = fact["key"]
        self.assertEqual(1, len(h.voices))
        self.assertIn("failed evidence", h.choice("finish", results=[key],
                                                  checks=[dict(key=key, detail="failed")]))
        self.assertEqual("active", h.row()["author_phase"])

    def named(self, h, task, unit, call="named"):
        args = dict(kind="wake", goal="Inspect", after_forge_task=task, after_forge_agent=unit)
        with helpers.bound(h.ctx, "remind_self", args, call):
            return json.loads(agent.tool_remind_self(**args))["target"]

    def restart(self, h):
        for _ in range(2):
            h.manager = run_manager.RunManager(h.base)
            h.pump()

    def failed(self):
        h = self.worker_case()
        h.record()
        h.choice("continue", call="original")
        before = h.row()
        with patch.object(agent, "_voice", side_effect=RuntimeError("offline")) as model:
            h.pump()
            self.restart(h)
            model.assert_called_once()
        after = h.row()
        self.assertFalse(after["claim"])
        self.assertEqual("retryable", after["delivery_state"])
        self.assertEqual(work.last_decision(before), work.last_decision(after))
        for field in ("reason", "next_move", "author_phase", "bounds", "goal", "criteria"):
            self.assertEqual(before[field], after[field])
        self.assertFalse(next(iter(after["results"].values()))["shown"])
        return h

    def test_n2_explicit_continue_after_failure_then_exactly_one_showing(self):
        h = self.failed()
        before = h.row()
        run = before["reconciliation"]["attempt"]
        self.assertEqual("failed", h.manager.manifest(run)["status"])
        receipt = h.choice("continue")
        self.assertEqual("continue", json.loads(receipt)["action"])
        self.assertEqual(receipt, h.choice("continue", revision=before["revision"]))
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        self.assertNotIn(run, h.voices)
        key, = h.row()["results"]
        self.assertEqual(h.voices[0], h.row()["results"][key]["settled"])
        self.assertEqual("done", json.loads(h.choice("finish", call="finish", results=[key],
                         checks=[dict(key=key, detail="ok")]))["phase"])
        self.assertEqual(run, next(e["claim"]["run_id"] for e in h.row()["history"]
                                   if e["action"] == "failed_before_presentation"))

    def test_n2_drop_and_pause_are_real_separate_choices(self):
        for action, phase in (("drop", "dropped"), ("defer", "deferred"), ("block", "blocked")):
            with self.subTest(action=action):
                h = self.failed()
                self.assertEqual(phase, json.loads(h.choice(action))["phase"])
                self.restart(h)
                self.assertFalse(h.voices)
                self.assertEqual(action, work.last_decision(h.row())["action"])
                if action != "drop":
                    self.assertEqual("resume", json.loads(h.choice("resume", call="go"))["action"])
                    self.restart(h)
                    self.assertEqual(1, len(h.voices))

    def test_n3_old_unknown_marker_and_later_complete_aggregate(self):
        case = edges.Edges("test_review_unknown_needs_matching_publication")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        first_event, unit = case._aggregate("unknown")
        args = dict(kind="wake", goal="Review", after_forge_task=CHILD, after_forge_agent=CRITICS[0])
        with helpers.bound(h.ctx, "remind_self", args, "review-unknown"):
            agent.tool_remind_self(**args)
        first = receipts.resolve(h.base, first_event)
        h.pump()

        self.assertFalse(first["terminal"] or first["verified"])
        self.assertTrue(h.row()["waits"])
        self.assertFalse(h.voices or h.row()["results"])
        marker, = (h.review / "completion-events").glob("*.json")
        original = marker.read_bytes()
        # Restore the critic only. Leave all prior aggregate markers intact.
        (unit / "stop.json").unlink()
        fixtures_row = json.loads((h.review/"record.json").read_bytes())
        sub = fixtures_row["subject_sha256"]
        report = dict(subject_sha256=sub, verdict="findings", summary="Отчёт", coverage=["candidate/code.py"])
        save(unit / "result.json", dict(status="done", finished="T1", self_review=True,
             subject_sha256=sub, result=json.dumps(report)))
        record = json.loads((h.review / "record.json").read_bytes())
        subject = json.loads((h.review / "subject.json").read_bytes())
        def observe(*_):
            return forge_review._critic_outcome(record, subject)[0]
        with patch.object(forge_review, "status", side_effect=observe):
            forge_review.tick()
        remaining = [e for e in events.forge_publications(set()) if e["id"] != first_event["id"]]
        self.assertEqual(1, len(remaining), remaining)
        second = receipts.resolve(h.base, remaining[0])
        h.pump()
        row = h.row()

        self.assertEqual(original, marker.read_bytes())
        self.assertEqual(2, len(list(marker.parent.glob("*.json"))))
        self.assertTrue(Outcome.read(second).can_finish_wait)
        self.assertEqual([second["key"]], list(row["results"]))
        self.assertFalse(row.get("reconciliation") or row["waits"])
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        self.assertFalse(events.forge_publications(set()))

    def test_n4_late_wait_after_ack_and_restart_promotes_only_unshown(self):
        for order in ("wait_first", "observe_first", "ack_first", "while_deferred"):
            with self.subTest(order=order):
                h = self.worker_case()
                event = h.worker()
                fact = receipts.resolve(h.base, event)
                if order == "wait_first":
                    h.wait()
                if order == "while_deferred":
                    h.choice("defer", ctx=h.ctx)
                if order == "observe_first":
                    work.observe(h.base, fact)
                h.emit(event)
                if order in ("ack_first", "while_deferred"):
                    self.restart(h)
                    self.assertFalse(events.forge_publications(set()) or h.voices)
                if order != "wait_first":
                    h.wait()
                if order == "while_deferred":
                    self.restart(h)
                    self.assertFalse(h.voices)
                    h.choice("resume", call="go")
                self.restart(h)
                item = h.row()["results"][fact["key"]]
                self.assertTrue(item["expected"] and item["shown"] and item["settled"])
                self.assertEqual("разобрать", item["wait_goal"])
                self.assertEqual(1, len(h.voices))
                self.assertFalse(h.row()["waits"])
                self.assertFalse(events.forge_publications(set()))
                h.emit(event)
                self.restart(h)
                self.assertEqual(1, len(h.voices))

    def _loss(self, age_hours):
        h = self.worker_case()
        created = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat()
        directory = h.tasks / ROOT / "agents" / WORKER
        save(directory / "request.json", dict(id=WORKER, task_id=ROOT, created=created,
                                             role="worker", root=str(h.source), queued_reason="",
                                             supervisor_pid=424242, supervisor_started_at="birth"))
        h.wait()
        archived = []
        with patch.object(forge, "_pid_alive", return_value=False), \
             patch.object(forge, "_wake_load_seen", return_value=set()), \
             patch.object(forge, "_mutation_lock", return_value=contextlib.nullcontext()), \
             patch.object(forge, "mark_seen", side_effect=lambda keys: archived.extend(keys)), \
             patch.object(forge, "reconcile_lost_tasks", return_value=0), \
             patch.object(forge, "reconcile_submitted_tasks", return_value=0), \
             patch.object(forge, "check_upstreams", return_value=0):
            emitted = forge.reconcile_subagent_events(force=True)
        rows = list(events.forge_publications(set()))

        self.assertFalse(archived)
        self.assertEqual(1, emitted)
        return h, rows

    def test_n5_exact_expected_loss_survives_backfill_and_restart(self):
        for age in (1, 25):
            with self.subTest(age=age):
                h, rows = self._loss(age)
                self.assertEqual(["lost"], [e["payload"]["forge_status"] for e in rows])
                with patch.object(forge, "_pid_alive", return_value=False), patch.object(
                        forge, "_group_live_members", return_value=False):
                    with patch.object(ret, "_writer_free", return_value=False):
                        h.pump()
                        self.assertTrue(h.row()["waits"])
                    self.restart(h)
                    self.assertFalse(h.row()["waits"] or events.forge_publications(set()))
                    self.assertEqual(1, len(h.voices))
                    item, = h.row()["results"].values()
                    self.assertEqual(Execution.LOST, Outcome.read(item["fact"]).execution)
                    self.assertFalse(Outcome.read(item["fact"]).can_prove_criterion)

    def test_j05_off_after_stamp_before_materialize_keeps_one_root(self):
        h = helpers.Work("test_actual_worker_event_and_repair_return_once")
        h.setUp()
        self.addCleanup(h.doCleanups)
        start = forge.start
        def interrupt(*a, **kw):
            result = start(*a, **kw)
            self.assertTrue(work.task(h.base, ROOT)["linked_work"])
            os.environ["PRAXIS_LINKED_WORK"] = "off"
            return result
        with patch.dict(os.environ), patch.object(forge, "start", side_effect=interrupt) as launch:
            self.assertIn("reconcile_from_task", h.start())
            self.assertIsNone(h.row())
            h.emit(h.worker())
            self.restart(h)
            self.assertIsNone(h.row())
            self.assertEqual([], ret.ordinary_page(h.base, set()))
            self.assertEqual(1, launch.call_count)
        with patch.object(forge, "start", side_effect=AssertionError("duplicate start")):
            self.assertIn("linked-", h.start())
        self.assertEqual([ROOT], work.roots(h.base))
        self.restart(h)
        self.assertFalse(h.voices)

    def test_j05_off_during_pump_before_first_projection(self):
        h = self.worker_case()
        h.emit(h.worker())
        h.wait()
        before = h.row()
        original = receipts.resolve
        def disabled(*args):
            result = original(*args)
            os.environ["PRAXIS_LINKED_WORK"] = "off"
            return result
        with patch.dict(os.environ), patch.object(receipts, "resolve", side_effect=disabled):
            h.pump()
            self.assertEqual(before, h.row())
            self.assertTrue(events.forge_publications(set()))
        self.restart(h)
        self.assertEqual(1, len(h.voices))

    def test_j07_exact_compact_stop_from_real_reconciler(self):
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        unit = h.tasks / STAND / "verifications" / VID
        change(unit / "request.json", verification_custody="check-tree-v1")
        (unit / "result.json").unlink()
        target = self.named(h, STAND, VID)
        h.choice("defer", resume_on=target)
        with patch.object(forge, "_writer_ended", return_value=True), patch.object(
                forge, "_mutation_lock", return_value=contextlib.nullcontext()):
            self.assertTrue(forge_verify_remote.reconcile_dead_supervisor(forge, unit))
        raw = (unit / "result.json").read_bytes()
        self.assertNotIn("command", json.loads(raw)["checks"][0])
        stop = (unit / "stop.json").read_bytes()
        change(unit / "stop.json", result_sha256="0"*64)
        h.pump()
        self.assertIn(target, h.row()["waits"])
        (unit / "stop.json").write_bytes(stop)
        self.restart(h)
        item, = h.row()["results"].values()
        outcome = Outcome.read(item["fact"])
        self.assertTrue(outcome.can_finish_wait)
        self.assertFalse(outcome.can_prove_criterion or outcome.can_release_pause or h.voices)
        self.assertEqual("cancelled", work.last_decision(h.row())["condition"])
        self.assertEqual("deferred", h.row()["author_phase"])
        change(unit / "request.json", scope="host")
        self.assertFalse(receipts.lookup(h.base, STAND, VID)["verified"])
        change(unit / "request.json", scope="self")
        for mutation in ({"id": "wrong"}, {"custody": {"group_exit_verified": False}}):
            body = json.loads(raw)
            body["checks"][0].update(mutation)
            digest = save(unit / "result.json", body)
            change(unit / "stop.json", result_sha256=digest)
            self.assertFalse(receipts.recover(h.base, STAND, VID)["terminal"])

    def test_j11_partial_admission_is_pending_until_real_request_and_result(self):
        h = self.acceptance()
        h.review_event()
        h.marker.unlink()
        change(h.child / "task.json", status="active")
        unit = h.child / "agents" / CRITICS[1]
        req, result = (unit / "request.json"), (unit / "result.json")
        before = req.read_bytes(), result.read_bytes()
        req.unlink()
        result.unlink()
        record = json.loads((h.review / "record.json").read_bytes())
        subject = json.loads((h.review / "subject.json").read_bytes())
        record["units"][1].update(status="unknown", admission="not admitted")
        save(h.review / "record.json", record)
        target = self.named(h, CHILD, CRITICS[0])
        assigned, absent = h.row()["waits"][target]["assignments"]
        self.assertTrue(assigned)
        self.assertIsNone(absent)
        def status(*_):
            return forge_review._critic_outcome(record, subject)[0]
        with patch.object(forge_review, "status", side_effect=status):
            self.assertEqual(0, forge_review.tick())
            self.restart(h)
            self.assertIn(target, h.row()["waits"])
            self.assertFalse(h.voices or events.forge_publications(set()))
            self.assertFalse(receipts.recover(h.base, CHILD, CRITICS[0])["terminal"])
            text = work_bridge.agenda(h.base, h.owner)
            self.assertIn("допуск критиков не подтверждён для " + CRITICS[1], text)
            req.write_bytes(before[0])
            result.write_bytes(before[1])
            record["units"][1]["status"] = "admitted"
            save(h.review / "record.json", record)
            self.assertEqual(1, forge_review.tick())
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        self.assertFalse(h.row()["waits"] or events.forge_publications(set()))

    def test_reconcile_requires_current_evidence_and_preserves_authored_choice(self):
        h = self.worker_case()
        h.record()
        h.choice("continue", call="first")
        prior = h.row()
        path = h.tasks / ROOT / "agents" / WORKER / "checkpoint.json"
        raw = path.read_bytes()
        path.unlink()
        self.restart(h)
        self.assertFalse(h.voices)
        self.assertEqual("needs_reconciliation", h.row()["delivery_state"])
        self.assertIn("not restored", h.choice("reconcile"))
        path.write_bytes(raw)
        self.restart(h)
        self.assertFalse(h.voices)
        before = h.row()
        self.assertIn("stale", h.choice("reconcile", revision=1))
        receipt = h.choice("reconcile")
        self.assertEqual("reconcile", json.loads(receipt)["action"])
        self.assertEqual(receipt, h.choice("reconcile", revision=before["revision"]))
        self.assertEqual(prior["reason"], h.row()["reason"])
        self.assertEqual(work.last_decision(prior), work.last_decision(h.row()))
        self.restart(h)
        self.assertEqual(1, len(h.voices))

    def test_unknown_run_cannot_be_cleared_by_reconcile_or_new_attempt(self):
        h = self.worker_case()
        h.record()
        claim = h.reserve()
        ctx = run_context.RunContext.create(run_id=claim["run_id"], goal=claim["goal"],
                    kind="task_window", principal_id="praxis:self", scope="owner")
        h.manager.create(ctx, "private")
        h.manager.transition(ctx.run_id, "running")
        h.manager.transition(ctx.run_id, "in_doubt")
        self.restart(h)
        self.assertEqual("needs_reconciliation", h.row()["delivery_state"])
        self.assertTrue(h.choice("reconcile").startswith("[work]"))
        self.assertTrue(h.choice("continue", call="other").startswith("[work]"))
        self.restart(h)
        self.assertFalse(h.voices)
        self.assertEqual(ctx.run_id, h.row()["claim"]["run_id"])

    def test_failure_after_response_retains_showing_and_never_redials(self):
        h = self.worker_case()
        h.record()
        def fail(*args, **kwargs):
            h.voice(*args, **kwargs)
            raise RuntimeError("failure after response")
        with patch.object(agent, "_voice", side_effect=fail):
            self.restart(h)
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        key, = h.row()["results"]
        self.assertEqual(h.voices[0], h.row()["results"][key]["settled"])
        self.assertEqual("failed", h.manager.manifest(h.voices[0])["status"])
        self.assertEqual("continue", json.loads(h.choice("continue", results=[key]))["action"])

    def test_ambiguous_generation_needs_current_explicit_selection(self):
        h = self.worker_case()
        old = h.record()["fact"]
        directory = h.tasks / ROOT / "agents" / WORKER
        sha = change(directory / "result.json", generation="b"*32, result="new")
        change(directory / "checkpoint.json", generation="b"*32, result_sha256=sha)
        new = receipts.recover(h.base, ROOT, WORKER)
        work.observe(h.base, new)
        self.restart(h)
        self.assertFalse(h.voices)
        self.assertIn("select", h.choice("reconcile"))
        self.assertIn("not restored", h.choice("reconcile", results=[old["key"]]))
        self.assertEqual("reconcile", json.loads(h.choice("reconcile", results=[new["key"]]))["action"])
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        self.assertEqual(new["key"], h.row()["results"][old["key"]]["superseded"])
        self.assertEqual(h.voices[0], h.row()["results"][new["key"]]["settled"])

    def test_legacy_uncertain_preserves_author_pause_without_write_on_read(self):
        h = self.worker_case()
        h.worker()
        target = json.loads(h.wait())["target"]
        h.choice("defer", resume_on=target)
        row = h.row()
        original = row["reason"]
        row.pop("author_phase")
        row.pop("delivery_state")
        row.update(phase="uncertain", reason="disk error")
        path = work._location(h.base, ROOT) / "TASK.md"
        path.write_text(work.work_store._dump(dict(row, state_sha256=work.digest(row)), "body"))
        raw = path.read_bytes()
        value = h.row()
        self.assertEqual(raw, path.read_bytes())
        self.assertEqual("deferred", value["author_phase"])
        self.assertEqual("disk error", value["reconciliation"]["reason"])
        self.assertEqual(original, value["reason"])
        self.assertEqual(target, value["resume_on"])
        self.assertEqual("pending", work.last_decision(value)["condition"])

    def test_early_inline_showing_and_late_wait_do_not_wake(self):
        h = self.worker_case()
        event = h.worker()
        h.manager.create(h.ctx, "inline")
        h.manager.transition(h.ctx.run_id, "running")
        args = dict(action="poll", task_id=ROOT, agent_id=WORKER)
        with helpers.bound(
                h.ctx, "coding_agent", args, "poll"):
            text = agent.tool_coding_agent(**args)
        h.input(h.ctx.run_id, [dict(role="tool", tool_call_id="poll", content=text)])
        h.emit(event)
        self.restart(h)
        self.assertTrue(json.loads(h.wait())["already_received"])
        self.restart(h)
        self.assertFalse(h.voices)
        item, = h.row()["results"].values()
        self.assertEqual(h.ctx.run_id, item["settled"])

    def test_review_legacy_retryable_requires_new_proof_before_continue(self):
        h = self.worker_case()
        h.record()
        claim = h.reserve()
        rid = claim["run_id"]
        ctx = run_context.RunContext.create(run_id=rid, goal=claim["goal"],
                    kind="task_window", principal_id="praxis:self", scope="owner")
        h.manager.create(ctx, "private")
        h.manager.transition(rid, "running")
        h.manager.store_result(rid, json.dumps(dict(messages=[dict(role="user",
                               content=ret.MARK + claim["bundle"])])),
                               event_kind="model_input", call_id="lost", name="input")
        h.manager.append_event(rid, "model_started", call_id="lost")
        h.manager.append_event(rid, "model_failed", call_id="lost", error="TimeoutError")
        h.manager.transition(rid, "failed")
        # The rejected edition released this claim and kept the attempt in history.
        row = h.row()
        old = row["claim"]
        old["created"] = True
        row["claim"] = None
        work.hold(row, "failed_before_presentation", old["keys"], state="retryable", attempt=rid)
        work._save(h.base, row, "failed_before_presentation", claim=old, status="failed")
        for action in ("continue", "reconcile"):
            self.assertIn("still unknown", h.choice(action, call=action))
        self.restart(h)
        self.assertFalse(h.voices)
        self.assertEqual(rid, h.row()["reconciliation"]["attempt"])

    def test_review_success_closes_named_wait_once_using_only_result_status(self):
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        unit = h.tasks / STAND / "verifications" / VID
        request = json.loads((unit / "request.json").read_bytes())
        self.assertEqual({"id", "command"}, set(request["checks"][0]))
        target = self.named(h, STAND, VID)
        self.assertIn(target, h.row()["waits"])
        self.restart(h)
        row = h.row()
        item, = row["results"].values()
        self.assertNotIn(target, row["waits"])
        self.assertEqual([item["settled"]], h.voices)
        self.assertTrue(item["fact"]["can_prove_criterion"])
        self.assertEqual("passed", item["fact"]["status"])

    def test_review_nonzero_exit_rejected_even_with_consistent_report_hashes(self):
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        unit = h.tasks / STAND / "verifications" / VID
        result = json.loads((unit / "result.json").read_bytes())
        result["checks"][0]["exit"] = 7
        digest = save(unit / "result.json", result)
        for path in ("report.json", "evidence/report.json"):
            change(h.review / "verification" / path, result_sha256=digest)
        bad = receipts.recover(h.base, STAND, VID)
        self.assertEqual("wrong_verification_check", bad["reason"])
        self.assertFalse(bad["terminal"] or Outcome.read(bad).can_prove_criterion)

    def test_overview_full_success_and_damaged_log_agree_with_wait_reader(self):
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        for tid in (CHILD, STAND):
            change(h.tasks / tid / "task.json", status="active")
        self.assertTrue(Outcome.read(receipts.recover(h.base, STAND, VID)).can_prove_criterion)
        good = work_bridge.agenda(h.base, h.owner)
        self.assertIn("Успешная проверка относится к этой версии.", good)
        h.log.write_bytes(b"different")
        self.assertFalse(Outcome.read(receipts.recover(h.base, STAND, VID)).can_finish_wait)
        for text in (work_bridge.agenda(h.base, h.owner), ov.render(ov.collect(h.base, now=ot.NOW))):
            self.assertNotIn("Успешная проверка", text)
            self.assertIn("принадлежность не подтверждена", text)

    def test_restart_after_each_committed_card_boundary_and_publication_ack(self):
        class Crash(BaseException):
            pass

        for boundary in ("accept", "wait", "result", "reserve", "created", "input",
                         "run_done", "ack", "continue"):
            with self.subTest(boundary=boundary):
                h = helpers.Work("test_actual_worker_event_and_repair_return_once")
                h.setUp()
                self.addCleanup(h.doCleanups)
                save_card, mark = work._save, events.mark_forge_publications
                hit = []
                def interrupt(name):
                    if name == boundary and not hit:
                        hit.append(name)
                        raise Crash
                def write(base, row, action, **kw):
                    result = save_card(base, row, action, **kw)
                    interrupt(action)
                    return result
                def ack(*args, **kw):
                    result = mark(*args, **kw)
                    interrupt("ack")
                    return result
                def present(*a, **kw):
                    h.voice(*a, **kw)
                    ret.capture(h.base, ROOT, h.manager, h.voices[-1])
                    return ""
                def decide():
                    key, = h.row()["results"]
                    return h.choice("continue", results=[key], revision=prior)
                with patch.object(work, "_save", side_effect=write), patch.object(
                        events, "mark_forge_publications", side_effect=ack), patch.object(
                        agent, "_voice", side_effect=present), self.assertRaises(Crash):
                    h.start()
                    h.emit(h.worker())
                    h.wait()
                    h.pump()
                    prior = h.row()["revision"]
                    decide()
                self.assertEqual([boundary], hit)
                h.manager = run_manager.RunManager(h.base)
                if boundary == "accept":
                    self.assertIn("повтор", h.start())
                    h.emit(h.worker())
                    h.wait()
                if boundary == "wait":
                    self.assertEqual("wait", json.loads(h.wait())["action"])
                if boundary in ("created", "input"):
                    run = h.row()["claim"]["run_id"]
                    self.restart(h)
                    self.assertEqual(run, h.row()["claim"]["run_id"])
                    h.manager.transition(run, "failed", reason="isolated interruption")
                    self.restart(h)
                    if boundary == "created":
                        self.assertFalse(h.voices)
                        self.assertEqual("retryable", h.row()["delivery_state"])
                        h.choice("continue", call="retry")
                self.restart(h)
                if boundary == "continue":
                    self.assertEqual("continue", json.loads(decide())["action"])
                self.assertEqual(1, len(h.voices))
                item, = h.row()["results"].values()
                self.assertEqual(h.voices[0], item["settled"])
                self.assertFalse(h.row()["waits"] or h.row()["claim"] or events.forge_publications(set()))
                self.assertEqual([ROOT], work.roots(h.base))

    def test_n3_existing_card_with_provisional_result_refines_same_subject(self):
        case = edges.Edges("test_review_unknown_needs_matching_publication")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        msg, unit = case._aggregate("unknown")
        target = self.named(h, CHILD, CRITICS[0])
        row = h.row()
        wait = row["waits"].pop(target)
        sha = msg["payload"]["outcome_sha256"]
        key = receipts._digest(ROOT, "review", RID, wait["revision"], sha)
        old = dict(wait, key=key, terminal=True, status="observed", verdict="findings",
                   result_sha=sha, source_key=msg["dedup_key"], task_id=ROOT, agent_id="")
        row["results"][key] = dict(fact=old, expected=True, shown=None, muted=False,
                decision="", publications={msg["id"]: "old"}, wait_goal=wait["wait_goal"])
        work._save(h.base, row, "result", result=key)
        self.restart(h)
        self.assertFalse(h.voices or h.row().get("reconciliation"))
        (unit / "stop.json").unlink()
        record = json.loads((h.review / "record.json").read_bytes())
        subject = json.loads((h.review / "subject.json").read_bytes())
        save(unit / "result.json", dict(status="error"))
        with patch.object(forge_review, "status", side_effect=lambda *_:
                          forge_review._critic_outcome(record, subject)[0]):
            self.assertEqual(1, forge_review.tick())
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        current = h.row()["results"]
        winner = current[key]["superseded"]
        self.assertEqual("Inspect", current[winner]["wait_goal"])
        self.assertEqual(h.voices[0], current[winner]["settled"])
        self.assertFalse(events.forge_publications(set()) or h.row().get("reconciliation"))

    def test_delivery_refuses_to_recreate_run_after_torn_manifest_disappears(self):
        h = self.worker_case()
        h.record()
        claim = h.reserve()
        path = h.manager.root / "2026-12" / claim["run_id"]
        path.mkdir(parents=True)
        self.restart(h)
        path.rmdir()
        self.assertIn("missing", h.choice("reconcile"))
        self.restart(h)
        self.assertFalse(h.voices)
        self.assertTrue(h.row()["claim"])

    def test_status_order_and_repeated_repair_matrix(self):
        for state in ("done", "error", "failed", "stalled", "stopped", "timed_out"):
            for early in (False, True):
                with self.subTest(state=state, early=early):
                    h = self.worker_case()
                    h.worker()
                    path = h.tasks / ROOT / "agents" / WORKER
                    sha = change(path / "result.json", status=state)
                    change(path / "checkpoint.json", result_sha256=sha)
                    fact = receipts.recover(h.base, ROOT, WORKER)
                    if early:
                        work.observe(h.base, fact)
                    h.wait()
                    self.restart(h)
                    item, = h.row()["results"].values()
                    self.assertEqual(fact["key"], item["fact"]["key"])
                    self.assertEqual(state == "done", fact["can_prove_criterion"])
                    self.assertEqual(state != "stopped", fact["can_release_pause"])
                    self.assertEqual(int(state != "stopped"), len(h.voices))
                    self.assertFalse(h.row()["waits"])

    def test_rollback_overview_keeps_private_decision_and_does_not_ack(self):
        h = self.worker_case()
        event = h.worker()
        h.wait()
        h.choice("defer")
        h.emit(event)
        before = h.row()
        with patch.dict(os.environ, PRAXIS_LINKED_WORK="off", PRAXIS_WORK_OVERVIEW="1"):
            for _ in range(2):
                with run_context.bind_run(h.owner):
                    self.assertIn("Отложено тобой", agent.tool_my_agenda())
                with run_context.bind_run(h.ctx):
                    self.assertNotIn("Отложено тобой", agent.tool_my_agenda())
                h.pump()
        self.assertEqual(before, h.row())
        self.assertFalse(h.voices)
        self.assertTrue(events.forge_publications(set()))

    def test_named_review_does_not_adopt_a_different_roster(self):
        h = self.acceptance()
        h.review_event()
        target = self.named(h, CHILD, CRITICS[0])
        record = json.loads((h.review / "record.json").read_bytes())
        subject = json.loads((h.review / "subject.json").read_bytes())
        record["units"] = record["units"][:1]
        save(h.review / "record.json", record)
        with patch.object(forge_review, "status", side_effect=lambda *_:
                          forge_review._critic_outcome(record, subject)[0]):
            self.assertEqual(1, forge_review.tick())
        self.restart(h)
        self.assertIn(target, h.row()["waits"])
        self.assertFalse(h.voices or h.row()["results"])
        h.review_event()
        self.restart(h)
        self.assertEqual(1, len(h.voices))

    def test_incomplete_worker_result_cannot_prove_a_criterion(self):
        h = self.worker_case()
        h.worker()
        directory = h.tasks / ROOT / "agents" / WORKER
        sha = change(directory / "result.json", complete=False)
        change(directory / "checkpoint.json", result_sha256=sha)
        h.wait()
        self.restart(h)
        key, = h.row()["results"]
        outcome = Outcome.read(h.row()["results"][key]["fact"])
        self.assertEqual(Execution.SUCCEEDED, outcome.execution)
        self.assertEqual(Artifact.PARTIAL, outcome.artifact)
        self.assertTrue(outcome.can_finish_wait)
        self.assertIn("failed evidence", h.choice("finish", results=[key],
                                                  checks=[dict(key=key, detail="incomplete")]))

    def test_reconcile_exact_restored_response_never_replays_it(self):
        h = self.worker_case()
        h.record()
        original = {}
        def corrupt(*args, **kwargs):
            h.voice(*args, **kwargs)
            rid, = h.voices
            ret.capture(h.base, ROOT, h.manager, rid)
            row = next(e for e in h.manager.iter_events(rid) if e["kind"] == "model_output")
            path = h.manager._find(rid) / row["result"]["path"]
            original[path] = path.read_bytes()
            path.write_bytes(b"{}")
            return ""
        with patch.object(agent, "_voice", side_effect=corrupt):
            h.pump()
        self.assertEqual("needs_reconciliation", h.row()["delivery_state"])
        self.assertIn("changed", h.choice("reconcile"))
        path, = original
        path.write_bytes(original[path])
        self.assertEqual("reconcile", json.loads(h.choice("reconcile"))["action"])
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        item, = h.row()["results"].values()
        self.assertEqual(h.voices[0], item["settled"])
        self.assertIsNone(work.last_decision(h.row()))

    def test_fourth_distinct_assignments_do_not_merge_and_selected_generation_can_finish(self):
        h = self.worker_case()
        old = h.record()["fact"]
        unit = h.tasks / ROOT / "agents" / WORKER
        sha = change(unit / "result.json", generation="b"*32, result="replacement")
        change(unit / "checkpoint.json", generation="b"*32, result_sha256=sha)
        new = receipts.recover(h.base, ROOT, WORKER)
        self.assertNotEqual(old["key"], new["key"])
        self.assertEqual((old["revision"], old["target"]), (new["revision"], new["target"]))
        work.observe(h.base, new)
        key = new["key"]
        self.assertEqual("reconcile", json.loads(h.choice("reconcile", results=[key]))["action"])
        self.restart(h)
        self.assertEqual(key, h.row()["results"][old["key"]]["superseded"])
        answer = h.choice("finish", call="finish", results=[key], checks=[dict(key=key, detail="checked")])
        self.assertEqual("done", json.loads(answer)["phase"])
        changed = receipts.resolve(h.base, h.worker(revision="c"))
        self.assertNotEqual(new["revision"], changed["revision"])
        self.assertNotEqual(new["target"], changed["target"])

    def test_fourth_no_retarget_by_reregistering_named_review(self):
        h = self.acceptance()
        h.review_event()
        target = self.named(h, CHILD, CRITICS[0])
        h.choice("defer", resume_on=target)
        before = h.row()
        record = json.loads((h.review / "record.json").read_bytes())
        change(h.review / "record.json", units=record["units"][:1])
        args = dict(kind="wake", goal="Changed", after_forge_task=CHILD, after_forge_agent=CRITICS[0])
        with helpers.bound(h.owner, "remind_self", args, "retarget"):
            answer = agent.tool_remind_self(**args)
        self.assertEqual(before["waits"], h.row()["waits"], answer)
        self.assertEqual(before["revision"], h.row()["revision"])
        self.assertEqual(target, h.row()["resume_on"])
        self.assertEqual("deferred", h.row()["author_phase"])

    def test_fourth_stop_marker_on_finished_worker_retains_condition_until_settlement(self):
        h = self.worker_case()
        event = h.worker()
        target = json.loads(h.wait())["target"]
        h.choice("defer", resume_on=target)
        unit = h.tasks / ROOT / "agents" / WORKER
        save(unit / "stop-request.json", {"requested": "T0"})
        h.emit(event)
        h.pump()
        self.assertEqual("deferred", h.row()["author_phase"])
        self.assertIn(target, h.row()["waits"])
        self.assertFalse(receipts.resolve(h.base, event)["verified"])
        save(unit / "stop.json", dict(state="settled", result_sha256=event["payload"]["result_sha256"]))
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        self.assertFalse(h.row()["waits"])

    def test_fourth_stop_marker_on_finished_critic(self):
        h = self.acceptance()
        event = h.review_event()
        where = h.child / "agents" / CRITICS[0]
        save(where / "stop-request.json", dict(requested="T0"))
        self.assertFalse(receipts.resolve(h.base, event)["verified"])
        save(where / "stop.json", dict(state="settled", result_sha256=receipts._sha((where/"result.json").read_bytes())))
        self.assertTrue(receipts.resolve(h.base, event)["verified"])

    def test_fourth_critic_array_is_insufficient_not_a_tick_failure(self):
        h = self.acceptance()
        fixtures.ReceiptTest.review_event(h, verdict="clear")
        change(h.child/"agents"/CRITICS[0]/"result.json", result="[]")
        record = json.loads((h.review/"record.json").read_bytes())
        subject = json.loads((h.review/"subject.json").read_bytes())
        with patch.object(forge_review, "status", side_effect=lambda *_:
                          forge_review._critic_outcome(record, subject)[0]):
            self.assertEqual(1, forge_review.tick())
            self.assertEqual(0, forge_review.tick())
        event, = events.forge_publications(set())
        self.assertEqual("insufficient", event["payload"]["verdict"])
        self.assertTrue(receipts.resolve(h.base, event)["verified"])

    def test_fourth_review_unknown_to_lost_without_new_result(self):
        case = edges.Edges("test_review_unknown_needs_matching_publication")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        first, unit = case._aggregate("unknown")
        self.named(h, CHILD, CRITICS[0])
        change(unit/"request.json", supervisor_pid=99999999, supervisor_started_at="T0")
        record = json.loads((h.review/"record.json").read_bytes())
        subject = json.loads((h.review/"subject.json").read_bytes())
        with patch.object(forge_review, "status", side_effect=lambda *_:
                          forge_review._critic_outcome(record, subject)[0]):
            self.assertEqual(0, forge_review.tick())
            (unit/"stop.json").unlink()
            self.assertEqual("lost", forge._unit_state(unit)["status"])
            self.assertEqual(1, forge_review.tick())
            self.assertEqual(0, forge_review.tick())
        fresh, = [e for e in events.forge_publications(set()) if e["id"] != first["id"]]
        self.assertTrue(receipts.resolve(h.base, fresh)["verified"])
        self.restart(h)
        self.assertEqual(1, len(h.voices))

    def test_fourth_conflict_on_legacy_defer_cannot_orphan_condition(self):
        h = self.worker_case()
        first = receipts.resolve(h.base, h.worker())
        target = json.loads(h.wait())["target"]
        h.choice("defer", resume_on=target)
        # Legacy coexistence only. A normal wait promotes an existing result
        # instead of keeping a second open wait for the very same target.
        row = h.row()
        row["results"][first["key"]] = dict(fact=first, expected=False, shown=None,
            muted=True, decision="", publications={}, wait_goal="")
        work._save(h.base, row, "result", result=first["key"])
        unit = h.tasks / ROOT / "agents" / WORKER
        sha = change(unit/"result.json", generation="b"*32, result="updated")
        change(unit/"checkpoint.json", generation="b"*32, result_sha256=sha)
        current = receipts.recover(h.base, ROOT, WORKER)
        work.observe(h.base, current)
        self.assertTrue(h.row().get("reconciliation"))
        self.assertEqual("deferred", h.row()["author_phase"])
        answer = h.choice("reconcile", call="choose", results=[current["key"]])
        self.assertEqual("reconcile", json.loads(answer)["action"])
        self.assertEqual("active", h.row()["author_phase"])
        self.assertFalse(h.row()["resume_on"] or h.row()["waits"])
        self.restart(h)
        self.assertEqual(1, len(h.voices))

    def test_fourth_winning_poll_releases_uncreated_bundle_during_source_io(self):
        h = self.worker_case()
        first = h.record()["fact"]
        other = h.record("agent-ff00aabc")["fact"]
        claim = h.reserve()
        self.assertEqual(set(claim["keys"]), {first["key"], other["key"]})
        h.manager.create(h.owner, "fixture")
        h.manager.transition(h.owner.run_id, "running")
        args = dict(action="poll", task_id=ROOT, agent_id=WORKER)
        with helpers.bound(
                h.owner, "coding_agent", args, "poll"):
            text = agent.tool_coding_agent(**args)
        self.assertIn("linked-result:", text)
        h.input(h.owner.run_id, [dict(role="tool", tool_call_id="poll", content=text)])
        with patch.object(work_bridge, "verify", return_value={"reason": "source_io_error"}):
            self.assertFalse(ret._preflight(h.base, ROOT, h.manager, claim))
        self.assertTrue(h.row()["results"][first["key"]]["shown"])
        self.assertFalse(h.row()["claim"])
        self.assertEqual([other["key"]], h.reserve()["keys"])

    def _fifth_conflicting_result(self, status, newer=""):
        h = self.worker_case()
        initial = receipts.resolve(h.base, h.worker())
        other = receipts.resolve(h.base, h.worker("agent-55667788"))
        target = json.loads(h.wait())["target"]
        h.wait("agent-55667788", "other")
        h.choice("defer", resume_on=target)
        work.observe(h.base, other)
        work.observe(h.base, initial)
        self.assertTrue(work.eligible(h.row()["results"][other["key"]]))
        if newer:
            h.choice(newer, call="new-choice")
        unit = h.tasks / ROOT / "agents" / WORKER
        sha = change(unit/"result.json", status=status, generation="c"*32, result="current")
        change(unit/"checkpoint.json", generation="c"*32, result_sha256=sha)
        current = receipts.recover(h.base, ROOT, WORKER)
        self.assertTrue(current["verified"])
        work.observe(h.base, current)
        self.assertTrue(h.row().get("reconciliation"))
        answer = h.choice("reconcile", call="choose", results=[current["key"]])
        self.assertEqual("reconcile", json.loads(answer)["action"])
        row = h.row()
        self.assertEqual(current["key"], row["results"][initial["key"]]["superseded"])
        return h, row, target, row["results"][other["key"]], row["results"][current["key"]]

    def test_fifth_cancelled_winner_cannot_inherit_release(self):
        h, row, target, held, selected = self._fifth_conflicting_result("stopped")
        self.assertEqual(("deferred", target, "cancelled"),
                         (row["author_phase"], row["resume_on"], work.last_decision(row)["condition"]))
        self.assertTrue(held["paused"] and held["muted"] and selected["quiet"])
        self.restart(h)
        self.assertFalse(h.voices)
        h.choice("resume", call="explicit")
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        self.assertFalse(work.eligible(h.row()["results"][selected["fact"]["key"]]))

    def test_fifth_release_moves_to_verified_winner(self):
        h, row, _, other, winner = self._fifth_conflicting_result("done")
        self.assertTrue(winner["via_condition"])
        self.assertEqual("met", work.last_decision(row)["condition"])
        self.assertTrue(work.eligible(other))
        self.assertEqual([winner["fact"]["key"]], [k for k,i in row["results"].items() if i.get("via_condition")])
        self.restart(h)
        self.assertEqual(1, len(h.voices))

    def test_fifth_reconciliation_does_not_reverse_newer_choice(self):
        _, row, _, other, _ = self._fifth_conflicting_result("stopped", "block")
        self.assertEqual(("blocked", ""), (row["author_phase"], row["resume_on"]))
        self.assertTrue(other["muted"] and other["paused"])

    def _fifth_critics(self, raw):
        h = self.acceptance()
        fixtures.ReceiptTest.review_event(h, verdict="findings")
        unit = h.child / "agents" / CRITICS[0]
        (unit/"result.json").write_bytes(raw)
        record = json.loads((h.review/"record.json").read_bytes())
        subject = json.loads((h.review/"subject.json").read_bytes())
        result = forge_review._critic_outcome(record, subject)[0]
        self.assertEqual("findings", result["verdict"])
        self.assertEqual(["insufficient", "findings"], [c["verdict"] for c in result["critics"]])
        self.assertEqual(receipts._sha(raw), result["critics"][0]["result_sha256"])
        self.assertEqual("unknown", result["critics"][0]["execution"])
        self.assertNotIn("report", result["critics"][0])
        self.assertFalse(receipts.publishable_review(h.base, record, result))

    def test_fifth_invalid_critic_json_is_local(self):
        self._fifth_critics(b'{"status":')

    def test_fifth_nonobject_critic_is_local(self):
        self._fifth_critics(b'["unexpected"]')

    def test_fifth_duplicate_outer_fields_are_untrusted(self):
        self._fifth_critics(b'{"status":"failed","status":"done"}')

    def test_fifth_duplicate_report_cannot_count_as_clear_or_orphan_a_wait(self):
        h = self.acceptance()
        fixtures.ReceiptTest.review_event(h, verdict="clear")
        path = h.child / "agents" / CRITICS[0] / "result.json"
        raw = json.loads(path.read_bytes())["result"]
        change(path, result='{"verdict":"findings",' + raw[1:])
        record = json.loads((h.review/"record.json").read_bytes())
        subject = json.loads((h.review/"subject.json").read_bytes())
        status = lambda *_: forge_review._critic_outcome(record, subject)[0]
        self.assertEqual("insufficient", status()["verdict"])
        self.assertIn("error", status()["critics"][0])
        self.named(h, CHILD, CRITICS[0])
        with patch.object(forge_review, "status", side_effect=status):
            self.assertEqual(1, forge_review.tick())
            self.assertEqual(0, forge_review.tick())
        event, = events.forge_publications(set())
        proof = receipts.resolve(h.base, event)
        self.assertTrue(proof["verified"] and not proof["reports_complete"])
        self.assertFalse(Outcome.read(proof).can_prove_criterion)
        self.restart(h)
        self.assertFalse(h.row()["waits"])
        self.assertEqual(1, len(h.voices))

    def _seventh_publish(self, crash, *, stalled=False, partial=False):
        import forge_runtime
        import forge_worker
        h = self.worker_case()
        folder = h.tasks / ROOT / "agents" / WORKER
        path = folder / "request.json"
        request = dict(id=WORKER, task_id=ROOT, created="T0", role="worker",
                       root=str(h.source), brief="local", max_iters=1)
        save(path, request)
        target = json.loads(h.wait())["target"]
        if partial:
            save(folder / "result.json", dict(status="running", prior="retained"))
        class Interrupted(BaseException):
            pass
        def completed(journal, *_):
            journal.save("finalize", "finishing", stopped_himself=not stalled,
                         model_stop_reason="end_turn", reply="local", iteration=1)
        real_write = forge_worker._write
        real_event = forge_runtime.Journal.event
        def write(file, data):
            if crash == "before":
                raise Interrupted
            real_write(file, data)
            if crash == "after":
                raise Interrupted
        def event(journal, kind, **kw):
            result = real_event(journal, kind, **kw)
            if crash == "event" and kind == "result_published":
                raise Interrupted
            return result
        with (patch.object(forge_worker, "_control"), patch.object(forge, "_admission_reason", return_value=""),
              patch.object(forge_worker, "_loop", side_effect=completed) as loop,
              patch.object(forge_worker, "_write", side_effect=write),
              patch.object(forge_worker, "_route_identity", return_value=None),
              patch.object(forge_runtime.Journal, "event", event),
              patch.object(forge, "inspect", return_value="diff"),
              patch.object(forge, "release_worker_root")):
            with self.assertRaises(Interrupted):
                forge_worker._run_request(path, request)
            if crash != "before":
                self.assertEqual(0, forge_worker._run_request(path, request))
            self.assertEqual(1, loop.call_count)
        self.assertIn(target, h.row()["waits"])
        return h, folder

    def test_seventh_worker_after_result_replace(self):
        h, folder = self._seventh_publish("after", partial=True)
        self.assertEqual("retained", json.loads((folder / "result.json").read_bytes())["prior"])
        fact = receipts.recover(h.base, ROOT, WORKER)
        self.assertTrue(Outcome.read(fact).can_prove_criterion, fact)
        self.assertEqual(1, forge.reconcile_subagent_events(force=True))
        self.assertEqual(0, forge.reconcile_subagent_events(force=True))
        self.restart(h)
        self.assertFalse(h.row()["waits"])
        self.assertEqual(1, len(h.voices))

    def test_seventh_worker_after_published_event(self):
        h, folder = self._seventh_publish("event", stalled=True)
        fact = receipts.recover(h.base, ROOT, WORKER)
        self.assertTrue(Outcome.read(fact).can_finish_wait, fact)
        self.assertFalse(Outcome.read(fact).can_prove_criterion)
        self.restart(h)
        self.assertFalse(h.row()["waits"])
        self.assertEqual(1, len(h.voices))

    def test_seventh_no_result_no_success(self):
        h, _ = self._seventh_publish("before")
        self.assertFalse(receipts.recover(h.base, ROOT, WORKER)["verified"])

    def test_seventh_replaced_result_after_crash_fails_closed(self):
        h, folder = self._seventh_publish("after")
        change(folder / "result.json", result="different")
        self.assertFalse(receipts.recover(h.base, ROOT, WORKER)["verified"])
        self.assertEqual(0, forge.reconcile_subagent_events(force=True))
        self.assertTrue(h.row()["waits"])

    def _seventh_verification(self, status):
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        target = self.named(h, STAND, VID)
        h.choice("defer", resume_on=target)
        where = h.tasks / STAND / "verifications" / VID
        if status != "passed":
            item = {"stale": "passed", "failed": "failed", "passed_with_skips": "timed_out"}[status]
            save(where / "result.json", dict(status=status, finished="T1", failed=int(item=="failed"),
                skipped=int(item=="timed_out"), tree_changed_during_checks=status=="stale",
                checks=[dict(id="c1", command="tests", status=item)]))
        result = receipts._sha((where / "result.json").read_bytes())
        self.assertTrue(receipts.recover(h.base, STAND, VID)["verified"])
        (where / "stop-request.json").touch()
        self.assertFalse(receipts.recover(h.base, STAND, VID)["verified"])
        h.pump()
        self.assertIn(target, h.row()["waits"])
        self.assertEqual("deferred", h.row()["author_phase"])
        save(where / "stop.json", dict(state="settled", result_sha256="a"*64))
        self.assertFalse(receipts.recover(h.base, STAND, VID)["verified"])
        save(where / "stop.json", dict(state="settled", result_sha256=result))
        fact = receipts.recover(h.base, STAND, VID)
        self.assertTrue(Outcome.read(fact).can_finish_wait)
        self.assertEqual(status=="passed", Outcome.read(fact).can_prove_criterion)
        self.restart(h)
        self.assertEqual(len(h.voices), 1)
        self.assertFalse(h.row()["waits"])

    def test_seventh_stop_passed(self):
        self._seventh_verification("passed")

    def test_seventh_stop_stale(self):
        self._seventh_verification("stale")

    def test_seventh_stop_failed(self):
        self._seventh_verification("failed")

    def test_seventh_stop_passed_with_skips(self):
        self._seventh_verification("passed_with_skips")

    def test_seventh_clear_with_findings_cannot_certify(self):
        h = self.acceptance()
        fixtures.ReceiptTest.review_event(h, verdict="clear")
        path = h.child / "agents" / CRITICS[0] / "result.json"
        report = json.loads(json.loads(path.read_bytes())["result"])
        report["findings"] = [dict(path="code.py", reason="unresolved")]
        change(path, result=json.dumps(report))
        record = json.loads((h.review / "record.json").read_bytes())
        subject = json.loads((h.review / "subject.json").read_bytes())
        outcome = forge_review._critic_outcome(record, subject)[0]
        self.assertNotEqual("clear", outcome["verdict"])
        self.assertEqual(report, outcome["critics"][0]["report"])
        self.assertNotEqual("clear", outcome["critics"][0]["verdict"])
        self.assertFalse(Outcome.review(outcome["critics"], outcome["verdict"], verified=True).can_prove_criterion)
        self.named(h, CHILD, CRITICS[0])
        with patch.object(forge_review, "status", return_value=outcome):
            self.assertEqual(1, forge_review.tick())
        event, = events.forge_publications(set())
        fact = receipts.resolve(h.base, event)
        self.assertTrue(Outcome.read(fact).can_finish_wait)
        self.assertFalse(Outcome.read(fact).can_prove_criterion)

    def _seventh_frozen(self, mode):
        h = self.acceptance()
        event = fixtures.ReceiptTest.review_event(h, verdict="clear")
        self.named(h, CHILD, CRITICS[0])
        fact = receipts.resolve(h.base, event)
        self.assertTrue(Outcome.read(fact).can_prove_criterion, fact)
        work.observe(h.base, fact)
        member = h.review / "candidate/code.py"
        if mode == "delete":
            member.unlink()
        elif mode == "absent":
            save(h.review / "candidate/missing/sub.py", {})
        elif mode == "mode":
            member.chmod(0o700)
        else:
            member.write_bytes(b"fail\n")
        with self.assertRaises((ValueError, OSError)):
            forge_review.validate_snapshot(h.review, fact["subject_sha256"])
        self.assertFalse(receipts.resolve(h.base, event)["verified"])
        self.assertFalse(receipts.recover(h.base, CHILD, CRITICS[0])["verified"])
        key = fact["key"]
        h.choice("finish", results=[key], checks=[dict(key=key, detail="checked")])
        self.assertNotEqual("done", h.row()["author_phase"])
        h.pump()
        self.assertFalse(h.voices)

    def test_seventh_frozen_replaced(self):
        self._seventh_frozen("replace")

    def test_seventh_frozen_deleted(self):
        self._seventh_frozen("delete")

    def test_seventh_frozen_absence(self):
        self._seventh_frozen("absent")

    @unittest.skipUnless(os.name == "posix", "mode bits")
    def test_seventh_frozen_mode(self):
        self._seventh_frozen("mode")

    def _eighth_review(self):
        h = self.acceptance()
        event = fixtures.ReceiptTest.review_event(h, verdict="clear")
        self.enterContext(patch.object(forge_review, "_OBSERVED", {}))
        return h, event, h.child / "agents" / CRITICS[0]

    def _eighth_stop(self, mode):
        h, event, unit = self._eighth_review()
        sha = fixtures.sha((unit / "result.json").read_bytes())
        self.assertEqual("clear", forge_review.status(ROOT, RID)["verdict"])
        if mode == "request":
            (unit / "stop-request.json").touch()
        elif mode == "broken":
            (unit / "stop.json").write_text("{")
        else:
            save(unit / "stop.json", dict(state=mode, result_sha256="0"*64))
        self.assertFalse(receipts.resolve(h.base, event)["verified"])
        state = forge_review.status(ROOT, RID)
        self.assertEqual("insufficient", state["verdict"])
        self.assertEqual("unknown", state["critics"][0]["execution"])
        self.assertEqual("clear", state["critics"][1]["verdict"])
        self.assertEqual(0, forge_review.tick())
        save(unit / "stop.json", dict(state="settled", result_sha256=sha))
        self.assertTrue(receipts.resolve(h.base, event)["verified"])
        self.assertEqual("clear", forge_review.status(ROOT, RID)["verdict"])

    def test_eighth_stop_request(self):
        self._eighth_stop("request")

    def test_eighth_stop_mismatched_result(self):
        self._eighth_stop("settled")

    def test_eighth_stop_pending(self):
        self._eighth_stop("unresolved")

    def test_eighth_stop_torn(self):
        self._eighth_stop("broken")

    def test_eighth_qualified_stop_during_status(self):
        h, _, unit = self._eighth_review()
        # Supply real frozen report bytes and a matching full manifest. An
        # unbound qualified=True no longer makes an eligible control.
        import forge_runtime
        manifest = forge_review.inventory(h.review / "candidate")
        candidate = forge_review.digest(forge_review.encoded(manifest))
        report = dict(candidate_sha256=candidate, logs=[], status="passed")
        (h.review/"evidence").mkdir()
        forge_runtime.atomic_json(h.review/"evidence/report.json", report)
        subject = json.loads((h.review/"subject.json").read_bytes())
        subject["manifests"]["candidate"] = manifest
        subject["manifests"]["evidence"] = forge_review.inventory(h.review/"evidence")
        tested = dict(qualified=True, candidate_sha256=candidate, report=report, manifest=manifest)
        sub = change(h.review / "subject.json", manifests=subject["manifests"],
                     verification=dict(qualified=True, source_review_id=RID,
                                       candidate_sha256=candidate, report=report))
        sources = {key:str(h.review/key) for key in subject["manifests"]}
        change(h.review / "record.json", subject_sha256=sub, sources=sources,
               source_identities={key:forge_review._root_identity(root) for key, root in sources.items()})
        meta = dict(json.loads((h.child/"task.json").read_bytes())["self_review"], subject_sha256=sub)
        change(h.child/"task.json", self_review=meta)
        for uid in CRITICS:
            change(h.child/"agents"/uid/"request.json", self_review=meta)
            p = h.child / "agents" / uid / "result.json"
            original = json.loads(json.loads(p.read_bytes())["result"])
            coverage = ["candidate/code.py", "evidence/report.json"]
            from test_forge_review_windows import clear_fixture
            clear_fixture(p.parent, dict(original, subject_sha256=sub, coverage=coverage))
        def late(*args):
            (unit / "stop-request.json").touch()
            return tested
        with patch("forge_battery.status", return_value=tested) as verify:
            initial = forge_review.status(ROOT, RID)
            self.assertTrue(initial["tested_and_reviewed"], initial)
            verify.assert_called_once_with(ROOT, RID)
            verify.side_effect = late
            stopped = forge_review.status(ROOT, RID)
            self.assertTrue(stopped["verification"]["qualified"])
            self.assertEqual("unknown", stopped["critics"][0]["execution"])
            self.assertFalse(stopped["tested_and_reviewed"])

    def _eighth_damage(self, mode):
        h, event, unit = self._eighth_review()
        self.named(h, CHILD, CRITICS[0])
        marker = h.marker
        good = json.loads(marker.read_bytes())
        self.assertEqual(0, forge_review.tick())
        if mode == "hot":
            marker.write_text("{")
        else:
            forge_review._OBSERVED.clear()
            if mode == "key":
                change(marker, event_key="not this review")
            elif mode == "duplicate":
                marker.write_text('{"schema":0,' + json.dumps(good)[1:])
            elif mode == "types":
                bad = json.loads(marker.read_bytes())
                bad["outcome"]["critics"][0]["report"]["findings"] = False
                save(marker, bad)
            else:
                marker.write_text("null")
        self.assertFalse(receipts.resolve(h.base, event)["verified"])
        if mode == "retry":
            with patch.object(events, "emit", return_value=None):
                self.assertEqual(0, forge_review.tick())
            self.assertFalse(receipts.resolve(h.base, event)["verified"])
        if mode == "stop":
            (unit / "stop-request.json").touch()
            self.assertEqual(0, forge_review.tick())
            self.assertEqual("null", marker.read_text())
            save(unit / "stop.json", dict(state="settled",
                 result_sha256=fixtures.sha((unit / "result.json").read_bytes())))
        forge_review.tick()
        self.assertTrue(receipts.resolve(h.base, event)["verified"])
        self.assertEqual(good, json.loads(marker.read_bytes()))
        self.assertEqual(0, forge_review.tick())
        forge_review._OBSERVED.clear()
        self.assertEqual(0, forge_review.tick())
        pending, = events.forge_publications(set())
        self.assertEqual(event["dedup_key"], pending["dedup_key"])
        self.restart(h)
        self.assertEqual(1, len(h.voices))
        self.assertFalse(h.row()["waits"])

    def test_eighth_marker_torn_warm(self):
        self._eighth_damage("hot")

    def test_eighth_marker_wrong_key_cold(self):
        self._eighth_damage("key")

    def test_eighth_marker_wrong_outcome(self):
        self._eighth_damage("types")

    def test_eighth_marker_duplicate(self):
        self._eighth_damage("duplicate")

    def test_eighth_marker_retry(self):
        self._eighth_damage("retry")

    def test_eighth_marker_waits_for_stop(self):
        self._eighth_damage("stop")

    def test_eighth_marker_reuses_pending_event(self):
        h, event, _ = self._eighth_review()
        events.emit(event["kind"], event["source"], payload=event["payload"], dedup_key=event["dedup_key"])
        h.marker.write_bytes(b"")
        with patch.object(events, "emit", side_effect=AssertionError("duplicate publication")):
            forge_review.tick()
        self.assertTrue(receipts.resolve(h.base, event)["verified"])

    def test_eighth_no_repair_through_redirect(self):
        h, _, _ = self._eighth_review()
        folder = h.marker.parent
        target = h.base / "redirect"
        folder.rename(target)
        (target / h.marker.name).unlink()
        folder.symlink_to(target, target_is_directory=True)
        self.assertEqual(0, forge_review.tick())
        self.assertFalse(list(target.iterdir()) or events.forge_publications(set()))

    def _eighth_inventory(self, selected):
        h = self.acceptance()
        folder = h.source / "nested"
        folder.mkdir()
        (folder / "app.py").write_bytes(b"pass")
        self.assertTrue(forge_review.inventory(h.source, selected)["nested/app.py"]["exists"])
        scan = os.scandir
        def denied(path):
            if os.fspath(path) == os.fspath(folder):
                raise PermissionError("unreadable subtree")
            return scan(path)
        with patch.object(os, "scandir", denied):
            with self.assertRaises((OSError, ValueError)):
                forge_review.inventory(h.source, selected)
        (folder / "app.py").unlink()
        self.assertFalse(forge_review.inventory(h.source, ["nested/app.py"])["nested/app.py"]["exists"])

    def test_eighth_walk_complete(self):
        self._eighth_inventory(None)

    def test_eighth_walk_selected(self):
        self._eighth_inventory(["nested/app.py"])

    def test_eighth_no_false_absence_for_present_path(self):
        h = self.acceptance()
        (h.source / ".env").write_bytes(b"synthetic")
        for name in (".env", "."):
            with self.assertRaises(ValueError):
                forge_review.inventory(h.source, [name])

    def _ninth_consumed(self, ack, *, compact=False, lost=False):
        h, event, _ = self._eighth_review()
        posted = events.emit(event["kind"], event["source"], payload=event["payload"],
                             dedup_key=event["dedup_key"])
        if ack == "exact":
            self.assertTrue(events.mark_forge_publications([posted["id"]], observed={posted["id"]: posted}))
        else:
            events.mark_delivered([posted["dedup_key"]])
        self.assertFalse(events.forge_publications(set()))
        if compact:
            for i in range(6):
                events.emit("other", "fixture", dedup_key="fixture-" + str(i))
            with patch.object(events, "KEEP", 1):
                events.compact()
            self.assertNotIn(posted["id"], events.JOURNAL.read_text())
        prior = events.JOURNAL.read_bytes()
        if lost:
            h.marker.unlink()
        else:
            h.marker.write_bytes(b"{")
        forge_review._OBSERVED.clear()
        with patch.object(events, "emit", side_effect=AssertionError("duplicate journal row")):
            forge_review.tick()
            self.assertTrue(receipts.resolve(h.base, event)["verified"])
            forge_review._OBSERVED.clear()
            self.assertEqual(0, forge_review.tick())
        self.assertEqual(prior, events.JOURNAL.read_bytes())
        self.assertFalse(events.forge_publications(set()))

    def test_ninth_acknowledged_exact(self):
        self._ninth_consumed("exact")

    def test_ninth_acknowledged_ordinary(self):
        self._ninth_consumed("ordinary", lost=True)

    def test_ninth_compacted_exact(self):
        self._ninth_consumed("exact", compact=True, lost=True)

    def test_ninth_compacted_ordinary(self):
        self._ninth_consumed("ordinary", compact=True)

    def test_ninth_wrong_payload_does_not_attest(self):
        h, event, _ = self._eighth_review()
        posted = events.emit(event["kind"], event["source"], payload=dict(event["payload"], verdict="findings"),
                             dedup_key=event["dedup_key"])
        events.mark_forge_publications([posted["id"]])
        h.marker.unlink()
        self.assertEqual(1, forge_review.tick())
        pending, = events.forge_publications(set())
        self.assertEqual("clear", pending["payload"]["verdict"])
        self.assertTrue(receipts.resolve(h.base, pending)["verified"])

    def test_ninth_unreadable_journal_cannot_authorize_replay(self):
        h, event, _ = self._eighth_review()
        events.emit(event["kind"], event["source"], payload=event["payload"], dedup_key=event["dedup_key"])
        h.marker.unlink()
        original = type(events.JOURNAL).read_bytes
        def fail(path):
            if path == events.JOURNAL:
                raise PermissionError("read interrupted")
            return original(path)
        before = events.JOURNAL.read_bytes()
        with patch.object(type(events.JOURNAL), "read_bytes", fail):
            self.assertEqual(0, forge_review.tick())
        self.assertEqual(before, events.JOURNAL.read_bytes())
        self.assertFalse(h.marker.exists())
        forge_review.tick()
        self.assertTrue(receipts.resolve(h.base, event)["verified"])

    def _ninth_absence(self, case):
        h, event, _ = self._eighth_review()
        missing = h.review / "candidate/missing"
        path = missing / "sub.py"
        if case == "file":
            missing.write_bytes(b"file")
        elif case == "link":
            other = h.review / "candidate/other"
            other.mkdir()
            missing.symlink_to(other, target_is_directory=True)
        else:
            missing.mkdir()
        with contextlib.ExitStack() as stack:
            if case in ("io", "access"):
                original, exists = type(path).lstat, type(path).exists
                def deny(p):
                    if p == path:
                        raise (PermissionError if case == "access" else OSError)("metadata unavailable")
                    return original(p)
                # Emulate exists() swallowing stat errors even on earlier Python.
                stack.enter_context(patch.object(type(path), "exists", lambda p: False if p == path else exists(p)))
                stack.enter_context(patch.object(type(path), "lstat", deny))
            self.assertFalse(receipts.resolve(h.base, event)["verified"])
            with self.assertRaises((OSError, ValueError)):
                forge_review.status(ROOT, RID)
            with self.assertRaises((OSError, ValueError)):
                forge_review.validate_snapshot(h.review, event["payload"]["subject_sha256"])

    def test_ninth_absence_io(self):
        self._ninth_absence("io")

    def test_ninth_absence_access(self):
        self._ninth_absence("access")

    def test_ninth_absence_file_parent(self):
        self._ninth_absence("file")

    def test_ninth_absence_linked_parent(self):
        self._ninth_absence("link")

    def _ninth_native(self):
        import forge_verify
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        where = h.tasks / STAND / "verifications" / VID
        change(where / "request.json", verification_custody="check-tree-v1")
        (where / "result.json").unlink()
        (where / "stop-request.json").touch()
        with patch.object(forge_verify, "CommandProcess", side_effect=AssertionError("unexpected spawn")):
            self.assertEqual(1, forge_verify.run(where / "request.json"))
        return h, where

    def test_ninth_native_stop_exact_writer(self):
        h, where = self._ninth_native()
        sha = fixtures.sha((where / "result.json").read_bytes())
        self.assertEqual(sha, json.loads((where / "stop.json").read_bytes()).get("result_sha256"))
        fact = receipts.recover(h.base, STAND, VID)
        self.assertTrue(fact["verified"], fact)
        self.assertTrue(Outcome.read(fact).can_finish_wait)
        self.assertFalse(Outcome.read(fact).can_prove_criterion or Outcome.read(fact).can_release_pause)

    def test_ninth_status_only_legacy_does_not_attest(self):
        h, where = self._ninth_native()
        save(where / "stop.json", dict(state="settled", result_status="stopped"))
        self.assertFalse(receipts.recover(h.base, STAND, VID)["verified"])

    def test_ninth_native_stop_changed_bytes(self):
        h, where = self._ninth_native()
        target = self.named(h, STAND, VID)
        h.choice("defer", resume_on=target)
        prior = (where / "result.json").read_bytes()
        (where / "result.json").write_bytes(prior + b"\n")
        self.assertFalse(receipts.recover(h.base, STAND, VID)["verified"])
        h.pump()
        self.assertIn(target, h.row()["waits"])
        (where / "result.json").write_bytes(prior)
        self.restart(h)
        self.assertFalse(h.row()["waits"] or h.voices)
        self.assertEqual("deferred", h.row()["author_phase"])

    def test_ninth_stop_reconciliation_preserves_bound_digest(self):
        h, where = self._ninth_native()
        sha = fixtures.sha((where / "result.json").read_bytes())
        change(where / "stop.json", result_sha256=sha)
        prior = (where / "stop.json").read_bytes()
        change(where / "result.json", finished="T2")
        with patch.object(forge, "_writer_ended", return_value=True), patch.object(
                forge, "_mutation_lock", return_value=contextlib.nullcontext()):
            self.assertFalse(forge_verify_remote.reconcile_dead_supervisor(forge, where))
        self.assertEqual(prior, (where / "stop.json").read_bytes())
        self.assertFalse(receipts.recover(h.base, STAND, VID)["verified"])

    def _tenth_poll(self):
        h = self.worker_case()
        event = h.worker()
        h.wait()
        h.manager.create(h.owner, "caller")
        h.manager.transition(h.owner.run_id, "running")
        args = dict(action="poll", task_id=ROOT, agent_id=WORKER)
        return h, args, event

    def test_tenth_swapped_worker_cannot_finish(self):
        h, args, _ = self._tenth_poll()
        original = forge.agent
        rendered = []
        def switch(*a, **kw):
            rendered.append(original(*a, **kw))
            unit = h.tasks / ROOT / "agents" / WORKER
            sha = change(unit / "result.json", result="not presented", generation="b"*32)
            change(unit / "checkpoint.json", result_sha256=sha, generation="b"*32)
            return rendered[-1]
        with patch.object(forge, "agent", switch), helpers.bound(h.owner, "coding_agent", args, "poll"):
            text = agent.tool_coding_agent(**args)
        self.assertEqual(1, len(rendered))
        self.assertNotIn("not presented", text)
        current = receipts.recover(h.base, ROOT, WORKER)
        self.assertTrue(Outcome.read(current).can_prove_criterion)
        h.input(h.owner.run_id, [dict(role="tool", tool_call_id="poll", content=text)])
        ret.sync_polls(h.base, ROOT, h.manager)
        key = current["key"]
        answer = h.choice("finish", results=[key], checks=[dict(key=key, detail="seen?")])
        self.assertEqual("active", h.row()["author_phase"], answer)
        self.assertFalse(h.row()["results"].get(key, {}).get("shown"))
        self.assertEqual(rendered[0], text)

    def test_tenth_old_worker_view(self):
        h, args, _ = self._tenth_poll()
        old = forge.agent(**args)
        h.worker(revision="b")
        with patch.object(forge, "agent", return_value=old), helpers.bound(
                h.owner, "coding_agent", args, "old"):
            self.assertEqual(old, agent.tool_coding_agent(**args))
        self.assertFalse(h.row()["results"])

    def test_tenth_worker_body_must_match(self):
        h, args, _ = self._tenth_poll()
        body, tail = forge.agent(**args).split("\n--- worker log ---\n", 1)
        view = json.loads(body)
        self.assertEqual("ok", view["result"])
        view["result"] = "unrelated"
        text = json.dumps(view) + "\n--- worker log ---\n" + tail
        with patch.object(forge, "agent", return_value=text), helpers.bound(
                h.owner, "coding_agent", args, "tampered"):
            self.assertEqual(text, agent.tool_coding_agent(**args))
        self.assertFalse(h.row()["results"])

    def test_tenth_worker_truncation(self):
        h, args, _ = self._tenth_poll()
        unit = h.tasks / ROOT / "agents" / WORKER
        sha = change(unit / "result.json", result="x"*21000)
        change(unit / "checkpoint.json", result_sha256=sha)
        with helpers.bound(h.owner, "coding_agent", args, "truncated"):
            text = agent.tool_coding_agent(**args)
        self.assertIn("view_truncated", text)
        self.assertNotIn("linked-result:", text)
        self.assertFalse(h.row()["results"])

    def _tenth_input(self, mode):
        h, args, event = self._tenth_poll()
        with helpers.bound(h.owner, "coding_agent", args, "poll"):
            text = agent.tool_coding_agent(**args)
        self.assertIn("linked-result:", text)
        marker = next(line for line in text.splitlines() if line.startswith("linked-result:"))
        content = {"marker":marker, "modified":"other\n" + text, "changed":text.replace('"ok"', '"different"'),
                   "exact":text, "duplicate":text, "wrong_role":text}[mode]
        messages = [dict(role="tool", tool_call_id="poll", content=content)]
        if mode == "duplicate":
            messages.append(dict(role="tool", tool_call_id="poll", content="second"))
        if mode == "wrong_role":
            messages = [dict(role="assistant", content=[dict(type="tool_result",
                             tool_use_id="poll", content=content)])]
        h.input(h.owner.run_id, messages)
        ret.sync_polls(h.base, ROOT, h.manager)
        item, = h.row()["results"].values()
        self.assertEqual(mode=="exact", bool(item["shown"]))
        self.assertEqual(mode=="exact", bool(item.get("settled")))

    def test_tenth_marker_only(self):
        self._tenth_input("marker")

    def test_tenth_extra_text(self):
        self._tenth_input("modified")

    def test_tenth_edited_response(self):
        self._tenth_input("changed")

    def test_tenth_duplicate_tool_id(self):
        self._tenth_input("duplicate")

    def test_tenth_wrong_role(self):
        self._tenth_input("wrong_role")

    def test_tenth_exact_poll(self):
        self._tenth_input("exact")

    def test_tenth_swapped_review(self):
        h, event, _ = self._eighth_review()
        args = dict(task_id=ROOT, action="status", review_id=RID)
        def switch(*a, **kw):
            previous = json.dumps(forge_review.status(ROOT, RID), ensure_ascii=False)
            fixtures.ReceiptTest.review_event(h, verdict="findings")
            return previous
        with patch.object(forge_review, "command", switch), helpers.bound(h.owner, "coding_review", args, "r"):
            text = agent.tool_coding_review(**args)
        self.assertEqual("findings", receipts.review_status(h.base, ROOT, RID)["verdict"])
        self.assertNotIn("linked-result:", text)
        self.assertFalse(h.row()["results"])

    def test_tenth_single_critic_is_not_whole_review(self):
        h, event, unit = self._eighth_review()
        args = dict(task_id=CHILD, action="poll", agent_id=CRITICS[0])
        text = (unit/"result.json").read_text()
        with patch.object(forge, "agent", return_value=text), helpers.bound(h.owner, "coding_agent", args, "r"):
            self.assertEqual(text, agent.tool_coding_agent(**args))
        self.assertFalse(h.row()["results"])

    def _tenth_verification(self, mode):
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        args = dict(task_id=STAND, action="poll", verification_id=VID)
        path = h.tasks / STAND / "verifications" / VID / "result.json"
        def render(*a, **kw):
            result = json.loads(path.read_bytes())
            if mode == "new":
                save(path, dict(status="error", finished="T2", error="new error"))
            if mode == "old":
                result["status"] = "failed"
            if mode == "report":
                for p in ("report.json", "evidence/report.json"):
                    change(h.review/"verification"/p, tests_observed=4)
            return json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        with patch.object(forge, "verify", render), helpers.bound(h.owner, "coding_verify", args, "v"):
            text = agent.tool_coding_verify(**args)
        self.assertTrue(receipts.recover(h.base, STAND, VID)["verified"])
        self.assertEqual(mode == "same", "linked-result:" in text)
        self.assertEqual(mode == "same", bool(h.row()["results"]))

    def test_tenth_swapped_verify(self):
        self._tenth_verification("new")

    def test_tenth_changed_report(self):
        self._tenth_verification("report")

    def test_tenth_foreign_view(self):
        self._tenth_verification("old")

    def test_tenth_exact_verify(self):
        self._tenth_verification("same")

    def _tenth_unsettled(self, state):
        h = self.worker_case()
        event = h.worker()
        h.wait()
        h.emit(event)
        work.observe(h.base, receipts.resolve(h.base, event))
        claim = h.reserve()
        rid = claim["run_id"]
        ctx = run_context.RunContext.create(run_id=rid, goal=claim["goal"],
                  kind="task_window", principal_id="praxis:self", scope="owner")
        h.manager.create(ctx, "private")
        h.manager.transition(rid, "running")
        h.input(rid, [dict(role="user", content=ret.MARK + claim["bundle"])], claim["wakes"])
        self.assertTrue(ret._proof(h.manager, h.manager._find(rid), claim))
        self.assertEqual("running", ret.capture(h.base, ROOT, h.manager, rid))
        self.assertTrue(h.row()["claim"]["proof"])
        h.manager.transition(rid, "in_doubt")
        self.assertNotIn(state, run_manager.TERMINAL_STATUSES)
        if state == "aborted":
            self.assertNotIn(state, run_context.RUN_STATUSES)
            # Simulate an unsupported legacy reader without admitting a new status.
            old = h.manager.manifest(rid)
            self.enterContext(patch.object(h.manager, "manifest", return_value=dict(old, status=state)))
        self.assertEqual("uncertain", ret.capture(h.base, ROOT, h.manager, rid))
        previous = h.row()
        self.assertTrue(h.choice("reconcile").startswith("[work]"))
        self.assertEqual(previous, h.row())
        h.pump()
        item, = h.row()["results"].values()
        self.assertTrue(item["shown"])
        self.assertFalse(item.get("settled"))
        self.assertEqual(rid, h.row()["claim"]["run_id"])
        self.assertEqual("needs_reconciliation", h.row()["delivery_state"])
        self.assertTrue(events.forge_publications(set()))
        self.assertFalse(h.voices)

    def test_tenth_answer_then_in_doubt(self):
        self._tenth_unsettled("in_doubt")

    def test_tenth_answer_then_unknown_status(self):
        self._tenth_unsettled("aborted")

    def _tenth_corrected_review(self, compact, legacy=False):
        h, event, _ = self._eighth_review()
        key = event["dedup_key"]
        previous = events.emit(event["kind"], event["source"],
                              payload=dict(event["payload"], verdict="findings"), dedup_key=key)
        if legacy:
            save(events.DELIVERED, dict(delivered={key:1}, attempts={}))
        else:
            events.mark_delivered([key])
        self.assertFalse(events.undelivered(ret.KINDS))
        h.marker.unlink()
        self.assertEqual(1, forge_review.tick())
        if compact:
            for i in range(6):
                events.emit("other", "fixture", dedup_key="other-" + str(i))
            with patch.object(events, "KEEP", 1):
                events.compact()
            self.assertNotIn(previous["id"], events.JOURNAL.read_text())
        pending = events.undelivered(ret.KINDS)
        self.assertEqual(1, len(pending))
        self.assertEqual("clear", pending[0]["payload"]["verdict"])
        self.assertTrue(receipts.resolve(h.base, pending[0])["verified"])
        self.assertEqual(pending, events.forge_publications(set()))
        events.mark_delivered([key])
        self.assertFalse(events.undelivered(ret.KINDS))
        h.marker.unlink()
        forge_review._OBSERVED.clear()
        forge_review.tick()
        self.assertFalse(events.undelivered(ret.KINDS))

    def test_tenth_review_key(self):
        self._tenth_corrected_review(False)

    def test_tenth_review_after_compaction(self):
        self._tenth_corrected_review(True)

    def test_tenth_legacy_review_key(self):
        self._tenth_corrected_review(False, True)

    def test_tenth_legacy_review_compaction(self):
        self._tenth_corrected_review(True, True)

    def _eleventh_legacy(self, field):
        case = edges.Edges("test_review_unknown_needs_matching_publication")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        msg, unit = case._aggregate("unknown")
        self.named(h, CHILD, CRITICS[0])
        change(unit/"request.json", supervisor_pid=99999999, supervisor_started_at="T0")
        (unit/"stop.json").unlink()
        self.assertEqual(1, forge_review.tick())
        current = receipts.recover(h.base, CHILD, CRITICS[0])
        self.assertTrue(current["terminal"], current)
        # Reconstruct a persisted v2 observation from its real provisional marker.
        old = dict(current, source_key=msg["dedup_key"], result_sha=msg["payload"]["outcome_sha256"])
        old.pop("executions")
        old["key"] = receipts._digest(ROOT, "review", RID, old["revision"], old["result_sha"])
        self.assertTrue(receipts.refines(h.base, old, current))
        row = h.row()
        wait = row["waits"].pop(old["target"])
        previous = dict(fact=old, expected=True, muted=False, shown=None, decision="",
                        polls=[], publications={}, wait_goal=wait["wait_goal"])
        if field:
            previous[field] = {"polls":[{"run_id":"old"}], "shown":{"run_id":"old"}}.get(field, "old")
        row["results"][old["key"]] = previous
        work._save(h.base, row, "result", result=old["key"])
        work.observe(h.base, current)
        row = h.row()
        if field:
            self.assertEqual(previous, row["results"][old["key"]])
            self.assertEqual("needs_reconciliation", row["delivery_state"])
            self.assertFalse(h.reserve())
        else:
            self.assertEqual(current["key"], row["results"][old["key"]]["superseded"])
            self.assertTrue(work.eligible(row["results"][current["key"]]))

    def test_eleventh_protect_shown(self):
        self._eleventh_legacy("shown")

    def test_eleventh_protect_settled(self):
        self._eleventh_legacy("settled")

    def test_eleventh_protect_decision(self):
        self._eleventh_legacy("decision")

    def test_eleventh_protect_poll(self):
        self._eleventh_legacy("polls")

    def test_eleventh_unseen_refines(self):
        self._eleventh_legacy("")

    def _eleventh_closed(self, first):
        h = self.worker_case()
        h.record()
        if first:
            h.choice("drop", call="close")
        unit = h.tasks/ROOT/"agents"/WORKER
        sha = change(unit/"result.json", result="corrected")
        change(unit/"checkpoint.json", result_sha256=sha)
        fresh = receipts.recover(h.base, ROOT, WORKER)
        work.observe(h.base, fresh)
        if not first:
            h.choice("drop", call="close")
        before = h.row()
        self.assertIn(before["author_phase"], work.CLOSED)
        self.assertIn("reconciliation", before)
        self.assertIn("select", h.choice("reconcile", call="wrong"))
        result = h.choice("reconcile", call="select", results=[fresh["key"]])
        self.assertEqual("reconcile", json.loads(result)["action"])
        row = h.row()
        self.assertNotIn("reconciliation", row)
        self.assertEqual(before["author_phase"], row["author_phase"])
        self.assertEqual(work.last_decision(before), work.last_decision(row))
        self.assertTrue(row["results"][fresh["key"]]["muted"])
        self.assertIn("closed", h.choice("continue", call="again"))
        self.restart(h)
        self.assertFalse(h.voices)

    def test_eleventh_drop_then_conflict(self):
        self._eleventh_closed(True)

    def test_eleventh_conflict_then_drop(self):
        self._eleventh_closed(False)

    def _eleventh_stop_path(self, name):
        h = self.worker_case()
        control = h.tasks/ROOT/"control.json"
        self.assertTrue(ret._switches_open(h.base, control))
        path = h.base/"memory"/name
        path.parent.mkdir(exist_ok=True)
        path.symlink_to("missing")
        self.assertFalse(ret._switches_open(h.base, control))

    def test_eleventh_dangling_panic(self):
        self._eleventh_stop_path(".panic")

    def test_eleventh_dangling_pause(self):
        self._eleventh_stop_path(".control/autonomy-paused.json")

    def _eleventh_failure(self, status):
        h = self.worker_case()
        h.worker()
        unit = h.tasks/ROOT/"agents"/WORKER
        sha = change(unit/"result.json", status=status)
        change(unit/"checkpoint.json", next_boundary="model_ready", result_sha256=None)
        phase = "stopped" if status == "stopped" else "error"
        save(unit/"progress.json", dict(phase=phase, generation="a"*32, result_sha256=sha))
        self.assertTrue(receipts.recover(h.base, ROOT, WORKER)["terminal"])
        change(unit/"result.json", result="substitution")
        self.assertFalse(receipts.recover(h.base, ROOT, WORKER)["verified"])
        save(unit/"progress.json", dict(phase=phase, generation="a"*32))
        self.assertFalse(receipts.recover(h.base, ROOT, WORKER)["verified"])

    def test_eleventh_stalled_bytes(self):
        self._eleventh_failure("stalled")

    def test_eleventh_error_bytes(self):
        self._eleventh_failure("error")

    def test_eleventh_stopped_bytes(self):
        self._eleventh_failure("stopped")

    def _eleventh_critic(self, mode):
        h, _, unit = self._eighth_review()
        self.assertEqual("clear", forge_review.status(ROOT, RID)["verdict"])
        if mode == "missing":
            (unit/"request.json").unlink()
        elif mode == "wrong":
            change(unit/"request.json", role="worker")
        elif mode == "parent":
            change(h.child/"task.json", coordinator_task_id=CHILD)
        else:
            obj = json.loads((unit/"result.json").read_bytes())
            del obj[mode]
            save(unit/"result.json", obj)
        state = forge_review.status(ROOT, RID)
        self.assertEqual("insufficient", state["verdict"])
        self.assertEqual("insufficient" if mode == "parent" else "clear", state["critics"][1]["verdict"])
        self.assertFalse(receipts.recover(h.base, CHILD, CRITICS[0])["verified"])

    def test_eleventh_missing_request(self):
        self._eleventh_critic("missing")

    def test_eleventh_wrong_request(self):
        self._eleventh_critic("wrong")

    def test_eleventh_wrong_parent(self):
        self._eleventh_critic("parent")

    def test_eleventh_missing_subject(self):
        self._eleventh_critic("subject_sha256")

    def test_eleventh_missing_stamp(self):
        self._eleventh_critic("self_review")

    def test_eleventh_merge_manifest(self):
        folder = self.worker_case().base/"merge"
        for side in "ALB":
            (folder/side).mkdir(parents=True)
            (folder/side/"a.py").write_bytes(b"original")
        def inventory():
            return {side:forge_review.inventory(folder/side) for side in "ALB"}
        original = inventory()
        expected = forge_review.digest(forge_review.encoded(original))
        save(folder/"record.json", dict(inputs=original, input_sha256=expected))
        forge_review.validate_merge(folder, expected)
        (folder/"L/a.py").write_bytes(b"replaced")
        change(folder/"record.json", inputs=inventory())
        with self.assertRaises(ValueError):
            forge_review.validate_merge(folder, expected)

    def _eleventh_archive(self, exact):
        h, event, _ = self._eighth_review()
        def publish(**change):
            return events.emit(event["kind"], event["source"],
                               payload=dict(event["payload"], **change), dedup_key=event["dedup_key"])
        first = publish()
        if exact:
            events.mark_forge_publications([first["id"]])
        else:
            events.mark_delivered([event["dedup_key"]])
        for i in range(6):
            events.emit("other", "fixture", dedup_key=str(i))
        with patch.object(events, "KEEP", 1):
            events.compact()
        self.assertNotIn(first["id"], events.JOURNAL.read_text())
        publish()
        self.assertFalse(events.undelivered(ret.KINDS))
        self.assertFalse(events.forge_publications(set()))
        correction = publish(verdict="findings")
        self.assertEqual([correction["id"]], [e["id"] for e in events.undelivered(ret.KINDS)])

    def test_eleventh_archive_exact(self):
        self._eleventh_archive(True)

    def test_eleventh_archive_ordinary(self):
        self._eleventh_archive(False)

    def _eleventh_corruption(self, raw):
        h, event, _ = self._eighth_review()
        h.marker.write_bytes(b"{")
        events.JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        events.JOURNAL.write_bytes(raw + b"\n")
        unrelated = events.emit("other", "fixture", dedup_key="ordinary")
        self.assertEqual([unrelated["id"]], [e["id"] for e in events.undelivered({"other"})])
        before = events.JOURNAL.read_bytes()
        self.assertEqual(0, forge_review.tick())
        self.assertEqual(before, events.JOURNAL.read_bytes())
        self.assertEqual(b"{", h.marker.read_bytes())

    def test_eleventh_torn_review(self):
        self._eleventh_corruption(b'{"kind":"forge_review_result","ts":1,"data":"\xd0')

    def test_eleventh_invalid_review(self):
        self._eleventh_corruption(b'{"kind":"forge_review_result"}')

    def _eleventh_overview(self, category, state):
        o = ot.Overview("test_empty_and_call_validation")
        o.setUp()
        self.addCleanup(o.doCleanups)
        uid = ov.UNIT[category] + "-00000001"
        directory = o.memory/o.unit(ot.ROOT, category, uid)
        def outcome():
            return ov._units(ov._Files(o.base), ot.ROOT, category)[0]["state"]
        self.assertEqual("done", outcome())
        if state == "request":
            (directory/"stop-request.json").touch()
        else:
            save(directory/"stop.json", dict(state="settled"))
        self.assertEqual("unknown", outcome())
        sha = fixtures.sha((directory/"result.json").read_bytes())
        save(directory/"stop.json", dict(state="settled", result_sha256=sha))
        self.assertEqual("done", outcome())
        change(directory/"result.json", result="changed")
        self.assertEqual("unknown", outcome())

    def test_eleventh_agent_request(self):
        self._eleventh_overview("agents", "request")

    def test_eleventh_process_request(self):
        self._eleventh_overview("processes", "request")

    def test_eleventh_agent_settled(self):
        self._eleventh_overview("agents", "settled")

    def test_eleventh_process_settled(self):
        self._eleventh_overview("processes", "settled")

    def _eleventh_bound_result(self, field):
        h, _, unit = self._eighth_review()
        meta = dict(json.loads((h.child/"task.json").read_bytes())["self_review"], result_identity=True)
        change(h.child/"task.json", self_review=meta)
        for uid in CRITICS:
            directory = h.child/"agents"/uid
            change(directory/"request.json", self_review=meta)
            from test_forge_review_windows import clear_fixture
            clear_fixture(directory, json.loads(json.loads((directory / "result.json").read_bytes())["result"]))
        self.assertEqual("clear", forge_review.status(ROOT, RID)["verdict"])
        result = json.loads((unit/"result.json").read_bytes())
        del result[field]
        save(unit/"result.json", result)
        self.assertEqual("insufficient", forge_review.status(ROOT, RID)["verdict"])
        self.assertEqual("wrong_critic_result", receipts.recover(h.base, CHILD, CRITICS[0])["reason"])

    def test_eleventh_bound_task_id(self):
        self._eleventh_bound_result("task_id")

    def test_eleventh_bound_agent_id(self):
        self._eleventh_bound_result("agent_id")

    def test_eleventh_failed_worker_commit_point(self):
        import forge_worker
        h = self.worker_case()
        folder = h.tasks / ROOT / "agents" / WORKER
        path = folder / "request.json"
        request = dict(id=WORKER, task_id=ROOT, created="T0", role="worker",
                       root=str(h.source), brief="local", max_iters=1)
        save(path, request)
        h.wait()
        save(folder/"result.json", dict(status="running", prior="retained"))
        class Interrupted(BaseException):
            pass
        write = forge_worker._write
        def crash(file, data):
            write(file, data)
            raise Interrupted
        with (patch.object(forge_worker, "_control"), patch.object(forge, "_admission_reason", return_value=""),
              patch.object(forge_worker, "_route_identity", return_value=None),
              patch.object(forge_worker, "_loop", side_effect=RuntimeError("fixture")),
              patch.object(forge_worker, "_write", side_effect=crash),
              patch.object(forge, "release_worker_root")):
            with self.assertRaises(Interrupted):
                forge_worker._run_request(path, request)
        raw = (folder/"result.json").read_bytes()
        self.assertEqual("retained", json.loads(raw)["prior"])
        fact = receipts.recover(h.base, ROOT, WORKER)
        self.assertTrue(fact["terminal"] and fact["forge_status"] == "error", fact)
        self.assertEqual(fixtures.sha(raw), json.loads((folder/"progress.json").read_bytes()).get("result_sha256"))
        self.assertFalse(events.forge_publications(set()))
        self.assertEqual(1, forge.reconcile_subagent_events(force=True))
        self.assertEqual(0, forge.reconcile_subagent_events(force=True))
        self.restart(h)
        self.assertEqual(1, len(h.voices))

    def _twelfth_closed(self, action, *, broken=False):
        h = self.worker_case()
        old = h.record()["fact"]["key"]
        self.restart(h)
        proof = h.row()["results"][old]["shown"]
        self.assertTrue(ret._shown_valid(h.manager, proof))
        if action:
            fields = dict(results=[old], checks=[dict(key=old, detail="read")]) if action == "finish" else {}
            self.assertEqual(action, json.loads(h.choice(action, call="close", **fields))["action"])
        unit = h.tasks / ROOT / "agents" / WORKER
        sha = change(unit/"result.json", result="different bytes")
        change(unit/"checkpoint.json", result_sha256=sha)
        fresh = receipts.recover(h.base, ROOT, WORKER)
        work.observe(h.base, fresh)
        before = h.row()
        self.assertIn("reconciliation", before)
        self.assertIn("not restored", h.choice("reconcile", call="obsolete", results=[old]))
        if broken:
            before["results"][old]["shown"]["output_sha256"] = "0"*64
            work._save(h.base, before, "result", result=old)
        answer = h.choice("reconcile", call="correct", results=[fresh["key"]])
        if not action or broken:
            self.assertIn("cannot replace", answer)
            self.assertIn("reconciliation", h.row())
            return
        self.assertFalse(answer.startswith("[work]"), answer)
        self.assertEqual("reconcile", json.loads(answer)["action"])
        self.restart(h)
        row = h.row()
        self.assertNotIn("reconciliation", row)
        self.assertEqual(before["author_phase"], row["author_phase"])
        self.assertEqual(work.last_decision(before), work.last_decision(row))
        history = row["results"][old]
        self.assertEqual(proof, history["shown"])
        self.assertEqual(before["results"][old]["decision"], history["decision"])
        self.assertEqual(fresh["key"], history["superseded"])
        current = row["results"][fresh["key"]]
        self.assertTrue(current["muted"])
        self.assertFalse(current["shown"] or current["decision"] or current.get("settled"))
        self.assertEqual([proof["run_id"]], h.voices)

    def test_twelfth_drop_shown(self):
        self._twelfth_closed("drop")

    def test_twelfth_finish_shown(self):
        self._twelfth_closed("finish")

    def test_twelfth_keep_active_hold(self):
        self._twelfth_closed("")

    def test_twelfth_require_old_proof(self):
        self._twelfth_closed("drop", broken=True)

    def _twelfth_assignment(self, index, benign=False):
        h, event, _ = self._eighth_review()
        target = self.named(h, CHILD, CRITICS[0])
        request = h.child / "agents" / CRITICS[index] / "request.json"
        raw = request.read_bytes()
        change(request, **(dict(supervisor_pid=27, status="running") if benign else dict(brief="different")))
        if not benign:
            # This case changes the entire assignment, not only one half of its binding.
            from forge_runtime import request_identity
            cp = request.with_name('checkpoint.json')
            prior = cp.read_bytes()
            change(cp, request_sha256=request_identity(json.loads(request.read_bytes())))
        self.restart(h)
        if not benign:
            self.assertIn(target, h.row()["waits"])
            self.assertFalse(h.voices or h.row()["results"])
            self.assertIn("assignment changed", self._twelfth_wait_again(h))
            request.write_bytes(raw)
            cp.write_bytes(prior)
            self.restart(h)
        self.assertNotIn(target, h.row()["waits"])
        self.assertEqual(1, len(h.voices))

    def _twelfth_wait_again(self, h):
        args = dict(kind="wake", goal="Inspect", after_forge_task=CHILD, after_forge_agent=CRITICS[0])
        with helpers.bound(h.ctx, "remind_self", args, "another"):
            return agent.tool_remind_self(**args)

    def test_twelfth_changed_named_critic(self):
        self._twelfth_assignment(0)

    def test_twelfth_changed_other_critic(self):
        self._twelfth_assignment(1)

    def test_twelfth_launch_metadata(self):
        self._twelfth_assignment(1, True)

    def _twelfth_pin(self, at_admission):
        h, event, unit = self._eighth_review()
        import forge_runtime
        assignment = forge_runtime.request_identity(json.loads((unit/"request.json").read_bytes()))
        if at_admission:
            path = h.review/"record.json"
            record = json.loads(path.read_bytes())
            record["units"][0]["assignment_sha256"] = assignment
            save(path, record)
        else:
            change(unit/"checkpoint.json", request_sha256=assignment, task_id=CHILD, unit_id=unit.name)
        self.assertTrue(receipts.resolve(h.base, event)["verified"])
        self.assertEqual("clear", forge_review.status(ROOT, RID)["verdict"])
        change(unit/"request.json", brief="changed after publication")
        self.assertFalse(receipts.resolve(h.base, event)["verified"])
        self.assertNotEqual("clear", forge_review.status(ROOT, RID)["verdict"])

    def test_twelfth_admitted_request(self):
        self._twelfth_pin(True)

    def test_twelfth_checkpoint_request(self):
        self._twelfth_pin(False)

    def _twelfth_battery(self, mode):
        import forge_battery
        import test_forge_battery_server as batteries
        case = batteries.BoundBattery()
        case.setUp()
        self.addCleanup(case.doCleanups)
        vid, _ = case.execute()  # one test on a private two-file project
        bound = forge_battery.bind(case.tid, case.rid, vid, case.plan["candidate_sha256"])
        self.assertTrue(bound["qualified"])
        original = forge_review._review_manifests
        def race(roots, paths=None):
            if mode == "race":
                (roots["candidate"]/"code.py").write_text("answer = 2\n")
            return original(roots, paths)
        def follow():
            return forge_review.prepare(case.tid, previous_review_id=case.rid,
                paths=["code.py"] if mode == "selected" else None)
        with patch.object(forge_review, "_review_manifests", race):
            if mode == "race":
                with self.assertRaises((forge_review.PreflightRefusal, ValueError)):
                    follow()
                return
            value = follow()
        self.assertTrue(value["verification"]["qualified"])
        self.assertEqual("current", value["current_eligibility"])
        directory, record = forge_review._record(case.tid, value["id"])
        if mode == "selected":
            (case.root/"test_candidate.py").write_text("other = 1\n")
        else:
            # Simulate an old snapshot built across that race, with its own valid SHA.
            for folder in (case.root, directory/"candidate"):
                (folder/"code.py").write_text("answer = 2\n")
            subject = json.loads((directory/"subject.json").read_bytes())
            subject["manifests"]["candidate"] = forge_review.inventory(directory/"candidate")
            raw = forge_review.encoded(subject)
            (directory/"subject.json").write_bytes(raw)
            change(directory/"record.json", subject_sha256=forge_review.digest(raw))
        with patch.object(forge_review, "_critic_outcome", return_value=(dict(critics=[], verdict="clear"), [])):
            status = forge_review.status(case.tid, value["id"])
        self.assertFalse(status["tested_and_reviewed"])
        self.assertIn("verification", status["stale_sources"])

    def test_twelfth_battery_changed_before_freeze(self):
        self._twelfth_battery("race")

    def test_twelfth_battery_legacy_mismatch(self):
        self._twelfth_battery("legacy")

    def test_twelfth_battery_selected_other_file_changed(self):
        self._twelfth_battery("selected")

    def _twelfth_shape(self, file_side, choose, replacement=False):
        import test_forge_wave2_server as fixtures2
        import forge_review_worker as worker
        c = fixtures2.ServerWave2()
        c.setUp()
        self.addCleanup(c.doCleanups)
        dirs = {k:c.base/k for k in "ALB"}
        for root in dirs.values():
            root.mkdir()
        (dirs[file_side]/"x").write_text("file")
        tree_side = "L" if file_side == "B" else "B"
        child = "x/z/y" if replacement else "x/y"
        (dirs[tree_side]/child).parent.mkdir(parents=True)
        (dirs[tree_side]/child).write_text("deep")
        (dirs[tree_side]/"xy").write_text("independent")
        if replacement:
            (dirs["A"]/"x").write_text("old")
        value = forge_review.prepare_merge(c.tid, *dirs.values())
        folder, rec = forge_review._record(c.tid, value["id"])
        self.assertEqual(["x", child], rec["conflicts"])
        self.assertEqual("independent", (folder/"M/xy").read_text())
        tid = "code-44556677"
        forge.source_update_task(tid, str(folder), rec["plan_id"], rec["input_sha256"], worker.__file__)
        unit = forge._unit_dir(tid, "agents", "agent-11223344")
        req = dict(id=unit.name, task_id=tid, root=str(folder), role="worker", status="running",
                   _verified_request_path=str(unit/"request.json"), source_update=forge.get(tid)["source_update"])
        forge._atomic_json(unit/"request.json", req)
        adapter = worker.MergeAdapter()
        adapter.prepare(None, req)
        def dispatch(action, **kw):
            adapter.dispatch(req, "merge_source", dict(action=action, expected_input_sha256=rec["input_sha256"],
                             expected_candidate_sha256=forge_review.candidate_signature(folder), **kw))
        with self.assertRaisesRegex(ValueError, "unresolved"):
            dispatch("finish")
        pick, omit = ("x", child) if choose == file_side else (child, "x")
        dispatch("resolve", path=omit, exists=False, reason="reject conflicting shape")
        dispatch("resolve", path=pick, source_side=choose, reason="keep chosen side")
        dispatch("finish")
        self.assertEqual((dirs[choose]/pick).read_bytes(), (folder/"M"/pick).read_bytes())
        self.assertEqual({pick, "xy"}, set(forge_review.inventory(folder/"M")))

    def test_twelfth_file_over_directory(self):
        self._twelfth_shape("L", "L")

    def test_twelfth_directory_over_file(self):
        self._twelfth_shape("B", "L")

    def test_twelfth_replaced_parent_modified(self):
        self._twelfth_shape("L", "B", True)

    def _twelfth_line(self, mode):
        h, event, _ = self._eighth_review()
        h.marker.unlink()
        for i in range(6):
            events.emit("other", "fixture", dedup_key=str(i))
        ev = events.emit(event["kind"], event["source"], event["payload"], dedup_key=event["dedup_key"])
        path = events.JOURNAL
        self.assertTrue(path.read_bytes().endswith(b"}\n"))
        path.write_bytes(path.read_bytes()[:-1])
        if mode == "append":
            other = events.emit("other", "fixture", dedup_key="later")
            self.assertIn(other["id"], [e["id"] for e in events.undelivered({"other"})])
        before = path.read_bytes()
        if mode == "compact":
            with patch.object(events, "KEEP", 1):
                events.compact()
            self.assertEqual(before, path.read_bytes())
        self.assertEqual(0, forge_review.tick())
        self.assertFalse(h.marker.exists())
        self.assertNotIn(ev["id"], [e["id"] for e in events.forge_publications(set())])

    def test_twelfth_missing_lf_marker(self):
        self._twelfth_line("marker")

    def test_twelfth_missing_lf_compact(self):
        self._twelfth_line("compact")

    def test_twelfth_missing_lf_append(self):
        self._twelfth_line("append")


    def test_fourteenth_real_verify_returns_before_bind_and_poll_proves_report(self):
        import forge_battery
        # A first import of the server fixtures sets TELEGRAM_SESSION. Isolate
        # that bootstrap, not the test: keep the environment leak guard active.
        with patch.dict(os.environ):
            import test_forge_battery_server as battery
        new_id = forge._id
        h = helpers.Work("test_actual_worker_event_and_repair_return_once")
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.assertIn("linked-", h.start())
        (h.source / "test_example.py").write_text(
            "import unittest\nclass Actual(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n")
        self.enterContext(patch.object(forge, "_id", new_id))
        self.enterContext(patch.object(forge, "STATE_DIR", h.memory/".forge"))
        rid = forge_review.prepare(ROOT)["id"]
        actual = battery.BoundBattery()
        actual.plan = plan = forge_battery.prepare(ROOT, rid)
        vid, unit = actual.execute()
        stand = plan["task_id"]
        folder = h.tasks/ROOT/"reviews"/rid/"verification"
        self.assertFalse((folder/"report.json").exists())
        self.assertFalse((folder/"evidence/report.json").exists())
        args = dict(kind="wake", goal="Inspect", after_forge_task=stand, after_forge_agent=vid)
        with helpers.bound(h.ctx, "remind_self", args, "wait-real"):
            target = json.loads(agent.tool_remind_self(**args))["target"]
        h.choice("defer", resume_on=target)
        h.manager = run_manager.RunManager(h.base)
        h.pump()
        h.pump()
        self.assertEqual(len(h.voices), 1, h.row()["waits"])
        first, = h.row()["results"]
        item = h.row()["results"][first]
        self.assertTrue(item["shown"])
        self.assertEqual(item["fact"]["status"], "passed_unbound")
        self.assertFalse(item["fact"]["can_prove_criterion"])
        self.assertEqual(item["fact"]["result_sha"], fixtures.sha((unit/"result.json").read_bytes()))
        self.assertIn("failed evidence", h.choice("finish", call="early", results=[first],
                      checks=[dict(key=first, detail="no report")]))
        self.assertTrue(forge_battery.bind(ROOT, rid, vid, plan["candidate_sha256"])["qualified"])
        h.pump()
        self.assertEqual(len(h.voices), 1)
        self.assertEqual(h.row()["results"], {first:item})
        ctx = h.owner
        h.manager.create(ctx, "read actual bound report")
        h.manager.transition(ctx.run_id, "running")
        args = dict(task_id=stand, action="poll", verification_id=vid)
        with helpers.bound(ctx, "coding_verify", args, "actual-poll"):
            out = agent.tool_coding_verify(**args)
        self.assertIn("linked-result:", out)
        second = receipts.recover(h.base, stand, vid)["key"]
        self.assertNotEqual(first, second)
        self.assertFalse(h.row()["results"][second]["shown"])
        h.input(ctx.run_id, [dict(role="tool", tool_call_id="actual-poll", content=out)])
        ret.sync_polls(h.base, ROOT, h.manager)
        self.assertEqual(h.row()["results"][second]["shown"]["run_id"], ctx.run_id)
        decision = h.choice("finish", call="two", results=[first, second],
                            checks=[dict(key=second, detail="bound log")])
        self.assertIn('"phase": "done"', decision)
        h.pump()
        self.assertEqual(len(h.voices), 1)

    def test_fourteenth_damaged_review_cannot_hold_another_tick(self):
        h, left, _ = self._eighth_review()
        h.marker.unlink()
        # Use a second real subject and child under the same journal.
        import types
        rid, child = "review-aaaabbbbccccdddd", "code-bbaa7711"
        other = types.SimpleNamespace(review=h.tasks/ROOT/"reviews"/rid, child=h.tasks/child)
        with patch.object(fixtures, "RID", rid), patch.object(fixtures, "CHILD", child):
            right = fixtures.ReceiptTest.review_event(other, verdict="clear")
        other.marker.unlink()
        events.emit(left["kind"], left["source"], left["payload"], dedup_key=left["dedup_key"])
        raw = events.JOURNAL.read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        events.JOURNAL.write_bytes(raw[:-1])
        with patch.dict(os.environ, PRAXIS_LINKED_WORK="", PRAXIS_WORK_OVERVIEW=""):
            self.assertEqual(1, forge_review.tick())
            self.assertEqual(0, forge_review.tick())
        self.assertTrue(other.marker.exists())
        self.assertFalse(h.marker.exists())
        self.assertEqual([e["dedup_key"] for e in events.forge_publications(set())], [right["dedup_key"]])
        with self.assertRaises(ValueError):
            events._read_journal(strict=True)


    def _fourteenth_exit(self):
        h = self.acceptance()
        fixtures.ReceiptTest.verification(h)
        folder = h.review/"verification"
        (folder/"evidence/report.json").unlink()
        unit = h.tasks/STAND/"verifications"/VID
        good = dict(id="c1", command="tests", status="passed", exit=0,
                    custody=dict(spawned=True, group_exit_verified=True))
        sha = change(unit/"result.json", finished="T1", passed=1, skipped=0, failed=0, checks=[good])
        change(folder/"report.json", result_sha256=sha)
        args = dict(kind="wake", goal="Inspect", after_forge_task=STAND, after_forge_agent=VID)
        with helpers.bound(h.ctx, "remind_self", args, "wait-half"):
            target = json.loads(agent.tool_remind_self(**args))["target"]
        self.assertIn("deferred", h.choice("defer", resume_on=target))
        return h, folder, unit

    def test_fourteenth_half_written_bind_is_only_an_exit(self):
        h, folder, unit = self._fourteenth_exit()
        self.assertFalse(receipts.recover(h.base, STAND, VID)["verified"])
        h.pump()
        h.pump()
        self.assertEqual(len(h.voices), 1)
        exit_row, = h.row()["results"].values()
        self.assertTrue(exit_row["shown"])
        self.assertFalse(exit_row["fact"]["can_prove_criterion"])
        self.assertEqual("passed_unbound", exit_row["fact"]["status"])

    def test_fourteenth_binding_during_render_cannot_steal_the_poll(self):
        h, folder, unit = self._fourteenth_exit()
        fact, valid = receipts.prepare_poll(h.base, STAND, VID, "coding_verify")
        text = json.dumps(json.loads((unit/"result.json").read_bytes()), ensure_ascii=False, indent=2)+"\n"
        self.assertEqual(fact["status"], "passed_unbound")
        self.assertTrue(valid(text))
        (folder/"evidence/report.json").write_bytes((folder/"report.json").read_bytes())
        self.assertFalse(valid(text))
        bound = receipts.recover(h.base, STAND, VID)
        self.assertTrue(bound["can_prove_criterion"])
        work.observe(h.base, bound, inline=dict(marker="pending"))
        work.observe(h.base, fact)
        self.assertEqual(list(h.row()["results"]), [bound["key"]])
        self.assertFalse(h.row().get("reconciliation"))

    def test_fourteenth_changed_exit_cannot_inherit_presentation(self):
        h, folder, unit = self._fourteenth_exit()
        h.pump()
        first, = h.row()["results"]
        replacement = change(unit/"result.json", finished="T2")
        change(folder/"report.json", result_sha256=replacement)
        (folder/"evidence/report.json").write_bytes((folder/"report.json").read_bytes())
        full = receipts.recover(h.base, STAND, VID)
        self.assertNotEqual(first, full["key"])
        work.observe(h.base, full, inline=dict(marker="pending"))
        self.assertTrue(h.row()["reconciliation"])
        self.assertFalse(h.row()["results"][full["key"]]["shown"])
