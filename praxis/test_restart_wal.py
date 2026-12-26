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
        with patch.object(Path, "open", side_effect=PermissionError()), \
                _deny_manifest_open(self.manifest, PermissionError()):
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


@unittest.skipUnless(os.name == "posix", "POSIX terminal cache and verified WAL")
class TerminalContent(unittest.TestCase):
    setUp = RestartWal.setUp

    def warm(self, *, verified=True):
        reader = rm.RunManager(self.root)
        reader.use_verified_wals = verified
        self.assertEqual(reader.live_run_ids(), [])
        self.assertEqual(reader.live_run_ids(), [])
        return reader

    def replace_at_same_time(self, path, data):
        old = path.stat()
        self.assertEqual(old.st_size, len(data))
        path.write_bytes(data)
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))

    def fixed_metadata(self, reader):
        signatures = {p: reader._file_signature(p) for p in (self.wal, self.manifest)}
        return patch.object(rm.RunManager, "_file_signature", side_effect=signatures.__getitem__)

    def visible(self, reader):
        self.assertEqual(reader.live_run_ids(), [self.folder.name])
        self.assertNotIn(self.folder.name, reader._settled)
        self.assertEqual(reader.unsettled_run_ids(), [self.folder.name])

    def test_same_metadata_bad_seq_persists_until_repair(self):
        reader = self.warm()
        with self.fixed_metadata(reader):
            self.replace_at_same_time(self.wal, self.rows.replace(b'"seq":1', b'"seq":9'))
            self.visible(reader)
            self.visible(reader)
            self.wal.write_bytes(self.rows)
            self.assertEqual(reader.live_run_ids(), [])
            self.assertEqual(reader.unsettled_run_ids(), [])

    def test_same_metadata_other_payload_valid_cursor(self):
        reader = self.warm()
        with self.fixed_metadata(reader):
            self.replace_at_same_time(self.wal, self.rows.replace(b"one", b"two"))
            self.assertEqual(reader._last_event_seq(self.folder, strict=True), 2)
            self.visible(reader)
            self.assertEqual(reader.live_run_ids(), [])
            self.assertEqual(reader.live_run_ids(), [])

    def test_manifest_status_cursor_and_unrelated_content(self):
        old = self.manifest.read_bytes()
        for a, b in ((b'done', b'live'), (b':2', b':1'), (b'}', b' ')):
            with self.subTest(field=a):
                self.manifest.write_bytes(old)
                reader = self.warm()
                with self.fixed_metadata(reader):
                    self.replace_at_same_time(self.manifest, old.replace(a, b))
                    self.visible(reader)
                    self.visible(reader)
        self.manifest.write_bytes(old[:-1] + b',"label":"one"}')
        reader = self.warm()
        with self.fixed_metadata(reader):
            self.replace_at_same_time(self.manifest, self.manifest.read_bytes().replace(b'"one"', b'"two"'))
            self.visible(reader)
            self.assertEqual(reader.live_run_ids(), [])

    def test_manifest_cursor_is_integer(self):
        for seq in (True, "2", 2.0, None, [], {}):
            with self.subTest(seq=seq):
                self.manifest.write_text(json.dumps(dict(status='done', event_seq=seq)))
                self.visible(rm.RunManager(self.root))

    def test_original_and_atomic_identical_replacement(self):
        reader = self.warm()
        for path in (self.wal, self.manifest):
            stable = path.read_bytes()
            copy = self.folder / "replacement"
            copy.write_bytes(stable)
            copy.replace(path)
            with patch.object(reader, "_last_event_seq", wraps=reader._last_event_seq) as parse:
                self.assertEqual(reader.live_run_ids(), [])
                self.assertEqual(reader.live_run_ids(), [])
                self.assertEqual(parse.call_count, 0)
            self.assertEqual(reader._settled_signatures[self.folder.name], reader._settled_signature(self.manifest))
            self.assertEqual(path.read_bytes(), stable)

    def test_hmac_and_local_reuse_without_locked_replay(self):
        reader = self.warm()
        manifest = self.manifest.read_bytes()
        tags = (self.cache / "tags").read_bytes()
        with patch.object(reader, "_last_event_seq", wraps=reader._last_event_seq) as parse, \
                patch.object(reader, "_locked", side_effect=AssertionError("locked replay")):
            self.assertEqual(reader.live_run_ids(), [])
            self.assertEqual(reader.verified_wal_hits, 1)
            self.assertFalse(parse.called)
        self.assertEqual((self.cache / "tags").read_bytes(), tags)
        self.assertEqual(self.manifest.read_bytes(), manifest)
        self.assertEqual(self.wal.read_bytes(), self.rows)

    def test_on_off_and_in_process_only_have_identical_visibility(self):
        for enabled, mode in ((True, '0'), (True, '1'), (False, '1')):
            with self.subTest(enabled=enabled, mode=mode), patch.dict(os.environ, PRAXIS_VERIFIED_WAL=mode):
                self.wal.write_bytes(self.rows)
                reader = self.warm(verified=enabled)
                with self.fixed_metadata(reader):
                    self.replace_at_same_time(self.wal, self.rows.replace(b'one', b'two'))
                    self.visible(reader)
                    self.assertEqual(reader.live_run_ids(), [])
                    with patch.object(reader, "_last_event_seq", wraps=reader._last_event_seq) as parse:
                        self.assertEqual(reader.live_run_ids(), [])
                        self.assertFalse(parse.called)
                    self.assertEqual(reader.verified_wal_hits, int(enabled and mode == '1'))

    def test_changed_metadata_during_warm_read(self):
        for path in (self.wal, self.manifest):
            with self.subTest(path=path.name):
                reader = self.warm()
                signature = reader._settled_signature
                calls = []
                def race(name):
                    calls.append(name)
                    if len(calls) == 2:
                        with path.open('ab') as stream:
                            stream.write(b' ')
                    return signature(name)
                old = path.read_bytes()
                with patch.object(reader, "_settled_signature", side_effect=race):
                    self.visible(reader)
                self.assertEqual(len(calls), 2)
                path.write_bytes(old)

    def test_cold_change_before_publication_rejects_tag(self):
        reader = rm.RunManager(self.root)
        reader.use_verified_wals = True
        original = reader._last_event_seq
        def change(*args, **kw):
            seq = original(*args, **kw)
            self.manifest.write_text('{"status":"running","event_seq":2}')
            return seq
        with patch.object(reader, "_last_event_seq", side_effect=change):
            self.visible(reader)
        self.assertFalse((self.cache / "tags").exists())

    def test_unproven_cached_verdict_is_checked(self):
        reader = rm.RunManager(self.root)
        self.wal.write_bytes(self.rows.replace(b'"seq":1', b'"seq":9'))
        reader._cache_settled(self.folder.name, self.manifest, reversible=True)
        self.visible(reader)
        self.visible(reader)

    def test_io_and_missing_files_remain_unproven(self):
        for path in (self.manifest, self.wal):
            with self.subTest(missing=path.name):
                reader = self.warm()
                data = path.read_bytes()
                path.unlink()
                try:
                    self.visible(reader)
                    self.visible(reader)
                finally:
                    path.write_bytes(data)
            with self.subTest(directory=path.name):
                reader = self.warm()
                path.unlink()
                path.mkdir()
                try:
                    self.visible(reader)
                finally:
                    path.rmdir()
                    path.write_bytes(data)
        for error in (PermissionError("no access"), OSError("read failed")):
            reader = self.warm()
            with patch.object(Path, "open", side_effect=error), \
                    _deny_manifest_open(self.manifest, error):
                self.visible(reader)
            self.assertEqual(reader.live_run_ids(), [])

    def test_symlink_is_not_a_regular_snapshot(self):
        for path in (self.manifest, self.wal):
            reader = self.warm()
            moved = path.with_suffix(".target")
            path.replace(moved)
            path.symlink_to(moved.name)
            try:
                self.visible(reader)
                self.visible(reader)
            finally:
                path.unlink()
                moved.replace(path)

    def test_stream_over_snapshot_bound_and_warm_edit(self):
        raw = b'{"seq":1,"body":"' + b'w' * 100_000 + b'"}' + b'\n{"seq":2}\n'
        self.wal.write_bytes(raw)
        with patch.object(rm, "_WAL_SNAPSHOT_MAX", 4096):
            reader = rm.RunManager(self.root)
            reader.use_verified_wals = True
            original = reader._last_event_seq
            def inspect(*args, **kw):
                data = kw.get("snapshot")
                if isinstance(data, bytes):
                    self.assertLessEqual(len(data), rm._WAL_SNAPSHOT_MAX)
                return original(*args, **kw)
            with patch.object(reader, "_last_event_seq", side_effect=inspect) as parse:
                self.assertEqual(reader.live_run_ids(), [])
                self.assertEqual(reader.live_run_ids(), [])
                self.assertEqual(parse.call_count, 1)
            with self.fixed_metadata(reader):
                self.replace_at_same_time(self.wal, raw.replace(b'w', b'v', 1))
                self.visible(reader)
                self.assertEqual(reader.live_run_ids(), [])
                self.replace_at_same_time(self.wal, raw.replace(b'"seq":1', b'"seq":9'))
                self.visible(reader)
                self.visible(reader)

    def test_corrupt_streams_and_torn_tail(self):
        for data in (self.rows[:-10], self.rows + b'{"seq":3}\n',
                     b'{"seq":1}\n{"seq":1}\n', b'{"seq":2}\n',
                     b'{"seq":true}\n{"seq":2}\n', b'{"seq":"1"}\n{"seq":2}\n',
                     b'\xff\n{"seq":2}\n', b'{bad}\n{"seq":2}\n'):
            with self.subTest(stream=data):
                self.wal.write_bytes(self.rows)
                reader = self.warm()
                self.wal.write_bytes(data)
                self.visible(reader)
                self.visible(reader)
        self.wal.write_bytes(self.rows + b'{"seq":3')
        reader = self.warm()
        self.wal.write_bytes(self.rows + b'{"seq":3}\n')
        self.visible(reader)

    def test_cheapest_view_waits_for_full_scan(self):
        reader = self.warm()
        self.wal.write_bytes(b"broken\n")
        with patch.object(Path, "open", side_effect=AssertionError("cheap read")), \
                patch.object(os, "open", side_effect=AssertionError("cheap descriptor read")):
            self.assertEqual(reader.unsettled_run_ids(), [])
        self.visible(reader)
        self.assertEqual(reader.unsettled_run_ids(), [self.folder.name])
        self.wal.write_bytes(self.rows)
        self.assertEqual(reader.unsettled_run_ids(), [self.folder.name])
        self.assertEqual(reader.live_run_ids(), [])
        self.assertEqual(reader.unsettled_run_ids(), [])

    def test_runtime_validator_change_cannot_inherit_old_proof(self):
        reader = self.warm()
        with patch.object(rm, "_WAL_ABI", b"updated rules"), \
                patch.object(reader, "_last_event_seq", wraps=reader._last_event_seq) as parse:
            self.assertEqual(reader.live_run_ids(), [])
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(reader.live_run_ids(), [])
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(reader.verified_wal_hits, 1)

    def test_bad_wal_open_after_a_valid_scan(self):
        reader = self.warm()
        original = os.open
        def fail_wal(path, *args, **kwargs):
            if path == self.wal:
                raise PermissionError("WAL unavailable")
            return original(path, *args, **kwargs)
        with patch.object(os, "open", side_effect=fail_wal):
            self.visible(reader)
            self.visible(reader)
        self.assertEqual(reader.live_run_ids(), [])

    def test_unverified_guard_and_reversible_switch(self):
        self.manifest.write_text('{"status":"cancelled","event_seq":2,"resume_stale_guard":{"phase":"closed"}}')
        reader = self.warm()
        self.assertEqual(reader.unsettled_run_ids(), [self.folder.name])
        with self.fixed_metadata(reader):
            self.replace_at_same_time(self.manifest, self.manifest.read_bytes().replace(b'closed', b'active'))
            self.visible(reader)
        self.wal.write_bytes(self.rows + b'{"seq":3,"kind":"resume_stale_reopened"}\n')
        self.visible(reader)
        self.visible(reader)


@unittest.skipUnless(os.name == "posix", "Linux isolated review")
class ReviewWal(unittest.TestCase):
    setUp = RestartWal.setUp
    warm = TerminalContent.warm
    visible = TerminalContent.visible

    def test_fifo_between_signature_and_open_is_not_a_wait(self):
        import signal

        def timeout(*args):
            raise AssertionError("open waited for FIFO writer")

        for path in (self.manifest, self.wal):
            with self.subTest(file=path.name):
                reader = self.warm()
                previous = signal.signal(signal.SIGALRM, timeout)
                sig = reader._settled_signature
                old = path.read_bytes()
                changed = []
                def replace(name):
                    before = sig(name)
                    if not changed:
                        changed.append(True)
                        path.unlink()
                        os.mkfifo(path)
                    return before

                try:
                    with patch.object(reader, "_settled_signature", side_effect=replace):
                        signal.setitimer(signal.ITIMER_REAL, 1)
                        self.visible(reader)
                        self.assertTrue(changed)
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                    signal.signal(signal.SIGALRM, previous)
                    path.unlink(missing_ok=True)
                    path.write_bytes(old)

    def test_listing_io_cannot_hide_known_run(self):
        for target in (self.folder.parent, self.folder.parent.parent):
            for error in (PermissionError, OSError):
                with self.subTest(folder=target.name, error=error.__name__):
                    self.wal.write_bytes(self.rows)
                    reader = self.warm()
                    self.wal.write_bytes(b"bad\n")
                    scan = os.scandir
                    def deny(path):
                        if not isinstance(path, int) and Path(path) == target:
                            raise error("listing unavailable")
                        return scan(path)
                    with patch.object(os, "scandir", side_effect=deny):
                        self.visible(reader)
                        self.visible(reader)
                    self.assertEqual(reader.unsettled_run_ids(), [self.folder.name])
                    self.visible(reader)

    def test_listing_failure_does_not_discard_partial_names(self):
        scan = os.scandir
        class Partial:
            def __enter__(inner):
                return iter(inner)
            def __iter__(inner):
                with scan(self.folder.parent) as entries:
                    yield next(entries)
                    raise OSError("short listing")
            def __exit__(inner, *args):
                pass

        def partial(path):
            return Partial() if Path(path) == self.folder.parent else scan(path)

        self.wal.write_bytes(b"bad\n")
        with patch.object(os, "scandir", side_effect=partial):
            self.visible(rm.RunManager(self.root))

    def test_changed_digit_policy_also_rechecks_manifest(self):
        import sys
        if not hasattr(sys, "set_int_max_str_digits"):
            self.skipTest("interpreter does not expose digit policy")
        self.manifest.write_bytes(self.manifest.read_bytes()[:-1] + b',"n":' + b'1' * 800 + b'}')
        old = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(1000)
            reader = self.warm()
            sys.set_int_max_str_digits(640)
            self.visible(rm.RunManager(self.root))
            self.visible(reader)
        finally:
            sys.set_int_max_str_digits(old)

    def test_strict_complete_rows_are_utf8_unambiguous_json(self):
        for first in (b'{"seq":9,"seq":1}', b'{"seq":1,"payload":NaN}',
                      '{"seq":1}'.encode("utf-16"), b'\xef\xbb\xbf{"seq":1}'):
            for enabled in (True, False):
                with self.subTest(first=first[:15], enabled=enabled):
                    self.wal.write_bytes(first + b'\n{"seq":2}\n')
                    reader = rm.RunManager(self.root)
                    reader.use_verified_wals = enabled
                    self.visible(reader)
                    self.visible(reader)

    def test_first_and_interior_row_budget_includes_joined_fragments(self):
        for pad in (1, 2):
            size = 65536
            first = b'{"seq":1}'
            last = b'{"seq":2}'
            prefix = first if pad == 1 else last
            row = prefix + b' ' * (size - len(prefix))
            for extra in (0, 1):
                with self.subTest(pad=pad, extra=extra), \
                        patch.object(rm, "MAX_ARCHIVE_OBJECT_SIZE", size), \
                        patch.object(rm, "_WAL_SNAPSHOT_MAX", 1024):
                    value = row + b' ' * extra
                    rows = [value, last] if pad == 1 else [first, value]
                    self.wal.write_bytes(b'\n'.join(rows) + b'\n')
                    if extra:
                        self.visible(rm.RunManager(self.root))
                    else:
                        self.warm()

    def test_strict_reverse_short_read_cannot_bless_shorter_valid_bytes(self):
        import io
        data = self.rows + b'{"seq":3}\n'
        class Short(io.BytesIO):
            def read(inner, size=-1):
                return super().read(len(self.rows) if size == len(data) else size)
        reader = rm.RunManager(self.root)
        with patch.object(rm.io, "BytesIO", Short), self.assertRaises(rm.RunError):
            reader._last_event_seq(self.folder, strict=True, snapshot=data)

    def test_older_scan_cannot_republish_after_newer_detection(self):
        reader = self.warm()
        inspect = reader._inspect_terminal
        first = []
        def overlap(*args):
            answer = inspect(*args)
            if not first:
                first.append(True)
                self.wal.write_bytes(b"bad\n")
                self.visible(reader)
            return answer
        with patch.object(reader, "_inspect_terminal", side_effect=overlap):
            reader.live_run_ids()
        self.assertTrue(first)
        self.assertEqual(reader.unsettled_run_ids(), [self.folder.name])
        self.assertNotIn(self.folder.name, reader._settled)

    def test_ambiguous_id_cannot_be_settled_by_second_directory(self):
        other = self.folder.parent.parent / "2027-01" / self.folder.name
        other.mkdir(parents=True)
        (other / "manifest.json").write_bytes(self.manifest.read_bytes())
        (other / "events.jsonl").write_bytes(self.rows)
        self.wal.write_bytes(b"bad\n")
        reader = rm.RunManager(self.root)
        self.visible(reader)
        self.visible(reader)
        with self.assertRaises(rm.RunConflict):
            reader.manifest(self.folder.name)

    def test_legacy_retention_and_orphan_wal_stay_visible(self):
        reader = self.warm()
        self.wal.unlink()
        self.visible(reader)
        self.assertEqual(list(reader._iter_events_reverse(self.folder, strict=True)), [])
        self.assertEqual(list(reader._iter_events(self.folder, strict=True)), [])
        self.wal.write_bytes(self.rows)
        self.manifest.unlink()
        self.visible(reader)
        self.visible(rm.RunManager(self.root))

    def test_unverified_cache_cannot_hide_newly_detected_damage(self):
        reader = self.warm()
        self.wal.write_bytes(b"bad\n")
        self.visible(reader)
        reader._cache_settled(self.folder.name, self.manifest)
        self.assertEqual(reader.unsettled_run_ids(), [self.folder.name])
        self.visible(reader)

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "descriptor observation needs procfs")
    def test_stream_short_io_is_not_a_proof_even_on_reuse(self):
        import io
        real = os.fdopen
        class Short(io.BufferedReader):
            def read(inner, size=-1):
                return super().read(size)[:-1]
        def short(fd, *args, **kwargs):
            if Path(os.readlink(f"/proc/self/fd/{fd}")) == self.wal:
                return Short(io.FileIO(fd, "rb"))
            return real(fd, *args, **kwargs)
        for limit in (1, 1024):
            with self.subTest(limit=limit), patch.object(rm, "_WAL_SNAPSHOT_MAX", limit):
                reader = self.warm(verified=False)
                with patch.object(os, "fdopen", side_effect=short):
                    self.visible(reader)
                    self.visible(reader)

    def test_false_non_object_guard_is_not_a_verdict(self):
        for guard in (False, [], "", 0):
            with self.subTest(guard=guard):
                self.manifest.write_text(json.dumps(dict(
                    status="cancelled", event_seq=2, resume_stale_guard=guard)))
                self.visible(rm.RunManager(self.root))


def _deny_manifest_open(target, error):
    """Cover descriptor reads in addition to the existing Path.open faults."""
    original = os.open
    def deny(path, *args, **kwargs):
        if path == target:
            raise error
        return original(path, *args, **kwargs)
    return patch.object(os, "open", side_effect=deny)


class ReplayCursor(unittest.TestCase):
    def test_only_valid_tail_can_advance_manifest(self):
        for mode in ("valid", "missing", "negative", "null", "duplicate", "dec", "gap", "kind"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                self._exercise(Path(tmp), mode)

    def _exercise(self, base, mode):
        from test_run_manager import RunManagerBase

        manager = rm.RunManager(base)
        rid = RunManagerBase().create(mode, manager=manager).run_id
        root = manager.path(rid)
        manifest, wal = root / "manifest.json", root / "events.jsonl"
        doc = json.loads(manifest.read_bytes())
        if mode == "missing":
            del doc["event_seq"]
        elif mode in ("negative", "null"):
            doc["event_seq"] = -1 if mode == "negative" else None
        manifest.write_bytes(json.dumps(doc).encode())

        field = {
            "duplicate": '"seq":0,"seq":2',
            "dec": '"seq":2.5',
            "gap": '"seq":3',
            "kind": '"kind":"noop","seq":2',
        }.get(mode, '"seq":2')
        tail = '{' + field + ',"kind":"status_changed","to_status":"running","run_id":"' + rid + '"}\n'
        with wal.open("ab") as stream:
            stream.write(tail.encode())
        original = manifest.read_bytes(), wal.read_bytes()
        for reader in (manager, rm.RunManager(base)):
            if mode == "valid":
                row = reader.manifest(rid)
                self.assertEqual((row["status"], row["event_seq"]), ("running", 2))
            else:
                with self.assertRaises(rm.RunError):
                    reader.manifest(rid)
                self.assertEqual(original, (manifest.read_bytes(), wal.read_bytes()))
