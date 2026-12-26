"""Run reconciliation census: fixtures use only a private temporary tree."""
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import agenda_runs
from run_manager import EVENT_SCHEMA, SCHEMA, RunManager
from work_overview import _Files


OLD = "2026-02-01T10:00:00Z"
NEW = "2026-12-24T11:00:00Z"
PRIVATE = "secret fixture content never projected"


class AgendaRuns(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.fs = _Files(self.base)
        self.now = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)

    def _row(self, rid, seq, kind="ignored", **data):
        return json.dumps(dict(schema=EVENT_SCHEMA, seq=seq, kind=kind, run_id=rid,
                               at=NEW, **data)).encode() + b"\n"

    def _run(self, rid, bucket="2026-02", status="in_doubt", *, context=None,
             wal=None, cursor=1, **manifest):
        directory = self.base / "memory" / "runs" / bucket / rid
        directory.mkdir(parents=True)
        ctx = dict(run_id=rid, kind="task_window", principal_id="praxis:self", scope="owner",
                   origin_chat_id=None, delivery_chat_id=None, goal=PRIVATE)
        ctx.update(context or {})
        data = dict(schema=SCHEMA, status=status, updated_at=OLD, event_seq=cursor,
                    context=ctx, control={"reason": PRIVATE}, **manifest)
        (directory / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
        (directory / "events.jsonl").write_bytes(self._row(rid, 1, "run_created") if wal is None else wal)
        return directory

    def test_scans_old_and_legacy_buckets_without_bodies_or_run_manager_calls(self):
        directory = self._run("run-20260201T100000000000Z-12345678")
        self._run("imported-run", bucket="older-bucket")
        terminal = self._run("closed-run", status="done")
        directory.joinpath("context.md").write_text(PRIVATE, encoding="utf-8")
        terminal.joinpath("events.jsonl").unlink()
        before = {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        allowed = {"manifest.json", "events.jsonl"}
        real_scan = agenda_runs._scan_file

        def scan(path, signature):
            self.assertIn(path.name, allowed)
            self.assertNotEqual(path, terminal / "events.jsonl")
            return real_scan(path, signature)

        with (patch.object(RunManager, "_manifest_locked", side_effect=AssertionError("writer")),
              patch.object(RunManager, "live_run_ids", side_effect=AssertionError("bulk WAL")),
              patch.object(agenda_runs, "_scan_file", side_effect=scan)):
            items = agenda_runs.collect(self.fs, self.now, {})
        self.assertEqual({i["id"] for i in items}, {directory.name, "imported-run"})
        self.assertEqual({i["group"] for i in items}, {"reconciliation"})
        self.assertEqual({i["at"] for i in items}, {"2026-02-01T10:00:00+00:00"})
        self.assertEqual(self.fs.problems, {})
        self.assertNotIn(PRIVATE, repr(items))
        self.assertEqual(before, {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()})

    def test_window_reads_only_bounded_tail_and_projects_unpublished_transition(self):
        rid = "old-running"
        wal = (self._row(rid, 1, data="X" * (agenda_runs._MAX_WAL_TAIL * 12))
               + self._row(rid, 2, "status_changed", from_status="running", to_status="in_doubt",
                           reason=PRIVATE)
               + self._row(rid, 3, args={"text": PRIVATE}))
        directory = self._run(rid, status="running", wal=wal)
        charged = self.fs.remaining
        item, = agenda_runs.collect(self.fs, self.now, {})
        self.assertEqual(item["status_source"], "wal_tail")
        self.assertEqual(item["at"], "2026-12-24T11:00:00+00:00")
        self.assertFalse(item["partial"])
        self.assertEqual(self.fs.problems, {})
        self.assertNotIn(PRIVATE, repr(item))
        expected = directory.joinpath("manifest.json").stat().st_size + agenda_runs._MAX_WAL_TAIL
        self.assertEqual(charged - self.fs.remaining, expected)
        self.assertEqual(json.loads(directory.joinpath("manifest.json").read_bytes())["status"], "running")

    def test_unpublished_resolution_and_torn_transition_are_distinguished(self):
        self._run("resolved", wal=self._row("resolved", 1) + self._row(
            "resolved", 2, "status_changed", from_status="in_doubt", to_status="paused"))
        rid = "interrupted"
        self._run(rid, wal=self._row(rid, 1) + self._row(
            rid, 2, "status_changed", from_status="in_doubt", to_status="paused").rstrip(b"\n"))
        item, = agenda_runs.collect(self.fs, self.now, {})
        self.assertEqual(item["id"], rid)
        self.assertEqual(item["status_source"], "manifest")
        self.assertTrue(item["partial"])
        self.assertEqual(self.fs.problems, {"runs_wal.torn": 1})

    def test_bad_cursor_and_oversized_tail_retain_only_manifest_doubt(self):
        self._run("gap", wal=self._row("gap", 3, "status_changed", from_status="in_doubt", to_status="paused"))
        self._run("unknown", status="running", wal=self._row("another-run", 2))
        self._run("large", wal=self._row("large", 1, data="X" * (agenda_runs._MAX_WAL_TAIL * 2)))
        items = agenda_runs.collect(self.fs, self.now, {})
        self.assertEqual({i["id"] for i in items}, {"gap", "large"})
        self.assertTrue(all(i["partial"] for i in items))
        self.assertEqual(self.fs.problems, {"runs_wal.invalid": 2, "runs_wal.overflow": 1})

    def test_guard_owned_cancellation_can_reopen_in_wal_only(self):
        rid = "stale-guard"
        wal = (self._row(rid, 1) + self._row(rid, 2, "resume_stale_reopened", previous_status="paused")
               + self._row(rid, 3, "status_changed", from_status="paused", to_status="running")
               + self._row(rid, 4, "status_changed", from_status="running", to_status="in_doubt"))
        self._run(rid, status="cancelled", resume_stale_guard={"phase": "closed"}, wal=wal)
        item, = agenda_runs.collect(self.fs, self.now, {})
        self.assertEqual(item["id"], rid)
        self.assertEqual(item["status_source"], "wal_tail")

    def test_missing_and_linked_wals_cannot_override_manifest(self):
        linked, absent = "linked-wal", "absent-wal"
        symlink = self._run(linked).joinpath("events.jsonl")
        symlink.unlink()
        outside = self.base / "disallowed.jsonl"
        outside.write_bytes(self._row(linked, 2, "status_changed", from_status="in_doubt", to_status="paused"))
        try:
            symlink.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links unavailable")
        self._run(absent).joinpath("events.jsonl").unlink()
        items = agenda_runs.collect(self.fs, self.now, {})
        self.assertEqual({i["id"] for i in items}, {linked, absent})
        self.assertTrue(all(i["partial"] for i in items))
        self.assertEqual(self.fs.problems, {"runs_wal.invalid": 1, "runs_wal.absent": 1})

    def test_only_exact_unique_bilateral_owner_links_are_attached(self):
        self._run("case-run", context={"work_id": "case-1"})
        self._run("forge-run", context={"goal": "forge-event: code-22222222 fixture"})
        self._run("legacy-run", context={"work_id": "card-3", "work_alarm_id": "12345678"})
        self._run("claim-only", context={"work_id": "unrelated"})
        self._run("backlink-only", context={"work_id": "case-1"})
        self._run("ambiguous", context={"work_id": "case-1"})
        self._run("source", context={"work_id": "case-1", "kind": "chat_turn", "origin_chat_id": "9"})
        owners = {
            "case-1": dict(kind="case", group="continue", run_ids=["case-run", "case-run", "source",
                                                                     "claim-only", "ambiguous"]),
            "case-2": dict(kind="case", group="continue", run_ids=["ambiguous"]),
            "card-3": dict(kind="card", group="waiting", run_ids=["legacy-run"]),
            "code-22222222": dict(kind="forge", group="waiting", run_ids=["forge-run"],
                                  _claim_goal='forge-event: code-22222222 fixture'),
        }
        items = agenda_runs.collect(self.fs, self.now, owners)
        self.assertEqual({i["id"] for i in items}, {"claim-only", "backlink-only", "ambiguous", "source"})
        for owner, rid in (("case-1", "case-run"), ("card-3", "legacy-run"), ("code-22222222", "forge-run")):
            self.assertTrue(owners[owner]["reconciliation_required"])
            self.assertEqual([i["id"] for i in owners[owner]["executions"]], [rid])
        self.assertEqual(owners["case-1"]["group"], "continue")
        self.assertNotIn("executions", owners["case-2"])
        self.assertEqual(self.fs.problems, {"runs_owner.unproven": 3})

    def test_duplicate_identity_and_limited_membership_are_disclosed(self):
        self._run("duplicate", bucket="2026-02")
        self._run("duplicate", bucket="2026-03")
        self._run("found", bucket="2026-02", context={"work_id": "case-1"})
        self._run("missing-after-bound", bucket="2026-04")
        owners = {"case-1": dict(kind="case", run_ids=["found"])}
        with patch.object(agenda_runs, "_MAX_RUNS", 3):
            item, = agenda_runs.collect(self.fs, self.now, owners)
        self.assertEqual(item["id"], "found")
        self.assertNotIn("reconciliation_required", owners["case-1"])
        self.assertEqual(self.fs.problems, {"runs_manifest.duplicate": 1, "runs_inventory.overflow": 1})
        later, = agenda_runs.collect(_Files(self.base), self.now, {}, prefix='missing-after')
        self.assertEqual(later['id'], 'missing-after-bound')

    def test_oversized_manifest_does_not_consume_other_manifests(self):
        directory = self._run("oversized")
        directory.joinpath("manifest.json").write_bytes(b"x" * (agenda_runs._MAX_MANIFEST + 1))
        self._run("visible")
        item, = agenda_runs.collect(self.fs, self.now, {})
        self.assertEqual(item["id"], "visible")
        self.assertEqual(self.fs.problems, {"runs_manifest.overflow": 1})


if __name__ == "__main__":
    unittest.main()
