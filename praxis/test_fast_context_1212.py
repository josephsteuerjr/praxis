"""First-step context. Canonical JSONL and local status fixtures only."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import identity
import memory_life as life
import serverd_client as broker


class Shifts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(life, EVENTS_DIR=self.root, _EVENTS_CACHE={},
                                         _EVENTS_CACHE_LIMIT=1 << 20))
        self.enterContext(patch.object(identity, "_SHIFT_DAYS", {}))
        self.enterContext(patch.dict(os.environ, PRAXIS_EVENTS_CACHE="on"))
        self.old = self.root / "2021-08-03.jsonl"
        self.today = self.root / "2026-12-12.jsonl"

    @staticmethod
    def event(key, ts, **fields):
        return json.dumps(dict(id=key, ts=ts, kind="identity_shift", **fields),
                          ensure_ascii=False) + "\n"

    @staticmethod
    def reference(n):
        evs = life.iter_events(kinds={"identity_shift", "identity_note"})
        return [e for e in evs if e.get("chat_id") is None][-n:]

    def test_equal_for_unsorted_imports_escaped_and_corrupt_rows(self):
        self.old.write_text(self.event("c", 30, text="x\u2028y", meta={"refs": [1]})
                            + self.event("a", 16) + self.event("a", 16, text="duplicate"),
                            encoding="utf-8")
        self.today.write_bytes(
            b'{broken\nnull\n{"kind":"identity_note"\n' +
            br'{"\u006bind":"\u0069dentity\u005fnote","ts":16,"id":"b"}' +
            b'\n{"kind":"iden\xfftity_note","ts":4,"id":"d"}\n'
            b'{"kind":"unrelated","text":"identity_shift"}\n' +
            self.event("f", 100, chat_id="not global").encode() +
            self.event("e", 1, chat_id=None).encode())
        first = identity.recent_shifts(3)
        self.assertEqual(first, self.reference(3))
        self.assertEqual([r["id"] for r in first], ["a", "b", "c"])
        first[-1]["meta"]["refs"].append(42)
        for n in (1, 3, 5, 10, 0, -1):
            self.assertEqual(identity.recent_shifts(n), self.reference(n))

    def test_only_changed_files_reread_and_deleted_days_disappear(self):
        self.old.write_text(self.event("a", 1), encoding="utf-8")
        self.today.write_text(self.event("b", 2), encoding="utf-8")
        with patch.object(identity, "_shift_candidates", wraps=identity._shift_candidates) as read:
            self.assertEqual(identity.recent_shifts(1)[0]["id"], "b")
            self.assertEqual(read.call_count, 2)
            self.assertFalse(life._EVENTS_CACHE)
            identity.recent_shifts()
            self.assertEqual(read.call_count, 2)
            before = self.old.stat()
            replacement = self.root / "replace"
            replacement.write_text(self.event("x", 3), encoding="utf-8")
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            replacement.replace(self.old)
            self.assertEqual(identity.recent_shifts(1)[0]["id"], "x")
            self.assertEqual(read.call_count, 3)
            with self.today.open("a", encoding="utf-8") as file:
                file.write(self.event("y", 4))
            self.assertEqual(identity.recent_shifts(1)[0]["id"], "y")
            self.assertEqual(read.call_count, 4)
            self.today.unlink()
            self.assertEqual([r["id"] for r in identity.recent_shifts()], ["x"])
            self.assertEqual(set(identity._SHIFT_DAYS), {str(self.old)})

    def test_warm_canonical_cache_and_switch(self):
        self.old.write_text(self.event("a", 1), encoding="utf-8")
        expected = self.reference(3)
        with patch.object(identity, "_shift_candidates") as cold:
            self.assertEqual(identity.recent_shifts(3), expected)
            cold.assert_not_called()
        with patch.dict(os.environ, PRAXIS_EVENTS_CACHE="off"), \
             patch.object(life, "iter_events", wraps=life.iter_events) as source:
            self.assertEqual(identity.recent_shifts(3), expected)
            source.assert_called_once()

    def test_transient_read_failure_never_commits_empty_day(self):
        self.today.write_text(self.event("x", 1), encoding="utf-8")
        with patch.object(Path, "open", side_effect=OSError("fixture")):
            self.assertEqual(identity.recent_shifts(), [])
        self.assertFalse(identity._SHIFT_DAYS)
        self.assertEqual(identity.recent_shifts(), self.reference(5))

    def test_append_during_read_not_cached(self):
        self.today.write_text(self.event("x", 1), encoding="utf-8")
        read = identity._shift_candidates

        def append(path, size):
            yield from read(path, size)
            with path.open("a", encoding="utf-8") as file:
                file.write(self.event("y", 2))
        with patch.object(identity, "_shift_candidates", append):
            self.assertEqual(identity.recent_shifts(1)[0]["id"], "x")
        self.assertFalse(identity._SHIFT_DAYS)
        self.assertEqual(identity.recent_shifts(1)[0]["id"], "y")


    def test_deep_metadata_does_not_hide_unrelated_shifts(self):
        first = self.event("a", 1)
        deep = '{"kind":"identity_note","id":"b","ts":2,"meta":' + "["*550 + "0" + "]"*550 + "}"
        self.old.write_text(first + deep, encoding="utf-8")
        self.assertEqual([x["id"] for x in identity.recent_shifts()], ["a", "b"])


class Status(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(broker, "available", return_value=True))
        self.status = self.enterContext(patch.object(
            broker, "status", return_value={"ok": True, "operations": [{"status": "running"}],
                                            "audit": {"ok": True}}))

    def test_same_observation_for_description_and_typed_state_only(self):
        import agent
        import capabilities
        descriptions = []

        def snapshot():
            descriptions.append(capabilities._serverd_state())
            return {}

        with patch.object(capabilities, "state_snapshot", side_effect=snapshot):
            for count in (1, 2):
                block = agent.build_state_block()
                self.assertEqual(self.status.call_count, count)
                self.assertIn("operations running 1", descriptions[-1])
                server = next(json.loads(line) for line in block.splitlines()
                              if '"fact":"server_body"' in line)
                self.assertEqual(server["operations_running"], 1)
                self.assertTrue(server["audit_verified"])

    def test_nested_scope_and_other_thread(self):
        with broker.prompt_status_scope():
            broker.state_line()
            with broker.prompt_status_scope(reuse=True):
                broker.prompt_status()
            self.status.assert_called_once()
            broker.status()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(broker.prompt_status).result(timeout=3)
            with broker.prompt_status_scope():
                broker.prompt_status()
            broker.prompt_status()
            self.assertEqual(self.status.call_count, 4)
        broker.prompt_status()
        self.assertEqual(self.status.call_count, 5)

    def test_failure_is_not_cached_or_carried_across_frames(self):
        self.status.side_effect = [{"ok": False, "code": "timeout"}, {"ok": True}, {"ok": False}]
        with self.assertRaises(RuntimeError), broker.prompt_status_scope():
            self.assertIn("НЕИЗВЕСТНО", broker.state_line())
            self.assertTrue(broker.prompt_status()["ok"])
            raise RuntimeError("fixture")
        self.assertFalse(broker.prompt_status()["ok"])
        self.assertEqual(self.status.call_count, 3)


class History(unittest.TestCase):
    def test_only_one_scan_and_no_cross_step_suppression(self):
        import agent
        marker = "fixture-private-string-404"
        blocks = [{"type": "thinking", "thinking": "test " + marker, "signature": "fixture"}]
        history = [{"role": "assistant", "content": blocks}]
        history.extend({"role": "user", "content": [{"type": "text", "text": marker}]}
                       for _ in range(100))
        safe, omitted = agent._checked_model_history(history)
        self.assertFalse(omitted)
        self.assertEqual(safe, history)
        history.append({"role": "assistant", "content": [
            {"type": "tool_use", "name": "telegram_account",
             "input": {"action": "call", "params": {"test": marker}}}]})
        with patch.object(agent, "_critical_secret_values_from_messages",
                          wraps=agent._critical_secret_values_from_messages) as scan:
            safe, omitted = agent._checked_model_history(history)
            scan.assert_called_once()
        self.assertTrue(omitted)
        self.assertNotIn(marker, json.dumps(safe))
        self.assertEqual(safe, agent._durable_model_messages(history))
        self.assertEqual(safe[0]["content"], [])
        self.assertIn(marker, history[0]["content"][0]["thinking"])
        history.pop()
        self.assertEqual(agent._checked_model_history(history), (history, False))
