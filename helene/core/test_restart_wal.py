"""Cold terminal scan may reuse a complete proof, never a remembered status."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import run_manager as rm


@unittest.skipUnless(os.name == "posix", "private cache is POSIX only")
class RestartWal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, HOME=tmp.name, PRAXIS_VERIFIED_WAL="1")
        env.start()
        self.addCleanup(env.stop)
        self.folder = self.root / "memory/runs/2026-12/run-private"
        self.folder.mkdir(parents=True)
        self.wal = self.folder / "events.jsonl"
        self.manifest = self.folder / "manifest.json"
        self.manifest.write_text('{"status":"done","event_seq":2}')
        self.rows = b'{"seq":1,"private":"one"}\n{"seq":2}\n'
        self.wal.write_bytes(self.rows)
        self.cache = self.root / ".praxis-verified-wals"

    def scan(self, *, match=0, visible=False):
        scanner = rm.RunManager(self.root)
        scanner.use_verified_wals = True
        with patch.object(scanner, "_last_event_seq", wraps=scanner._last_event_seq) as full:
            got = scanner.live_run_ids()
            self.assertEqual(full.call_count, 0 if match else 1)
        self.assertEqual(scanner.verified_wal_hits, match)
        self.assertEqual(got, [self.folder.name] if visible else [])
        return scanner

    def test_exact_fresh_manager_and_wal_only_reopen(self):
        self.scan()
        scanner = self.scan(match=1)
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        for f in self.cache.iterdir():
            self.assertNotIn(b"private", f.read_bytes())
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.wal.write_bytes(self.rows + b'{"seq":3,"kind":"status_changed"}\n')
        self.assertEqual(scanner.live_run_ids(), [self.folder.name])
        self.scan(visible=True)

    def test_damaged_middle_equal_length_restored_mtime(self):
        self.scan()
        scanner = self.scan(match=1)
        old = self.wal.stat()
        self.wal.write_bytes(self.rows.replace(b'"seq":1', b'"seq":9'))
        os.utime(self.wal, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(scanner.live_run_ids(), [self.folder.name])
        self.scan(visible=True)
        self.scan(visible=True)

    def test_bad_streams_never_receive_proof(self):
        self.scan()
        for bad in (b'{broken}', b'{}', b'{"seq":true}', b'{"seq":"1"}',
                    b'{"seq":2}', b'{"seq":0}', b'null', b''):
            with self.subTest(bad=bad):
                self.wal.write_bytes(bad+b'\n{"seq":2}\n')
                self.scan(visible=True)
                self.scan(visible=True)

    def test_torn_tail_and_manifest_remain_authoritative(self):
        self.scan()
        self.wal.write_bytes(self.rows+b'{"seq":3')
        self.scan()
        self.scan()
        self.wal.write_bytes(self.rows)
        self.scan()
        self.manifest.write_text('{"status":"cancelled","event_seq":3}')
        self.scan(visible=True)
        self.manifest.write_text('{"status":"running","event_seq":2}')
        scanner = rm.RunManager(self.root)
        scanner.use_verified_wals = True
        self.assertEqual(scanner.live_run_ids(), [self.folder.name])
        self.wal.unlink()
        self.manifest.write_text('{"status":"done","event_seq":2}')
        self.assertEqual(scanner.live_run_ids(), [self.folder.name])

    def test_opaque_cache_corruption_key_switch_and_disabled(self):
        self.scan()
        f = self.cache/"tags"
        for payload in (b"", b"bad", b"!" * 32):
            f.write_bytes(payload)
            self.scan()
            self.scan(match=1)
        (self.cache/"key").write_bytes(b"x" * 32)
        self.scan()
        self.scan(match=1)
        with patch.object(rm, "_WAL_ABI", b"another version"):
            self.scan()
        self.scan()
        with patch.dict(os.environ, PRAXIS_VERIFIED_WAL="0"):
            self.scan()
        (self.cache/"key").chmod(0o644)
        self.scan()

    def test_non_cacheable_io_and_race(self):
        self.scan()
        scanner = rm.RunManager(self.root)
        scanner.use_verified_wals = True
        with patch.object(Path, "open", side_effect=PermissionError()):
            self.assertEqual(scanner.live_run_ids(), [self.folder.name])
        reader = rm.RunManager(self.root)
        reader.use_verified_wals = True
        original = reader._settled_signature
        calls = []
        def race(path):
            calls.append(path)
            if len(calls) == 2:
                self.wal.write_bytes(self.rows+b'{"seq":3}\n')
            return original(path)
        with patch.object(reader, "_settled_signature", side_effect=race):
            self.assertEqual(reader.live_run_ids(), [self.folder.name])
        self.scan(visible=True)

    def test_truncate_during_parse_cannot_bless_invalid_snapshot(self):
        broken = b"\n" + self.rows
        self.wal.write_bytes(broken)
        scanner = rm.RunManager(self.root)
        scanner.use_verified_wals = True
        reader = scanner._last_event_seq
        def truncate(directory, **kw):
            self.assertEqual(kw["snapshot"], broken)
            self.wal.write_bytes(b"")
            return reader(directory, **kw)
        with patch.object(scanner, "_last_event_seq", side_effect=truncate):
            self.assertEqual(scanner.live_run_ids(), [self.folder.name])
        self.wal.write_bytes(broken)
        self.scan(visible=True)

    def test_snapshot_is_independent_of_missing_live_path(self):
        self.wal.unlink()
        manager = rm.RunManager(self.root)
        self.assertEqual(manager._last_event_seq(self.folder, strict=True, snapshot=self.rows), 2)
        with self.assertRaises(rm.RunError):
            manager._last_event_seq(self.folder, strict=True, snapshot=b"\n"+self.rows)
