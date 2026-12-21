"""Cold and warm map reads use the same physical window and current policy."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import group_context as g


PEER = "-100823"


class MapReads(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.decoder = g._MapDecoder()
        self.enterContext(patch.multiple(g, BASE=root, GROUPS_DIR=root / "groups",
                                         STATE_DIR=root / "state", _KEY_CACHE={},
                                         _MAP_DECODER=self.decoder))
        self.path = g.archive_path(PEER)

    def say(self, mid, text, *, topic=2, title="", edit=None, order=None):
        self.assertTrue(g.observe_message(
            peer_id=PEER, topic_id=topic, message_id=mid, sender_id=3,
            sender_name="Tester", reply_to_message_id=None, timestamp=mid,
            text=text, topic_title=title, edited_at=edit, revision_order=order,
            origin="live", life_source={"source_id": str(mid), "line": text}))

    def show(self, **kw):
        return g.orientation_bundle(PEER, **{
            "current_topic": 1, "current_members": frozenset({1}),
            "query": "елка", "cross_topics": "map", "confirmed_forum": True,
            **kw})

    def test_reuses_only_parsing_across_appends_and_visibility_changes(self):
        self.say(10, "Ёлка old")
        self.say(11, "other")
        with patch.object(g, "_valid_record", wraps=g._valid_record) as validate:
            start = self.show()
            self.assertIn("Ёлка old", start)
            self.assertEqual(validate.call_count, 2)
            with patch.object(g, "_iter_lines", wraps=g._iter_lines) as lines:
                self.assertEqual(self.show(), start)
                lines.assert_called_once()
            self.assertNotIn("Ёлка old", self.show(current_members=frozenset({1, 2})))
            self.assertNotIn("other", self.show(confirmed_forum=False, query=""))
            self.assertEqual(self.show(cross_topics="off"), "")
            self.assertEqual(validate.call_count, 2)
            self.say(12, "more")
            self.assertIn("more", self.show())
            self.assertEqual(validate.call_count, 3)
            self.assertNotIn("Ёлка old", g.projection_path(PEER).read_text(encoding="utf-8"))
            self.assertNotIn("Ёлка old", g.projection_markdown_path(PEER).read_text(encoding="utf-8"))

    def test_warm_edits_same_second_ambiguous_routes_and_delete(self):
        self.say(20, "елка initial")
        self.assertIn("елка initial", self.show())
        self.say(20, "елка new", edit=30, order=2)
        self.say(20, "елка old", edit=30, order=1)
        self.assertIn("елка new", self.show())
        self.assertNotIn("елка old", self.show())
        self.assertNotIn("initial", self.show())
        self.say(20, "елка ambiguous", topic=3)
        self.assertNotIn("елка", self.show())
        self.say(21, "елка visible")
        self.assertIn("елка visible", self.show())
        self.assertTrue(g.observe_deletion(peer_id=PEER, message_id=21, timestamp=32))
        self.assertNotIn("елка", self.show())
        self.assertNotIn("visible", self.show(confirmed_forum=False))

    def test_replacement_same_length_and_mtime(self):
        self.say(21, "елка AAA", title="title AAA")
        self.assertIn("елка AAA", self.show())
        st = self.path.stat()
        new = self.path.with_suffix(".replacement")
        new.write_bytes(self.path.read_bytes().replace(b"AAA", b"BBB"))
        os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
        new.replace(self.path)
        fresh = self.show()
        self.assertIn("елка BBB", fresh)
        self.assertNotIn("AAA", fresh)

    def test_io_failure_never_serves_cached_rows_or_poisoned_partial_view(self):
        self.say(22, "елка fault")
        self.say(23, "retained")
        expected = self.show()
        original = g._iter_lines

        def partial(*args, **kwargs):
            yield next(iter(original(*args, **kwargs)))
            raise OSError("unreadable tail")

        with patch.object(g, "_iter_lines", partial):
            with self.assertRaises(OSError):
                self.show()
            with self.assertRaises(OSError):
                g.rebuild_projection(PEER)
        self.assertEqual(self.show(), expected)
        self.assertTrue(g.observe_deletion(peer_id=PEER, message_id=22, timestamp=32))
        self.assertNotIn("fault", self.show())

    def test_mixed_newlines_invalid_utf8_and_torn_tail_match_public_reader(self):
        for n in range(1, 7):
            self.say(n, "original")
        lines = self.path.read_bytes().splitlines()
        self.path.write_bytes(lines[0] + b"\r" + lines[1] + b"\r\n" + lines[2] + b"\n"
                              + lines[3].replace(b"original", b"t\xffst") + b"\r\n"
                              + b"invalid\n" + lines[4] + b"\r" + lines[5] + b"\n{")
        for count in (1, 3, 5, 6, 8, 24):
            baseline = list(g.iter_records(PEER, max_records=count, raise_io=True))
            for index in (None, g._ArchiveIndex()):
                fresh = list(g.iter_records(PEER, max_records=count, raise_io=True,
                                            _map=True, index=index))
                self.assertEqual(fresh, baseline)
                if index is not None:
                    self.assertEqual(set(index.routes), set(range(1, 7)))
        with self.assertRaises(UnicodeError):
            list(g.iter_records(PEER, max_records=None, strict=True))

    def test_public_mutations_do_not_enter_cache_and_budget_is_bounded(self):
        self.say(10, "елка first")
        self.say(11, "елка second")
        expected = self.show()
        for other in (next(iter(g.iter_records(PEER))), g.search(PEER, "елка")[0],
                      g.latest_message(PEER, 11)):
            other["text"] = "alien"
            other["life_source"]["line"] = "alien"
        self.assertEqual(expected, self.show())
        decoder = g._MapDecoder(max(map(len, self.path.read_bytes().splitlines(keepends=True))))
        with patch.object(g, "_MAP_DECODER", decoder):
            self.assertEqual(expected, self.show())
            self.assertEqual(len(decoder.rows), 1)
            self.assertLessEqual(decoder.used, decoder.budget)
            self.assertEqual(expected, self.show())
        with patch.object(g, "_MAP_DECODER", g._MapDecoder(0)):
            self.assertEqual(expected, self.show())

    def test_private_preview_and_decoded_rows_do_not_poison_later_reads(self):
        self.say(10, "original")
        p = g._ProjectionPreview()
        g._projection_from_rows(PEER, _preview=p)
        p.states[(2, 10)]["text"] = "modified"
        r = next(iter(g.iter_records(PEER, _map=True, raise_io=True)))
        self.assertEqual(r["text"], "original")
        for value in r.values():
            if isinstance(value, dict):
                value["poison"] = True
        p = g._ProjectionPreview()
        g._projection_from_rows(PEER, _preview=p)
        self.assertEqual(p.states[(2, 10)]["text"], "original")
        self.assertNotIn("poison", json.dumps(p.states[(2, 10)]))

    def test_room_scope_and_no_negative_cache(self):
        self.say(10, "елка here")
        self.assertIn("елка here", self.show())
        raw = self.path.read_bytes()
        self.assertIsNone(self.decoder.read("-100999", raw))
        self.assertEqual(len(self.decoder.rows), 1)
        self.assertIsNone(self.decoder.read(PEER, b"not-json"))
        self.assertEqual(len(self.decoder.rows), 1)

    def test_only_competing_originals_need_time_comparison(self):
        for mid in range(10, 32):
            self.say(mid, "елка original")
        with patch.object(g, "_state_rank", wraps=g._state_rank) as rank:
            self.show()
            rank.assert_not_called()
        # Backfilled originals are not necessarily in timestamp order.
        original = next(iter(g.iter_records(PEER)))
        with self.path.open("a", encoding="utf-8") as out:
            for stamp, text in [(99, "newest"), (42, "older"), (54, "middle")]:
                row = dict(original, timestamp=g._iso(stamp), text=text)
                out.write(json.dumps(row) + "\n")
        out = self.show(query="newest older middle")
        self.assertIn("newest", out)
        self.assertNotIn("older", out)
        self.assertNotIn("middle", out)
        projection = g.projection(PEER)
        self.assertEqual(projection["participants"]["3"]["topics"], ["2"])
        self.assertEqual(projection["topics"]["2"]["participants"], ["3"])
        self.assertEqual(projection["message_count"], 22)
