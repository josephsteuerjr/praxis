"""Regression coverage for bounded group projections on explicit FTS recall."""
import concurrent.futures
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

import memory_fts as f


def msg(mid, text="needle", **fields):
    return dict(kind="message", message_id=mid, topic_id=11, text=text,
                timestamp="2026-12-01T10:00:00Z", **fields)


def encoded(rows):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


class GroupWindowTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, PRAXIS_MEMORY_WHOLE_DOCS="1",
                              PRAXIS_RECALL_LAZY_CANON="1")
        env.start()
        self.addCleanup(env.stop)
        f.clear_path_cache()
        self.addCleanup(f.clear_path_cache)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.mem = self.base / "memory"
        self.path = self.mem / "groups" / "test" / "archive.jsonl"
        self.path.parent.mkdir(parents=True)
        self.src = f.Source(self.path, "memory/groups/test/archive.jsonl",
                            "group_message", "owner")
        self.opts = dict(base=self.base, memory_dir=self.mem)
        self.write([msg(1)])

    def write(self, rows, mode="w"):
        with self.path.open(mode, encoding="utf-8") as h:
            h.write(encoded(rows))

    def search(self, **kw):
        return f.search("needle", **self.opts, **kw)

    def equivalent(self, stride=1):
        all_rows, _ = f._source_chunks(self.src)
        wanted = {r["chunk_key"] for r in all_rows[::stride]}
        projected = f._group_candidates(self.src, wanted)
        self.assertEqual([r for r in projected if r["chunk_key"] in wanted],
                         all_rows[::stride])
        return all_rows

    def test_multi_block_windows_and_partial_projection(self):
        rows = [msg(i, "т🌿\n" * (i % 39), refs=[str(i)], supersedes=[str(i-1)],
                    visibility="private" if i % 32 else "public",
                    media={"z": "zz", "a": "aaa"}) for i in range(1, 1050)]
        rows[777]["text"] = "界" * 17000
        self.write(rows)
        full = self.equivalent()
        self.assertGreater(len(full), 10)
        self.assertEqual(len(f._GROUP_LENGTHS.blocks), 3)
        self.assertTrue(any("512" in r["refs"] and "513" in r["refs"] for r in full))
        self.equivalent(3)
        self.assertEqual([], f._group_candidates(self.src, {"win:bogus"}))
        self.write([msg(1050, "tail")], "a")
        self.equivalent(2)
        self.assertEqual(len(f._GROUP_LENGTHS.blocks), 4)

    def test_boundary_edits_deletes_unknown_topic(self):
        self.write([msg(i) for i in range(1, 540)])
        self.equivalent()
        self.write([msg(512, "current", edited_at="2026-12-05"),
                    msg(512, "obsolete", edited_at="2026-12-04"),
                    dict(kind="deletion", message_id=513, topic_id=11),
                    msg(513, "later", edited_at="2026-12-06"),
                    dict(kind="deletion", message_id=999),
                    msg(999, "unknown-tombstone")], "a")
        body = "\n".join(r["text"] for r in self.equivalent())
        self.assertIn("current", body)
        for text in ("obsolete", "later", "unknown-tombstone"):
            self.assertNotIn(text, body)

    def test_duplicate_keys_and_corrupt_tail(self):
        self.write([msg(1, "x" * 5000, id="a"), msg(2, "match", event_id="a")])
        self.assertIn(":duplicate:", self.equivalent()[-1]["chunk_key"])
        self.assertFalse(f._GROUP_LENGTHS.blocks)
        self.write([msg(1), {"kind": "message", "message_id": "bad"}])
        with self.path.open("ab") as h:
            h.write(b'null\n{"truncated"')
        self.equivalent()
        self.assertFalse(f._GROUP_LENGTHS.blocks)
        self.path.write_bytes(b"")
        self.assertEqual([], self.equivalent())

    def test_does_not_cache_text_or_renew_ttl(self):
        box = f._GROUP_LENGTHS
        block = [encoded([msg(i, "PRIVATE_MARKER")]) for i in (1, 2)]
        with mock.patch.object(f.time, "monotonic", return_value=9) as now:
            box.lengths(block)
            key, (deadline, packed) = next(iter(box.blocks.items()))
            self.assertEqual((len(key), len(packed), box.used), (32, 4, 36))
            now.return_value = deadline - .01
            box.lengths(block)
            self.assertEqual(box.blocks[key][0], deadline)
            now.return_value = deadline
            box.lengths([encoded([msg(3)])])
            self.assertNotIn(key, box.blocks)
        f.clear_path_cache()
        self.assertEqual((len(box.blocks), box.used), (0, 0))

    def test_concurrent_misses_and_eviction(self):
        box = f._GROUP_LENGTHS
        def put(i):
            return box.lengths([encoded([msg(i)])] * 16)
        with mock.patch.object(f, "_GROUP_CACHE_BYTES", 256):
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                got = list(pool.map(put, [1] * 30 + list(range(2, 114))))
            self.assertEqual(len(set(got)), 1)
            self.assertEqual(box.used, 256)
            self.assertEqual(len(box.blocks), 4)
        for i in range(610):
            box.lengths([encoded([msg(i)])])
        self.assertEqual((len(box.blocks), box.used), (512, 512 * 34))

    def test_stale_index_same_size_mtime_and_visibility(self):
        self.write([msg(1, visibility="public")])
        f.rebuild(**self.opts)
        self.assertTrue(self.search(scope="public"))
        st = self.path.stat()
        self.write([msg(1, visibility="public", text="silent")])
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(self.path.stat().st_size, st.st_size)
        self.assertEqual(self.search(), [])
        self.write([msg(1, visibility="owner")])
        self.assertEqual(self.search(scope="public"), [])
        f.rebuild(**self.opts)
        self.assertTrue(self.search())
        self.assertEqual(self.search(scope="public"), [])
        with sqlite3.connect(f._db_path(self.mem)) as db:
            db.execute("UPDATE chunks SET visibility='public'")
        db.close()
        self.assertEqual(self.search(scope="public"), [])
        self.assertEqual(self.search(), [])

    def test_mixed_window_inherits_private(self):
        self.write([msg(1, visibility="public"), msg(2, "hidden", visibility="private")])
        f.rebuild(**self.opts)
        self.assertTrue(self.search())
        self.assertEqual(self.search(scope="public"), [])
        self.write([dict(kind="deletion", message_id=1, topic_id=11, original_known=True)], "a")
        self.assertEqual(self.search(), [])
        f.rebuild(**self.opts)
        self.assertEqual(self.search(), [])

    def test_write_after_validation_drops_all_windows(self):
        self.write([msg(i, "needle " + "x" * 4400) for i in range(1, 4)])
        f.rebuild(**self.opts)
        self.assertEqual(len(self.search()), 3)
        validate = f._canonical_row_ok
        gate = threading.Barrier(5, timeout=15)
        local = threading.local()
        def intercept(*a, **kw):
            ok = validate(*a, **kw)
            if not getattr(local, "seen", False):
                local.seen = True
                gate.wait()
                gate.wait()
            return ok
        with mock.patch.object(f, "_canonical_row_ok", intercept), \
                mock.patch.object(f, "request_refresh") as refresh, \
                concurrent.futures.ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(self.search) for _ in range(4)]
            gate.wait()
            self.write([dict(kind="deletion", message_id=1, topic_id=11)], "a")
            gate.wait()
            for item in jobs:
                self.assertEqual(item.result(10), [])
            self.assertEqual(refresh.call_count, 4)
        f.rebuild(**self.opts)
        self.assertEqual(len(self.search()), 2)

    def test_path_disappears_or_read_fails(self):
        f.rebuild(**self.opts)
        self.assertTrue(self.search())
        old = f._group_candidates
        def moved(*args, **kw):
            result = old(*args, **kw)
            self.path.rename(self.path.with_suffix(".old"))
            return result
        with mock.patch.object(f, "_group_candidates", moved):
            self.assertEqual(self.search(), [])
        self.write([msg(1)])
        real_open = Path.open
        def deny(p, *args, **kw):
            if p == self.path:
                raise PermissionError
            return real_open(p, *args, **kw)
        with mock.patch.object(Path, "open", deny):
            self.assertEqual(self.search(), [])

    @unittest.skipIf(os.name == "nt", "requires POSIX symlink semantics")
    def test_parent_retarget(self):
        f.rebuild(**self.opts)
        self.assertTrue(self.search())
        old = f._group_candidates
        other = self.base / "elsewhere"
        other.mkdir()
        (other / self.path.name).write_text(encoded([msg(1, "changed")]))
        def moved(*args, **kw):
            result = old(*args, **kw)
            self.path.parent.rename(self.path.parent.with_name("old"))
            self.path.parent.symlink_to(other, target_is_directory=True)
            return result
        with mock.patch.object(f, "_group_candidates", moved):
            self.assertEqual(self.search(), [])
        self.assertEqual(self.search(), [])

    def test_audit_automatic_and_legacy_bypass(self):
        f.rebuild(**self.opts)
        with mock.patch.object(f, "_group_candidates", side_effect=AssertionError):
            self.assertTrue(self.search(purpose="audit"))
            self.search(purpose="automatic")
            with mock.patch.dict(os.environ, PRAXIS_MEMORY_WHOLE_DOCS="0"):
                f.rebuild(**self.opts)
                self.assertTrue(self.search())


if __name__ == "__main__":
    unittest.main()
