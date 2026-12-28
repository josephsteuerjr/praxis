"""Synthetic, single-process prompt_status → admin.status comparison.

From the checkout: python -B -c 'import praxis_test; from serverd.test_present_status import benchmark; benchmark()'
The client dispatches in-process instead of using a socket. No authentication,
wire overhead or audit fsync is measured; both sides use the same file set.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
with patch.object(sys, "path", [str(HERE), str(HERE.parent), *sys.path]):
    import broker
    import serverd_client as client

ops = broker.brokerops


def _reference(path):
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def _fixture(count):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        history = root / "operations"
        history.mkdir()
        for i in range(count):
            directory = history / f"op-{i:06}"
            directory.mkdir()
            (directory / "meta.json").write_text(json.dumps({
                "created": f"2026-12-27T18:{i // 60:02}:{i % 60:02}Z",
                "command": "synthetic", "root": "/test", "cwd": "/test"}), encoding="utf-8")
            (directory / "result.json").write_text(json.dumps({
                "status": "done", "exit": 0, "tree_exit": {"stub": "a" * 350}}), encoding="utf-8")

        def dispatch(request, **_):
            return broker.dispatch(request["verb"], request["args"])

        with (patch.object(ops, "OPERATIONS", history),
              patch.object(ops.hostproc, "same_process", side_effect=AssertionError("process probe")),
              patch.object(broker, "AUDIT", broker.auditlog.AuditLog(root / "audit.jsonl")),
              patch.object(broker.hostverbs.hostrecovery, "RECEIPTS", root / "recovery"),
              patch.multiple(client, available=lambda: True, _token=lambda: "synthetic",
                             _exchange=dispatch, _IN_DOUBT={})):
            yield history


def _sample():
    with client.prompt_status_scope():
        return client.prompt_status(), client.state_line()


def benchmark(count=1600, repeats=10):
    """Paired warm A/B. Timing is evidence, never a flaky test threshold."""
    with _fixture(count):
        readers = {"text": _reference, "raw": ops.hostproc.read_record}
        times = {key: [] for key in readers}
        expected = _sample()
        for turn in range(repeats):
            for key in (readers if turn % 2 else reversed(readers)):
                with patch.object(ops.hostproc, "read_record", readers[key]):
                    started = time.perf_counter()
                    sample = _sample()
                    times[key].append(round(1000 * (time.perf_counter() - started), 3))
                    if sample != expected:
                        raise AssertionError("admin.status or rendered status differs")
        for key, values in times.items():
            print(key, "operations", count, "ms", values, "median", statistics.median(values))


class PromptStatus(unittest.TestCase):
    def test_strict_utf8_universal_newlines_and_exact_errors(self):
        with _fixture(1) as history:
            directory = history / "op-000000"
            path = directory / "meta.json"
            for raw in (b'{\r\n"body": "x\\r\\n"\r}', b'{\r\n"a":\r}', b'[]', b'\xff',
                        b'\xef\xbb\xbf{}', '{"title":"пример"}'.encode("utf-16"), None):
                with self.subTest(raw=raw):
                    if raw is None:
                        path.unlink()
                    else:
                        path.write_bytes(raw)
                    with patch.object(ops.hostproc, "read_record", _reference):
                        previous = ops._read_meta(directory), ops.hostproc._read(path), _sample()
                    self.assertEqual((ops._read_meta(directory), ops.hostproc._read(path), _sample()),
                                     previous)

    def test_legacy_order_truncation_and_freshness_across_prompts(self):
        with _fixture(45) as history:
            result = history / "op-000000" / "result.json"
            result.write_text('{"status":"running","created":"2027"}', encoding="utf-8")
            before, line = _sample()
            self.assertEqual(before["operations"][0]["id"], "op-000000")
            self.assertEqual(len(before["operations"]), 40)
            self.assertEqual(before["operations_total"], 45)
            self.assertIn("at least 1", line)
            self.assertIn("UNKNOWN", line)
            result.write_text('{"status":"done","created":"2027"}', encoding="utf-8")
            after, line = _sample()
            self.assertEqual(after["operations"][0]["status"], "done")
            self.assertIn("at least 0", line)
            result.unlink()
            self.assertEqual(_sample()[0]["operations"][0]["id"], "op-000044")
            with patch.object(ops.hostproc, "read_record", _reference):
                expected = _sample()
            self.assertEqual(_sample(), expected)
