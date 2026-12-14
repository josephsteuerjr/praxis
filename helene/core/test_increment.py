"""Differential checks against the canonical reader, no copied memory."""
import os
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch
import archive_repair as ar
import group_context as group
import memory_life as life
import memory_provenance as provenance
import room_revisions as rr


class Increment(unittest.TestCase):
    def setUp(self):
        self.assertEqual(Path(life.__file__).parent, Path(rr.__file__).parent)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(life, EVENTS_DIR=self.root, _EVENTS_CACHE={},
                                         _EVENT_LOOKUPS={}, _EVENTS_CACHE_LIMIT=8000000))
        self.enterContext(patch.dict(os.environ, PRAXIS_EVENTS_CACHE="on"))
        self.routes = {}
        self.enterContext(patch.object(life, "_place_read_resolver",
                  side_effect=lambda: (self.routes, lambda k: self.routes.get(k, k))))
        self.enterContext(patch.object(rr, "_slots", rr.OrderedDict()))
        self.peer = "-777"

    def add(self, eid, sid, ts=1000, chat=None, **kw):
        row = dict(id=eid, ts=life._utc_iso(ts), kind="conversation_message",
                   chat_id=chat or self.peer, source="telegram", source_id=sid,
                   direction="in", text="test\u2028text", dedupe_key=eid,
                   meta=dict(is_dm=False))
        row.update(kw)
        life._append_record(row)
        return row

    def check(self, peer=None, *, fast=True):
        peer = peer or self.peer
        view, rows = rr.read(peer, peer)
        # Compare to direct file reads, avoiding any change to cached day identities.
        with patch.object(life, "events_cache_enabled", return_value=False):
            messages = life.iter_events(chat_id=peer, kinds={"conversation_message"}, strict=True)
        if not fast:
            self.assertIsNone(view)
            self.assertEqual(rows, messages)
            return
        self.assertIsNone(rows)
        chosen = provenance.current_conversation_events(messages)
        current = {r["id"] for r in chosen}
        self.assertEqual(view.current, current)
        covered = set(sorted(current)[::5])
        self.assertEqual(view.uncovered(covered), [r for r in chosen if r["id"] not in covered])
        self.assertEqual(view.dedupe(), [{"id": r["id"], "key": r["dedupe_key"]}
                                        for r in messages if r.get("dedupe_key")][-400:])
        self.assertEqual(view.telegram, life.epoch_telegram_rows(messages, peer))
        exact, rev, line, deleted = {}, {}, {}, set()
        for mid, eid, signature, is_delete in view.telegram:
            exact[signature] = (*exact.get(signature, ()), eid)
            if ":edit:" in signature[0] or signature[0].endswith(":delete"):
                rev[signature[:2]] = (*rev.get(signature[:2], ()), eid)
            if eid in current:
                line[mid] = (eid,)
                if is_delete:
                    deleted.add(mid)
        self.assertEqual(view.joins(), (exact, rev, line, deleted))
        return view

    def test_equal_rank_and_reverse_input(self):
        first = self.add("z", "1:edit:x")
        before = self.check()
        late = self.add("a", "1:edit:x")
        self.assertEqual(provenance.current_conversation_events([first, late]), [late])
        after = self.check()
        self.assertEqual(after.current, {"z"})
        self.assertEqual(len(before.telegram), 1)
        self.assertEqual(len(after.telegram), 2)
        with patch.object(provenance, "_revision_rank", wraps=provenance._revision_rank) as rank:
            rr.read(self.peer, self.peer)
            self.assertEqual(rank.call_count, 0)
            self.add("q", "1:delete")
            frozen = rr.read(self.peer, self.peer)[0]
            self.assertEqual(rank.call_count, 1)
        frozen.joins()[3].clear()
        self.assertEqual(frozen.deleted, {1})
        self.assertEqual(after.deleted, set())
        self.add("r", "1:edit:y", ts=9000)
        self.assertEqual(self.check().current, {"q"})

    def test_external_replacement_previous_day_removal_and_short_tail(self):
        self.add("a", "1")
        self.add("b", "2", ts=91000)
        old = self.check()
        p = life._event_file(1000)
        other = p.with_suffix(".tmp")
        other.write_bytes(p.read_bytes().replace(b"test", b"TEST"))
        stamp = p.stat().st_mtime_ns
        os.utime(other, ns=(stamp, stamp))
        other.replace(p)
        self.assertNotEqual(self.check().by_id["a"]["text"], old.by_id["a"]["text"])
        p.write_bytes(p.read_bytes().rstrip())
        self.check(fast=False)
        self.add("c", "3")
        self.check()
        p.unlink()
        self.assertEqual(self.check().current, {"b"})

    def test_changed_membership_both_directions(self):
        topic = self.peer + "__topic__4"
        self.add("a", "1")
        self.add("b", "1:delete", chat=topic)
        self.assertEqual(self.check().current, {"a"})
        self.routes[topic] = self.peer
        self.assertEqual(self.check().current, {"b"})
        self.routes.clear()
        self.assertEqual(self.check().current, {"a"})
        self.assertEqual(self.check(topic).current, {"b"})

    def test_duplicate_and_disabled_and_failed_read(self):
        self.add("a", "1")
        self.check()
        with patch.object(life, "events_cache_enabled", return_value=False):
            self.check(fast=False)
        with patch.object(life, "_event_file_records", return_value=[]):
            self.assertEqual(rr.read(self.peer, self.peer), (None, []))
        self.check()
        self.add("a", "2")
        self.check(fast=False)

    def test_reordered_multi_day_batches_and_dedupe_window(self):
        rng = random.Random(1312)
        for i in range(510):
            mid = str(rng.randrange(1, 150))
            sid = mid + rng.choice(["", ":edit:1", ":edit:2", ":delete"])
            self.add(str(i), sid, ts=rng.choice([1000, 1002, 1005, 93000]),
                     source="other" if i % 15 == 0 else "telegram",
                     dedupe_key="" if i % 7 == 0 else str(i))
            if i % 37 == 0 or i == 509:
                self.check()
        self.assertEqual(len(self.check().dedupe()), 400)

    def test_archive_rechecks_every_byte_after_hit(self):
        import test_archive_repair_2710 as archive_fixture
        f = archive_fixture.ArchiveRepair()
        f.setUp()
        self.addCleanup(f.doCleanups)
        before = f.sources()
        prepared, _ = f.fold(before)
        peer = before["scope"]["peer_id"]
        public = ar.receipts(peer)
        public[0]["_verified_spans"] = [(7, 9, "unrelated")]
        projected = {"rows": list(before["rows"])}
        ar.project(projected, public)
        self.assertTrue(any("archive_maintenance_compact" in r for r in projected["rows"]))
        old = ar.receipts(peer, _frame=True)
        self.assertEqual(len(old), 1)
        with patch.object(ar, "verify", side_effect=AssertionError("cache missed")):
            self.assertEqual(ar.receipts(peer, _frame=True), old)
        path = group.archive_path(peer)
        raw = path.read_bytes()
        stamp = path.stat().st_mtime_ns
        path.write_bytes(raw.replace(b"exact source 1", b"other source 1"))
        os.utime(path, ns=(stamp, stamp))
        self.assertEqual(ar.receipts(peer, _frame=True), [])
        path.write_bytes(raw)
        self.assertEqual(ar.receipts(peer, _frame=True), old)
        receipt = ar.directory(peer) / (prepared["selection"] + ".json")
        receipt.write_bytes(receipt.read_bytes().replace(b"exact source 1", b"other source 1"))
        self.assertEqual(ar.receipts(peer, _frame=True), [])

    def test_foreign_suffix_after_local_appends_reuses_only_verified_prefix(self):
        self.add("a", "1")
        old = self.check()
        self.add("b", "1:edit:x")
        self.add("c", "2")
        with patch.object(life, "_note_indexed_append", return_value=None):
            self.add("x", "2:delete", ts=900)
            self.add("d", "3", ts=1200)
        with patch.object(rr, "_build", side_effect=AssertionError("unexpected rebuild")):
            after = self.check()
        self.assertEqual(len(old.telegram), 1)
        self.assertEqual(after.deleted, {2})
        self.assertEqual(after.current, {"b", "x", "d"})

    def test_strict_reread_keeps_generation_not_projection_identity(self):
        self.add("a", "1")
        proof = life._RevisionProjection(None, self.peer, None, None)
        rr.read(self.peer, self.peer, proof)
        day = life._event_file(1000)
        first = life._event_file_records(day)
        fresh = life._event_file_records(day, strict=True)
        self.assertIsNot(first, fresh)
        self.assertIs(first._generation, fresh._generation)
        self.assertFalse(proof._same_days(self.peer))
        with patch.object(rr, "_build", side_effect=AssertionError("rebuild")):
            self.check()

    def test_same_size_rewrite_then_suffix_invalidates_prefix(self):
        self.add("a", "1", meta={"is_dm": True})
        old = self.check()
        day = life._event_file(1000)
        raw = day.read_bytes()
        new = raw.replace(b'"is_dm":true', b'"is_dm":1   ')
        self.assertNotEqual(raw, new)
        self.assertEqual(len(raw), len(new))
        day.write_bytes(new)
        with patch.object(life, "_note_indexed_append", return_value=None):
            self.add("b", "2")
        with patch.object(rr, "_build", wraps=rr._build) as build:
            fresh = self.check()
        self.assertEqual(build.call_count, 1)
        self.assertIs(old.by_id["a"]["meta"]["is_dm"], True)
        self.assertIs(type(fresh.by_id["a"]["meta"]["is_dm"]), int)

    def test_tolerated_bad_line_cannot_prove_new_bytes(self):
        self.add("a", "1")
        day = life._event_file(1000)
        with day.open("ab") as out:
            out.write(b'bad-json\n')
        first, _ = rr.read(self.peer, self.peer)
        self.assertEqual(first.current, {"a"})
        with self.assertRaises(ValueError):
            life._event_file_records(day, strict=True)
        with patch.object(life, "_note_indexed_append", return_value=None):
            self.add("b", "2")
        with patch.object(rr, "_build", wraps=rr._build) as build:
            fresh, _ = rr.read(self.peer, self.peer)
        self.assertEqual(build.call_count, 1)
        self.assertEqual(fresh.current, {"a", "b"})

    def test_new_days_extend_but_historical_insertion_rebuilds(self):
        self.add("a", "1")
        self.check()
        self.add("c", "1:delete", ts=178000)
        self.add("d", "2", ts=268000)
        with patch.object(rr, "_build", side_effect=AssertionError("new days")):
            self.assertEqual(self.check().current, {"c", "d"})
        self.add("b", "2:edit:x", ts=99000)
        with patch.object(rr, "_build", wraps=rr._build) as build:
            self.check()
        self.assertEqual(build.call_count, 1)

    def test_simultaneous_reparse_cannot_publish_an_old_branch(self):
        self.add("a", "1")
        self.check()
        day = life._event_file(1000)
        with patch.object(life, "_note_indexed_append", return_value=None):
            self.add("b", "2")
        original = life._EventDay._index_bytes
        winner = []
        def race(parsed, data, previous, signature):
            original(parsed, data, previous, signature)
            with patch.object(life._EventDay, "_index_bytes", original):
                day.write_bytes(data.replace(b'"id":"b"', b'"id":"x"'))
                winner.append(life._event_file_records(day))
        with patch.object(life._EventDay, "_index_bytes", race):
            late = life._event_file_records(day)
        self.assertNotIsInstance(late, life._EventDay)
        self.assertIs(life._event_file_records(day), winner[0])
        self.assertEqual(self.check().current, {"a", "x"})
