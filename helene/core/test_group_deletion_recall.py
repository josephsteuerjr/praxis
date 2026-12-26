"""A terminal group deletion applies to the whole peer in both arrival orders."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import memory_fts as f


class GroupDeletionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.opts = dict(base=root, memory_dir=root / "memory")
        self.path = root / "memory/groups/peer/archive.jsonl"
        self.path.parent.mkdir(parents=True)
        self.message = dict(kind="message", topic_id=21, message_id=42,
                            text="delprobe", timestamp="2026-12-01T10:00:00Z")
        self.gone = dict(kind="deletion", message_id=42, topic_id=None,
                         original_known=False, deleted_at="2026-12-02T10:00:00Z")
        self.addCleanup(f.clear_path_cache)

    def write(self, records, mode="w"):
        with self.path.open(mode, encoding="utf-8") as h:
            h.writelines(json.dumps(r) + "\n" for r in records)

    def test_deletion_before_and_after_across_topics(self):
        for topic in (21, 22, None):
            tomb = dict(self.gone, topic_id=topic, original_known=topic is not None)
            for before in (False, True):
                with self.subTest(topic=topic, before=before):
                    rows = [self.message, dict(self.message, topic_id=22)]
                    rows.insert(0 if before else 2, tomb)
                    rows.append(dict(self.message, topic_id=23, edited_at="2026-12-04"))
                    rows.append(dict(self.message, message_id=43, text="keep"))
                    self.write(rows)
                    current, bad = f._current_group_rows(self.path)
                    self.assertFalse(bad)
                    self.assertEqual([r["message_id"] for r in current if r["kind"] == "message"], [43])
                    self.assertTrue(any(r["kind"] == "deletion" for r in current))

    def test_rebuild_stale_index_and_peer_isolation(self):
        for mode in ("0", "1"):
            with self.subTest(whole_docs=mode), patch.dict(os.environ,
                    PRAXIS_MEMORY_WHOLE_DOCS=mode, PRAXIS_RECALL_LAZY_CANON="1"):
                self.write([self.message])
                other = self.path.parent.with_name("neighbor") / self.path.name
                other.parent.mkdir(exist_ok=True)
                other.write_text(json.dumps(self.message) + "\n", encoding="utf-8")
                f.rebuild(**self.opts)
                self.assertEqual(len(f.search("delprobe", **self.opts)), 2)
                self.write([self.gone], "a")
                for refresh in (False, True):
                    if refresh:
                        f.rebuild(**self.opts)
                    for purpose in ("explicit", "audit"):
                        result = f.search("delprobe", purpose=purpose, **self.opts)
                        self.assertEqual([r["path"] for r in result],
                                         ["memory/groups/neighbor/archive.jsonl"])

    def test_existing_generation_refreshes_only_groups(self):
        self.write([self.message, self.gone])
        (self.opts["memory_dir"] / "profile.md").write_text("unchanged", encoding="utf-8")
        def legacy(source):
            stat = source.path.stat()
            return f"{source.kind}\x00{stat.st_size}\x00{stat.st_mtime_ns}"
        with patch.object(f, "_source_snapshot", legacy), \
                patch.object(f, "_current_group_rows", return_value=([self.message, self.gone], 0)):
            f.rebuild(**self.opts)
            self.assertTrue(f.search("delprobe", **self.opts))
        self.assertEqual(f.search("delprobe", **self.opts), [])
        fresh = f.ensure(**self.opts)
        self.assertFalse(fresh["rebuilt"])
        self.assertEqual(fresh["refreshed"], 1)
        self.assertEqual(f.search("delprobe", **self.opts), [])
        self.assertEqual(f.ensure(**self.opts).get("refreshed", 0), 0)
