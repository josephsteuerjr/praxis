"""Offline evidence fixtures. Nothing from a configured Praxis installation."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import work_receipts as receipts


ROOT = "code-12345678"
WORKER = "agent-11223344"
CHILD = "code-23456789"
RID = "review-0123456789abcdef"
CRITICS = ["agent-33445566", "agent-44556677"]
STAND = "code-abcdef01"
VID = "verify-01234567"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode()
    path.write_bytes(raw)
    return sha(raw)


def change(path, **fields):
    return save(path, dict(json.loads(path.read_bytes()), **fields))


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.tasks = self.base / "memory/.forge/tasks"
        self.root = self.tasks / ROOT
        self.unit = self.root / "agents" / WORKER
        self.child = self.tasks / CHILD
        self.review = self.root / "reviews" / RID
        save(self.root / "task.json", dict(id=ROOT, root="/src", run_context=dict(scope="group")))
        self.request = dict(id=WORKER, task_id=ROOT, created="T0", role="worker",
                            root="/src", queued_reason="", brief="Код приватной задачи")
        self.assignment = save(self.unit / "request.json", self.request)
        change(self.unit / "request.json", supervisor_pid=47, status="running", process_identity={"pid": 47})
        self.generation = "a" * 32
        self.result_sha = save(self.unit / "result.json", dict(status="done", finished="T1",
                               generation=self.generation, role="worker", result="Текст результата"))
        save(self.unit / "checkpoint.json", dict(next_boundary="settled", task_id=ROOT, unit_id=WORKER,
             generation=self.generation, request_sha256=self.assignment, result_sha256=self.result_sha))
        self.event = dict(schema="praxis.event.v1", source="forge", kind="subagent_result",
             dedup_key=f"forge:{ROOT}:{WORKER}", payload=dict(schema="praxis.subagent-result.v1",
             task_id=ROOT, agent_id=WORKER, status="succeeded", forge_status="done", role="worker",
             started_at="T0", finished_at="T1", generation=self.generation, result_sha256=self.result_sha))

    def review_event(self, verdict="findings", *, lead=None):
        path = str(self.review)
        frozen = self.review / "candidate/code.py"
        frozen.parent.mkdir(parents=True, exist_ok=True)
        frozen.write_bytes(b"pass\n")
        member = dict(exists=True, sha256=sha(frozen.read_bytes()), size=frozen.stat().st_size,
                      mode=frozen.stat().st_mode & 0o777)
        absent = dict(exists=False, sha256=None, size=0, mode=None)
        subject = dict(schema=1, id=RID, task_id=ROOT, scope="selected paths",
                       manifests={"candidate": {"code.py": member, "missing/sub.py": absent}})
        sub = save(self.review / "subject.json", subject)
        save(self.review / "record.json", dict(schema=1, id=RID, task_id=ROOT, kind="review",
             subject_sha256=sub, review_task_id=CHILD, units=[dict(id=u, status="admitted") for u in CRITICS]))
        meta = dict(schema=1, subject_sha256=sub, root=path)
        save(self.child / "task.json", dict(id=CHILD, root=path, self_review=meta, run_context=None,
             coordinator_task_id=ROOT, coordinator_review_id=RID))
        critics = []
        for uid in CRITICS:
            where = self.child / "agents" / uid
            save(where / "request.json", dict(id=uid, task_id=CHILD, role="reviewer", root=path, self_review=meta))
            report = dict(subject_sha256=sub, verdict=verdict, summary="Отчёт", coverage=["candidate/code.py"])
            extra = {}
            if lead is not None:
                report.update(findings=[], coverage=[])
                extra['review_findings'] = [lead]
            proof = save(where / "result.json", dict(status="done", finished="T1", self_review=True,
                         subject_sha256=sub, result=json.dumps(report), **extra))
            save(where / "review-reads.json", {"candidate/code.py": {"complete": True}})
            if verdict == "clear":
                from test_forge_review_windows import clear_fixture
                report, proof = clear_fixture(where, report)
            critics.append(dict(unit_id=uid, execution="done", result_sha256=proof, verdict=verdict, report=report))
        outcome = dict(review_id=RID, subject_sha256=sub, critics=critics, verdict=verdict)
        digest = canonical(outcome)
        key = f"forge-review:{ROOT}:{RID}:{digest}"
        self.marker = self.review / "completion-events" / (digest + ".json")
        save(self.marker, dict(schema=1, outcome=outcome, event_key=key))
        return dict(schema="praxis.event.v1", kind="forge_review_result", source="forge_review", dedup_key=key,
             payload=dict(schema="praxis.forge-review-result.v1", task_id=ROOT, review_id=RID, subject_sha256=sub,
                          outcome_sha256=digest, verdict=verdict, review_task_id=CHILD, status="observed"))

    def verification(self):
        self.review_event()
        task = self.tasks / STAND
        unit = task / "verifications" / VID
        folder = self.review / "verification"
        log = b"Ran 3 tests"
        path = "/stand"
        manifest = {"code.py": {"sha256": "1" * 64}}
        candidate = canonical(manifest)
        check = dict(id="c1", command="tests")
        plan = dict(schema=1, task_id=STAND, root=path, manifest=manifest,
                    expected_checks=[check], expected_commands=["tests"], candidate_sha256=candidate)
        change(self.review / "record.json", verification=plan)
        save(task / "task.json", dict(id=STAND, root=path, coordinator_task_id=ROOT, coordinator_review_id=RID))
        request = save(unit / "request.json", dict(id=VID, root=path, scope="self", task_id=STAND, checks=[check]))
        result = save(unit / "result.json", dict(status="passed", checks=[dict(check, status="passed", exit=0)]))
        name = "check-000-" + sha(log) + ".txt"
        report = dict(schema=1, candidate_sha256=candidate, verification_task_id=STAND, verification_id=VID,
                      request_sha256=request, result_sha256=result, status="passed", tests_observed=3,
                      logs=[dict(check_id="c1", command="tests", file=name, bytes=len(log), sha256=sha(log))])
        save(folder / "report.json", report)
        save(folder / "evidence/report.json", report)
        self.log = folder / "evidence" / name
        self.log.write_bytes(log)

    def resolve(self, event=None):
        return receipts.resolve(self.base, self.event if event is None else event)

    def unverified(self, answer):
        self.assertFalse(answer["verified"], answer)
        self.assertFalse(answer["terminal"], answer)
        self.assertEqual(answer["key"], "")
        self.assertTrue(answer["reason"])

    def test_success_and_recovery_agree_without_authority_or_private_data(self):
        wait = receipts.lookup(self.base, ROOT, WORKER)
        self.assertTrue(wait["verified"], wait)
        self.assertFalse(wait["terminal"])
        self.assertEqual(wait["revision"], self.assignment)
        event = self.resolve()
        self.assertTrue(event["terminal"], event)
        self.assertEqual(event["root"], ROOT)
        self.assertEqual(event["target"], wait["target"])
        expected = sha(json.dumps([ROOT, "worker", WORKER, self.assignment, self.result_sha]).encode())
        self.assertEqual(event["key"], expected)
        self.assertEqual(event["key"], self.resolve(dict(self.event, id="other"))["key"])
        self.assertFalse(event["recovered"])
        found = receipts.recover(self.base, ROOT, WORKER)
        self.assertEqual(found["key"], expected)
        self.assertTrue(found["recovered"])
        self.assertEqual(found["event_key"], "")
        self.assertEqual(found["source_key"], event["event_key"])
        self.assertTrue(all((self.base / p).is_file() for p in found["refs"]))
        self.assertNotIn("Текст", str(event))
        self.assertNotIn("приватной", str(found))

    def test_queue_publication_keeps_assignment(self):
        change(self.unit / "request.json", status="queued", queued_reason="waiting")
        self.assertEqual(receipts.lookup(self.base, ROOT, WORKER)["revision"], self.assignment)
        self.unverified(self.resolve())

    def test_next_generation_keeps_transport_key_but_has_distinct_result(self):
        first = self.resolve()
        nxt = "b" * 32
        digest = change(self.unit / "result.json", generation=nxt, finished="T2")
        change(self.unit / "checkpoint.json", generation=nxt, result_sha256=digest)
        self.unverified(self.resolve())
        self.event["payload"].update(finished_at="T2", generation=self.generation)
        self.unverified(self.resolve())
        self.event["payload"].update(generation=nxt, result_sha256=digest)
        second = self.resolve()
        self.assertTrue(second["terminal"])
        self.assertEqual(first["target"], second["target"])
        self.assertEqual(first["event_key"], second["event_key"])
        self.assertNotEqual(first["key"], second["key"])
        self.assertEqual(second["key"], receipts.recover(self.base, ROOT, WORKER)["key"])

    def test_anti_splice_duplicate_agent_id_on_another_task(self):
        other = "code-12121212"
        save(self.tasks / other / "task.json", dict(id=other, root="/src"))
        save(self.tasks / other / "agents" / WORKER / "request.json", self.request)
        self.unverified(receipts.lookup(self.base, other, WORKER))
        change(self.unit / "result.json", task_id=other)
        self.unverified(self.resolve())

    def test_stop_result_digest_disagreement(self):
        save(self.unit / "stop.json", {"state": "settled", "result_sha256": "d" * 64})
        self.unverified(self.resolve())

    def test_stale_generation_and_rewritten_result(self):
        change(self.unit / "checkpoint.json", generation="f" * 32)
        self.unverified(self.resolve())
        change(self.unit / "checkpoint.json", generation=self.generation)
        change(self.unit / "result.json", result="rewritten")
        self.unverified(self.resolve())
        self.unverified(receipts.recover(self.base, ROOT, WORKER))

    def test_ambiguous_stop_and_missing_result(self):
        save(self.unit / "stop.json", {"state": "pending"})
        self.assertEqual(self.resolve()["reason"], "stop_unconfirmed")
        change(self.unit / "stop.json", state="settled")
        (self.unit / "result.json").unlink()
        self.unverified(self.resolve())
        self.assertTrue(receipts.lookup(self.base, ROOT, WORKER)["verified"])

    def test_stalled_is_terminal_failed_and_not_success(self):
        digest = change(self.unit / "result.json", status="stalled")
        change(self.unit / "checkpoint.json", next_boundary="model_ready", result_sha256=None)
        save(self.unit / "progress.json", dict(generation=self.generation, phase="error"))
        self.event["payload"].update(status="failed", forge_status="stalled", result_sha256=digest)
        result = self.resolve()
        self.assertTrue(result["terminal"], result)
        self.assertEqual((result["status"], result["forge_status"]), ("failed", "stalled"))
        change(self.unit / "progress.json", generation="e" * 32)
        self.unverified(self.resolve())

    def test_old_event_wrong_source_or_role(self):
        for field, value in (("role","reviewer"), ("finished_at","old"), ("started_at","old"),
                             ("status","failed"), ("forge_status","error"), ("task_id","../..")):
            self.unverified(self.resolve(dict(self.event, payload=dict(self.event["payload"], **{field:value}))))
        for change_to in (dict(source="other"), dict(dedup_key="wrong"), dict(kind="other"),
                          dict(payload={"clipped":"..."}, recovered=True)):
            self.unverified(self.resolve(dict(self.event, **change_to)))

    def test_lost_overdue_and_task_lost_do_not_settle_even_after_result(self):
        for reason, suffix, raw, status in (("lost", "", "lost", "failed"),
                                           ("overdue", ":overdue", "timed_out", "timeout"),
                                           ("task_lost", ":lost2", "lost", "failed")):
            uid = "task" if reason == "task_lost" else WORKER
            key = f"forge:{ROOT}:{uid}" + suffix
            p = dict(self.event["payload"], agent_id=uid, role="task" if uid=="task" else "worker",
                     forge_status=raw, status=status)
            result = self.resolve(dict(self.event, payload=p, dedup_key=key))
            self.unverified(result)
            self.assertEqual((result["reason"], result["kind"], result["event_key"]), (reason, "signal", key))
        self.assertTrue(self.resolve()["terminal"])

    def test_nested_unit_and_mutated_assignment(self):
        change(self.unit / "request.json", parent_unit_id="agent-33333333")
        self.unverified(receipts.lookup(self.base, ROOT, WORKER))
        change(self.unit / "request.json", parent_unit_id="", brief="different")
        self.unverified(self.resolve())

    def test_review_members_wait_for_same_full_outcome(self):
        raw = self.review_event()
        result = self.resolve(raw)
        self.assertTrue(result["verified"] and result["terminal"], result)
        self.assertEqual(result["unit_id"], CRITICS[0])
        self.assertEqual(result["verdict"], "findings")
        self.assertEqual(result["result_sha"], raw["payload"]["outcome_sha256"])
        for uid in CRITICS:
            wait = receipts.lookup(self.base, CHILD, uid)
            self.assertTrue(wait["verified"], wait)
            self.assertEqual(wait["root"], ROOT)
            self.assertEqual(wait["unit_id"], uid)
            self.assertEqual(wait["target"], result["target"])
            self.assertEqual(receipts.recover(self.base, CHILD, uid)["key"], result["key"])
        for tid, uid in ((CHILD, WORKER), (ROOT, CRITICS[0]), (ROOT, RID)):
            self.unverified(receipts.lookup(self.base, tid, uid))

    def test_orphan_critic_and_spoof_as_direct(self):
        self.review_event()
        self.event["payload"].update(task_id=CHILD, agent_id=CRITICS[0])
        self.event["dedup_key"] = f"forge:{CHILD}:{CRITICS[0]}"
        self.unverified(self.resolve())
        change(self.child / "task.json", coordinator_review_id="review-f000000000000000")
        self.unverified(receipts.lookup(self.base, CHILD, CRITICS[0]))

    def test_missing_or_mutated_marker_then_missing_critic(self):
        event = self.review_event()
        change(self.marker, event_key="other")
        self.unverified(self.resolve(event))
        self.marker.unlink()
        self.unverified(receipts.recover(self.base, CHILD, CRITICS[0]))
        event = self.review_event()
        (self.child / "agents" / CRITICS[-1] / "result.json").unlink()
        self.unverified(self.resolve(event))
        self.unverified(receipts.recover(self.base, CHILD, CRITICS[0]))

    def test_subject_and_member_checks(self):
        event = self.review_event()
        change(self.review / "subject.json", scope="different")
        self.unverified(self.resolve(event))
        self.unverified(receipts.lookup(self.base, CHILD, CRITICS[0]))
        event = self.review_event()
        change(self.review / "record.json", units=[{"id":CRITICS[0]}] * 2)
        self.unverified(self.resolve(event))
        self.unverified(receipts.lookup(self.base, CHILD, CRITICS[0]))
        event = self.review_event()
        change(self.child / "agents" / CRITICS[0] / "request.json", self_review={})
        self.unverified(self.resolve(event))

    def test_wrong_review_receipt(self):
        event = self.review_event()
        for key in ("subject_sha256", "verdict", "review_id", "review_task_id", "outcome_sha256", "status"):
            p = dict(event["payload"], **{key:"other"})
            self.unverified(self.resolve(dict(event, payload=p)))
        self.unverified(self.resolve(dict(event, source="forge")))
        self.unverified(self.resolve(dict(event, dedup_key="other")))

    def test_review_revision_and_missing_clear_reads(self):
        event = self.review_event(verdict="clear")
        result = self.resolve(event)
        self.assertEqual(result["verdict"], "clear")
        unit = self.child / "agents" / CRITICS[0]
        (unit / "review-reads.json").unlink()
        self.assertEqual(self.resolve(event)["verdict"], "clear")
        checkpoint = json.loads((unit / "checkpoint.json").read_bytes())
        ref = checkpoint["review_steps"][1]["input"]
        (unit / "payloads" / (ref["sha256"] + ".txt")).unlink()
        self.unverified(self.resolve(event))
        outcome = self.resolve(self.review_event())
        self.assertEqual(outcome["target"], result["target"])
        self.assertNotEqual(outcome["key"], result["key"])

    def test_verify_never_mistaken_for_review(self):
        self.verification()
        target = receipts.lookup(self.base, STAND, VID)
        self.assertEqual(target["kind"], "verify")
        self.assertFalse(target["terminal"])
        self.assertNotEqual(receipts.lookup(self.base, CHILD, CRITICS[0])["target"], target["target"])
        self.unverified(receipts.lookup(self.base, STAND, CRITICS[0]))
        self.unverified(receipts.lookup(self.base, CHILD, VID))
        receipt = receipts.recover(self.base, STAND, VID)
        self.assertEqual(receipt["target"], target["target"])
        self.assertEqual(receipt["unit_id"], VID)
        self.assertTrue(receipt["verified"] and receipt["terminal"], receipt)
        self.log.write_bytes(b"changed")
        self.unverified(receipts.recover(self.base, STAND, VID))

    def test_skips_or_failures_can_end_a_wait_but_never_prove_success(self):
        self.verification()
        path = self.tasks / STAND / "verifications" / VID / "result.json"
        for status, check, skipped, failed in [("passed_with_skips","timed_out",1,0),
                                                ("failed","failed",0,1)]:
            change(path, status=status, finished="T1", skipped=skipped, failed=failed,
                   checks=[dict(id="c1", command="tests", status=check)])
            result = receipts.recover(self.base, STAND, VID)
            self.assertTrue(result["verified"] and result["terminal"])
            self.assertEqual(status, result["status"])
            change(path, skipped=skipped+1)
            self.unverified(receipts.recover(self.base, STAND, VID))
        change(path, skipped=0, checks=[dict(id="other", command="tests", status="failed")])
        self.unverified(receipts.recover(self.base, STAND, VID))

    def test_verify_wrong_report_or_composition(self):
        self.verification()
        change(self.review / "verification/report.json", verification_task_id=CHILD)
        self.unverified(receipts.recover(self.base, STAND, VID))
        self.verification()
        change(self.tasks / STAND / "task.json", root="/other")
        self.unverified(receipts.lookup(self.base, STAND, VID))

    def test_replaced_verification_binding(self):
        self.verification()
        record = self.review / "record.json"
        verification = json.loads(record.read_bytes())["verification"]
        verification["expected_commands"] = ["different"]
        change(record, verification=verification)
        self.unverified(receipts.recover(self.base, STAND, VID))

    def test_no_files_created_for_unknown_or_malformed(self):
        empty = self.base / "empty"
        self.unverified(receipts.resolve(empty, self.event))
        self.unverified(receipts.recover(empty, ROOT, WORKER))
        self.unverified(receipts.lookup(empty, "../tasks", WORKER))
        self.assertFalse(empty.exists())
        for event in ("bad", {}, [], {"kind":"subagent_result","payload":[]}, {"dedup_key":{}}):
            self.unverified(receipts.resolve(self.base, event))
        (self.unit / "request.json").write_text('{"id":1,"id":2}')
        self.assertEqual(self.resolve()["reason"], "duplicate_field")

    def test_evidence_changed_while_reading(self):
        original = receipts._Reader.finish
        def race(reader):
            change(self.unit / "result.json", status="changed")
            return original(reader)
        with mock.patch.object(receipts._Reader, "finish", race):
            self.assertEqual(self.resolve()["reason"], "source_changed")

    def test_symlink_not_followed(self):
        request = self.unit / "request.json"
        alternate = request.with_name("elsewhere")
        request.rename(alternate)
        try:
            request.symlink_to(alternate)
        except (OSError, NotImplementedError):
            self.skipTest("No local symlink privilege")
        self.assertEqual(self.resolve()["reason"], "redirected_source")
