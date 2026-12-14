"""The observation layer must not modify a review, bind evidence or start a job."""
import hashlib
import json
import unittest
from unittest.mock import patch

import forge
import forge_battery
import forge_review
import test_forge_wave2_server as fixtures


class Activity(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ServerWave2()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.parent = fixture.tid
        self.rid = forge_review.prepare(self.parent)["id"]
        self.folder, self.record = forge_review._record(self.parent, self.rid)
        self.child = "code-11112222"
        self.plan = {"task_id": self.child, "root": str(self.folder/"verification"/"work"),
                     "candidate_sha256": "a"*64, "state": "planned"}
        self.task = {"id": self.child, "root": self.plan["root"], "scope": "self",
                     "coordinator_task_id": self.parent, "coordinator_review_id": self.rid}
        self.link()

    def link(self):
        forge._save_task(self.task)
        forge._atomic_json(self.folder/"record.json", {**self.record, "verification": self.plan})

    def add(self, task, uid, status="failed", tree="", hour=3):
        unit = forge._unit_dir(task, "verifications", uid)
        forge._atomic_json(unit/"request.json", {
            "id": uid, "task_id": task, "root": forge.get(task)["root"],
            "created": f"2026-01-01T{hour:02}:00:00+00:00", "tree_sha": tree})
        forge._atomic_json(unit/"result.json", {
            "status": status, "passed": 2, "failed": 3, "finished": f"2026-01-01T{hour:02}:01:00+00:00"})
        return unit

    def status(self):
        return json.loads(forge_review.command(self.parent, "status", self.rid))

    def test_execution_is_visible_but_never_qualifies_the_subject(self):
        self.add(self.parent, "verify-11111111", tree="b"*40)
        self.add(self.child, "verify-22222222")
        self.add(self.child, "verify-33333333", "passed", hour=4)
        def digest():
            return {p: hashlib.sha256(p.read_bytes()).digest()
                    for p in forge.TASKS_DIR.rglob("*") if p.is_file()}
        before = digest()
        original = forge_review.status(self.parent, self.rid)
        with patch.object(forge_battery, "prepare", side_effect=AssertionError), \
             patch.object(forge_battery, "bind", side_effect=AssertionError), \
             patch.object(forge, "_spawn_runner", side_effect=AssertionError):
            data = self.status()
            activity = data.pop("verification_activity")
            self.assertEqual(data, original)
            self.assertEqual(activity["frozen_subject"]["verification_state"], "not_run")
            self.assertFalse(activity["frozen_subject"]["tested_and_reviewed"])
            self.assertEqual(activity["parent"]["latest"]["requested_tree_sha"], "b"*40)
            self.assertEqual(activity["stand"]["runs"], 2)
            self.assertEqual(activity["stand"]["latest"]["verification_id"], "verify-33333333")
            self.assertIsNone(activity["stand"]["latest"]["requested_tree_sha"])
            output = forge.verify(self.parent, "list")
            for key in ("verify-11111111", self.rid, self.child, "verify-33333333", "04:01:00"):
                self.assertIn(key, output)
        self.assertEqual(before, digest())

    def test_empty_stand_and_no_plan_are_different(self):
        self.assertEqual(self.status()["verification_activity"]["stand"]["runs"], 0)
        forge._atomic_json(self.folder/"record.json", self.record)
        self.assertIsNone(self.status()["verification_activity"]["stand"])
        self.assertEqual(forge.verify(self.parent, "list"), "Матриц проверки нет.")

    def test_wrong_backlink_or_root_never_exposes_unrelated_run(self):
        self.add(self.child, "verify-22222222")
        for field in ("coordinator_task_id", "coordinator_review_id", "root"):
            forge._save_task({**self.task, field: "another"})
            self.assertTrue(self.status()["verification_activity"]["stand"]["unavailable"])
            self.assertNotIn("verify-22222222", forge.verify(self.parent, "list"))
        self.plan["task_id"] = "../outside"
        self.link()
        self.assertTrue(self.status()["verification_activity"]["stand"]["unavailable"])

    def test_unsettled_stop_is_unknown_and_wrong_unit_is_unavailable(self):
        unit = self.add(self.child, "verify-22222222")
        forge._atomic_json(unit/"stop.json", {"state": "unresolved"})
        self.assertEqual(self.status()["verification_activity"]["stand"]["latest"]["status"], "unknown")
        forge._atomic_json(unit/"request.json", {"id": "verify-00000000"})
        self.assertTrue(self.status()["verification_activity"]["stand"]["unavailable"])

    def test_bad_result_fields_cannot_spill_into_parent(self):
        unit = self.add(self.child, "verify-22222222")
        for field in ("passed", "finished", "status", "tree_changed_during_checks"):
            forge._atomic_json(unit/"result.json", {"status": "failed", field: "foreign\ntext"})
            self.assertTrue(self.status()["verification_activity"]["stand"]["unavailable"])
            self.assertNotIn("foreign", forge.verify(self.parent, "list"))
