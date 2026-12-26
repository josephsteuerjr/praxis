"""Differential checks for the volatile graph against the ordinary resolver."""
import os
from unittest.mock import patch

from test_coverage_vs_current import Base, ROOM
import memory_life as life
import room_graphs as rg


class DependencyGraph(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, PRAXIS_EVENTS_CACHE="on",
                                     PRAXIS_VOLATILE_ROOM_GRAPH="1"))
        self.enterContext(patch.object(rg, "_cached", rg.OrderedDict()))
        self.old = self._msg(301, "old", ts=1000)
        self.other = self._msg(302, "nearby", ts=1001)
        self._compact([self.old, self.other])
        self.assert_graph(hit=False)
        self.assertTrue(rg._cached)

    def assert_graph(self, *, hit):
        with patch.object(life, "_filter_compact_graph", wraps=life._filter_compact_graph) as filtered:
            candidate = life._both_graphs(ROOM, _ordinary=True)
            self.assertEqual(filtered.call_count, 0 if hit else 2)
        ordinary = life._both_graphs(ROOM)
        self.assertEqual(life._revision_graph_inputs(*candidate), life._revision_graph_inputs(*ordinary))
        return candidate

    def test_graph_edit_and_replayed_input(self):
        shown, cover, _ = self.assert_graph(hit=True)
        self.assertTrue(shown)
        first = next(iter(cover.values()))
        first[0]["source_event_ids"].clear()
        self.assert_graph(hit=True)
        self._msg(303, "unrelated", ts=1010)
        self.assert_graph(hit=True)
        life.append_event("conversation_message", chat_id=ROOM, direction="in",
                          actor="Author", text="Author: new", source="telegram",
                          source_id="301:edit:9", ts=1015, dedupe_key="telegram:test:301:edit")
        shown, covered, _ = self.assert_graph(hit=True)
        self.assertFalse(shown)
        self.assertTrue(covered)

    def test_duplicate_identity_and_new_day(self):
        life._append_record(self.old)
        self.assert_graph(hit=False)
        self._msg(400, "tomorrow", ts=90000)
        self.assert_graph(hit=False)

    def test_bad_prefix_appended_suffix_and_removed_day(self):
        path = life._event_file(1000)
        original = path.read_bytes()
        self.assertIn(b"old", original)
        path.write_bytes(original.replace(b"old", b"MOD") + b"bad\n")
        self.assert_graph(hit=False)
        path.unlink()
        self.assert_graph(hit=False)

    def test_metadata_fault_and_explicit_proof_never_use_shortcut(self):
        with patch.object(rg, "_cut", side_effect=OSError("simulated")):
            self.assert_graph(hit=False)
        evidence = rg.proof.claim_evidence_index(life.MEM_DIR)
        with patch.object(rg, "resolve", side_effect=AssertionError("shortcut")):
            life._both_graphs(ROOM, evidence=evidence, _ordinary=True)
            life._both_graphs(ROOM)


    def test_mixed_file_generation_cannot_seed_graph(self):
        graph = next(iter(rg._cached.values()))
        index = rg.proof.claim_evidence_index(graph.root)
        parsed = dict(graph.parsed)
        shown, covered = graph.project(parsed)
        table = rg.proof._EVIDENCE_FILE_CACHE[graph.root.as_posix()]
        name = graph.cut.last[0]
        with patch.dict(table, {name: (("other-generation",), table[name][1])}):
            with self.assertRaises(rg.Miss):
                rg._build(graph.root, graph.place, parsed, index, shown, covered)

    def test_multiple_places_and_late_publisher(self):
        main = next(iter(rg._cached))
        first = rg._cached[main]
        neighbor = (main[0], "other")
        rg._publish(neighbor, None, object())
        self.assert_graph(hit=True)
        self.assertIs(next(iter(rg._cached)), neighbor)
        self.assertEqual(rg.MAX_ROOMS, 4)
        for i in range(2, rg.MAX_ROOMS):
            rg._publish((main[0], str(i)), None, object())
        self.assertIn(neighbor, rg._cached)
        rg._publish((main[0], "overflow"), None, object())
        self.assertEqual(len(rg._cached), rg.MAX_ROOMS)
        self.assertNotIn(neighbor, rg._cached)
        self.assertIs(rg._cached[main], first)
        newer = object()
        rg._publish(main, first, newer)
        rg._publish(main, first, None)
        self.assertIs(rg._cached[main], newer)
