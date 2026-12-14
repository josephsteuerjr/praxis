"""Restart proof cache is optional. Every content decision must match a cold read."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import memory_provenance as mp
from test_unprovable_events_2109 import event_row


@unittest.skipUnless(os.name == "posix", "private cache is POSIX only")
class RestartDays(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cache = self.home / ".praxis-verified-days"
        self.root = self.home / "memory"
        self.day = self.root / "life/events/2026-09-21.jsonl"
        self.day.parent.mkdir(parents=True)
        self.row = dict(event_row("private payload"), meta={"x": [1, 2]})
        self.key = self.row["id"]
        self.original = (json.dumps(self.row) + "\n").encode()
        self.day.write_bytes(self.original)
        for override in [patch.dict(os.environ, HOME=str(self.home), PRAXIS_VERIFIED_DAYS="1"),
                         patch.object(mp, "_VERIFIED_DAYS", None, create=True)]:
            override.start()
            self.addCleanup(override.stop)

    def fresh(self, expect_hit=False):
        with patch.object(mp, "_EVIDENCE_CACHE", {}), patch.object(mp, "_EVIDENCE_FILE_CACHE", {}), \
             patch.object(mp, "_CURRENT_PREFIX_CACHE", {}), patch.object(mp, "_SIGNATURE_CACHE", {}), \
             patch.object(mp, "_valid_event", wraps=mp._valid_event) as validate:
            mp.enable_verified_days(self.root)
            idx = mp.claim_evidence_index(self.root)
            if expect_hit:
                validate.assert_not_called()
            elif self.day.exists() and self.day.read_bytes().startswith(b"{"):
                self.assertGreater(validate.call_count, 0)
            return idx

    def test_round_trip_and_mutable_fields(self):
        first = self.fresh()
        first["events"][self.key]["meta"]["x"].clear()
        second = self.fresh(True)
        self.assertEqual(second["events"][self.key], self.row)
        self.assertEqual(first["current_event_ids"], second["current_event_ids"])
        for f in self.cache.iterdir():
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
            self.assertEqual(len(f.read_bytes()), 32)
            self.assertNotIn(b"private payload", f.read_bytes())
        with patch.object(mp, "_valid_event", wraps=mp._valid_event) as validate:
            index, _ = mp.publication_evidence_index(self.root)
            self.assertEqual(index["events"][self.key], self.row)
            self.assertGreater(validate.call_count, 0)

    def test_changed_deleted_and_replaced(self):
        self.fresh()
        st = self.day.stat()
        self.day.write_bytes(self.original.replace(b"Dmitry", b" mitry"))
        os.utime(self.day, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertFalse(self.fresh()["events"])
        replacement = self.day.with_suffix(".tmp")
        replacement.write_bytes(self.original.replace(b"private", b"changed"))
        replacement.replace(self.day)
        self.assertEqual(self.fresh()["events"][self.key]["text"], "changed payload")
        self.day.unlink()
        self.assertFalse(self.fresh()["events"])

    def test_duplicates_invalid_and_torn_days_never_blessed(self):
        self.fresh()
        bad = self.original.replace(b'"x": [', b'"x": 1, "x": [')
        self.day.write_bytes(self.original + bad)
        for _ in range(2):
            result = self.fresh()
            self.assertEqual(result["duplicate_events"], {self.key})
            self.assertFalse(result["events"])
        self.day.write_bytes(self.original * 2)
        self.fresh()
        self.assertEqual(self.fresh(True)["duplicate_events"], {self.key})
        self.day.write_bytes(self.original.rstrip())
        self.fresh()
        self.fresh()
        self.day.write_bytes(b"\xff")
        self.assertFalse(self.fresh()["events"])

    def test_tamper_abi_switch_and_denied_write(self):
        self.fresh()
        stamp, = self.cache.glob("*.tag")
        stamp.write_bytes(b"0" * 32)
        self.fresh()
        self.fresh(True)
        with patch.object(mp, "_DAY_ABI", b"other implementation"):
            self.fresh()
        self.fresh()
        with patch.dict(os.environ, PRAXIS_VERIFIED_DAYS="0"):
            self.fresh()
        with patch.object(os, "replace", side_effect=PermissionError()):
            stamp.unlink()
            self.assertEqual(self.fresh()["events"][self.key], self.row)
        self.fresh()

    def test_insecure_home_key_or_link(self):
        self.fresh()
        secret = self.cache / "key"
        secret.chmod(0o644)
        self.fresh()
        secret.unlink()
        secret.symlink_to(self.day)
        self.fresh()
        self.assertEqual(self.day.read_bytes(), self.original)
        secret.unlink()
        self.home.chmod(0o777)
        self.fresh()
        self.assertFalse(secret.exists())

    @unittest.skipUnless(hasattr(sys, "set_int_max_str_digits"), "no int length setting")
    def test_stricter_integer_limit_after_restart(self):
        old = sys.get_int_max_str_digits()
        self.addCleanup(sys.set_int_max_str_digits, old)
        sys.set_int_max_str_digits(0)
        self.day.write_bytes(self.original.replace(b"[1, 2]", b"[" + b"2" * 1000 + b"]"))
        self.assertIn(self.key, self.fresh()["events"])
        digest = hashlib.sha256(self.day.read_bytes()).digest()
        self.assertTrue(mp._day_tag(self.day, digest)[2])
        sys.set_int_max_str_digits(640)
        mp.enable_verified_days(self.root)
        self.assertFalse(mp._day_tag(self.day, digest)[2])
        with patch.object(mp, "_valid_event", wraps=mp._valid_event):
            self.assertFalse(mp.claim_evidence_index(self.root)["events"])

    def test_decoder_failure_does_not_leak_partial_counts(self):
        other = self.original.replace(b"1189e90c", b"1189e90d")
        self.day.write_bytes(self.original + other)
        self.fresh()
        real = json.loads
        def fail_second(raw, *args, **kwargs):
            if isinstance(raw, str) and "1189e90d" in raw:
                raise ValueError("fast path only")
            return real(raw, *args, **kwargs)
        with patch.object(mp.json, "loads", side_effect=fail_second):
            result = self.fresh()
        self.assertEqual(len(result["events"]), 2)
        self.assertEqual(result["duplicate_events"], set())

    def test_same_size_middle_rewrite_in_warm_process(self):
        rows = [dict(self.row, id=self.key[:-8] + f"{i:08x}") for i in range(300)]
        self.day.write_text("".join(json.dumps(r) + "\n" for r in rows))
        old = time.time() - 100
        os.utime(self.day, (old, old))
        st = self.day.stat()
        self.assertIn(rows[0]["id"], mp.claim_evidence_index(self.root)["events"])
        time.sleep(0.02)
        self.day.write_bytes(self.day.read_bytes().replace(b"Dmitry", b" mitry", 1))
        os.utime(self.day, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertNotIn(rows[0]["id"], set(mp.claim_evidence_index(self.root)["events"]))


class SharedSubtrees(unittest.TestCase):
    def test_overlap_invalidates_and_transitive_dependencies_survive(self):
        from test_compact_chain_validity_0512 import Graph, E, C, full_walk
        g = Graph()
        start = g.leaf(1, [g.telegram(1, 7, current=False)])
        branch = g.join(3, [start, g.leaf(2, [g.event(2)])])
        side = g.leaf(4, [g.event(4)])
        root = g.join(5, [branch, side])
        g.join(6, [branch, start])
        g.join(7, [side, root])
        g.join(8, [branch, branch])
        idx = g.index()
        for mode in (False, True):
            mp.compact_validity_batch(g.parsed(), idx, require_current=mode)
            for k in (3, 5, 6, 7, 8):
                got = mp._memoized_resolution(C(k), idx, require_current=mode)
                self.assertEqual(got, full_walk(C(k), g, mode))
                if not mode and k == 5:
                    self.assertTrue(got["valid"])
                    self.assertEqual(got["superseded"], [E(1)])
                    ev, nodes = idx[mp._RESOLUTION_DEPS_KEY][root, False]
                    self.assertTrue({E(1), E(2), E(4)} <= ev)
                    self.assertTrue({C(k) for k in range(1, 6)} <= nodes)
        changed = g.index()
        del changed["events"][E(1)]
        mp._carry_resolutions(idx, changed)
        self.assertNotIn((root, False), changed.get(mp._RESOLUTION_MEMO_KEY, {}))
        self.assertFalse(mp.compact_coverage(root, changed)["valid"])

    def test_one_walk_of_shared_complete_branch_per_batch(self):
        from test_compact_chain_validity_0512 import Graph, full_walk
        g = Graph()
        branch = g.join(3, [g.leaf(k, [g.event(k)]) for k in (1, 2)])
        roots = [g.join(k + 100, [g.leaf(k, [g.event(k)]), branch]) for k in range(4, 20)]
        idx = g.index()
        seen = []
        original = mp._resolve_compact_node
        def visit(node, *args, **kwargs):
            seen.append(node)
            return original(node, *args, **kwargs)
        with patch.object(mp, "_resolve_compact_node", visit):
            mp.compact_validity_batch(g.parsed(), idx)
        for node in roots:
            self.assertEqual(mp.compact_evidence(node, idx), full_walk(node, g, True))
        self.assertEqual(seen.count(branch), 1)


@unittest.skipUnless(os.name == "nt", "Windows user-bound proof")
class WindowsDays(unittest.TestCase):
    def test_roundtrip_tamper_and_new_contents(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ,
                LOCALAPPDATA=home, PRAXIS_VERIFIED_DAYS="1"), patch.object(mp, "_VERIFIED_DAYS", None):
            root = Path(home) / "memory"
            day = root / "life/events/2026-09-21.jsonl"
            day.parent.mkdir(parents=True)
            row = event_row("private payload")
            day.write_text(json.dumps(row) + "\n", encoding="utf-8")
            mp.enable_verified_days(root)
            one = mp._event_file_index(day, strict_io=True)
            self.assertIn(row["id"], one[1])
            tag, _, hit = mp._day_tag(day, one[0].prefix[1])
            self.assertTrue(hit)
            self.assertNotIn(b"private payload", tag.read_bytes())
            with patch.object(mp, "_valid_event", wraps=mp._valid_event) as check:
                mp.enable_verified_days(root)
                self.assertEqual(mp._event_file_index(day, strict_io=True), one)
                check.assert_not_called()
                tag.write_bytes(b"corrupt")
                self.assertEqual(mp._event_file_index(day, strict_io=True), one)
                self.assertTrue(check.called)
                check.reset_mock()
                day.write_bytes(day.read_bytes().replace(b"private", b"changed"))
                mp._event_file_index(day, strict_io=True)
                self.assertTrue(check.called)
