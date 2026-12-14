"""Strict equivalence checks for the hot and cold paths of the evidence reader."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import memory_provenance as mp


STAMP = "2024-02-29T21:40:05.001Z"


def event(n, source="1"):
    return dict(schema="praxis.life.event.v1", id=f"evt-20240229T214005001234Z-{n:08x}",
                ts=STAMP, chat_id="-77", stream="-77", actor="a", direction="in",
                text=f"row {n}", source="telegram", source_id=source, salience=1,
                kind="conversation_message", refs=[], meta={"is_dm": False})


def line(row):
    return json.dumps(row, ensure_ascii=False) + "\n"


class StrictReader(unittest.TestCase):
    def test_strict_clock_and_millisecond_identity(self):
        for stamp in (STAMP, "2024-02-29T24:00:00.000Z", "2024-02-29T23:59:60.000Z",
                      "2024-13-01T00:00:00.000Z", "2023-02-29T00:00:00.000Z",
                      "0999-12-31T23:59:59.999Z", "٢٠٢٤-02-29T21:40:05.001Z"):
            try:
                want = dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.timezone.utc)
            except ValueError:
                want = None
            self.assertEqual(mp._utc_millis(stamp), want, stamp)
        for bad in (STAMP + "\n", STAMP.lower(), STAMP[:-2] + "Z", STAMP[:-1] + "+00:00"):
            self.assertIsNone(mp._utc_millis(bad))
        for pattern, tag in ((mp._EVENT_ID_RE, "evt"), (mp._COMPACT_ID_RE, "cmp")):
            eid = event(1)["id"].replace("evt", tag)
            self.assertTrue(mp._id_matches_timestamp(eid, STAMP, pattern))
            for old, new in (("2024", "2023"), ("214005", "214006"), ("001234", "002234")):
                self.assertFalse(mp._id_matches_timestamp(eid.replace(old, new), STAMP, pattern))

    def test_duplicate_keys_at_any_depth_including_escaped_spelling(self):
        for bad in ('{"x":1,"x":1}', '{"x":[{"b":1,"\\u0062":1}]}', '{"x":1} trailing'):
            self.assertEqual(mp._json_object(bad), {})
            self.assertEqual(mp._json_object('{"x":{"x":2}}'), {"x": {"x": 2}})

    def test_revision_markers_and_order_change_without_id_change(self):
        plain = dict(event(1), meta={})
        self.assertIsNone(mp.telegram_revision(plain))
        self.assertIsNone(mp.telegram_revision(dict(plain, source_id="²")))
        original = dict(event(1), source_id="٠١")
        first = event(2, "1:edit:1")
        second = dict(event(3, "1:edit:2"), chat_id="-77__topic__4")
        rows = [original, first, second]
        seen = []
        self.assertEqual(mp.current_conversation_events(
            rows, on_telegram=lambda row, key, deleted: seen.append((row["id"], key, deleted))), [second])
        self.assertEqual(seen, [(row["id"], ("-77", 1), False) for row in rows])
        first["meta"]["revision_order"] = "2"
        self.assertEqual(mp.current_conversation_events(rows), [first])
        second["meta"].update(revision_order=2, observed_at=STAMP)
        first["meta"]["observed_at"] = STAMP.replace("001", "002")
        self.assertEqual(mp.current_conversation_events(rows), [first])
        second["meta"]["observed_at"] = STAMP.replace("001", "003")
        self.assertEqual(mp.current_conversation_events(rows), [second])
        last = dict(event(4, "1:delete"), ts="older")
        self.assertEqual(mp.current_conversation_events([last, *rows]), [last])
        self.assertEqual(mp.current_conversation_event_ids(rows), {second["id"]})


class IncrementalIndex(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "memory"
        self.day = self.root / "life" / "events" / "2024-02-29.jsonl"
        self.day.parent.mkdir(parents=True)
        for cache in (mp._EVIDENCE_CACHE, mp._EVIDENCE_FILE_CACHE, mp._CURRENT_PREFIX_CACHE):
            self.addCleanup(cache.pop, self.root.resolve().as_posix(), None)

    def index(self):
        result = mp.claim_evidence_index(self.root)
        events, dups = mp._event_index(self.root)
        self.assertEqual(result["events"], events)
        self.assertEqual(result["duplicate_events"], dups)
        self.assertEqual(result["current_event_ids"], mp.current_conversation_event_ids(events.values()))
        return result

    def test_append_parses_just_the_suffix_and_keeps_old_view(self):
        old, edit, delete = event(1), event(2, "1:edit:2"), event(3, "1:delete")
        self.day.write_bytes(line(old).encode())
        first = self.index()
        with self.day.open("ab") as f:
            f.write(line(edit).encode())
        with patch.object(mp, "_json_object", wraps=mp._json_object) as decode:
            mp.claim_evidence_index(self.root)
            self.assertEqual(decode.call_count, 1)
        self.assertEqual(self.index()["current_event_ids"], {edit["id"]})
        with self.day.open("ab") as f:
            f.write(line(delete).encode())
        self.assertEqual(self.index()["current_event_ids"], {delete["id"]})
        self.assertEqual(first["current_event_ids"], {old["id"]})
        self.assertEqual(first["events"], {old["id"]: old})
        self.assertEqual(mp.publication_evidence_index(self.root)[0]["current_event_ids"], {delete["id"]})

    def test_mutated_public_row_never_revives_deleted_lineage_on_append(self):
        old, deletion, new = event(1), event(2, "1:delete"), event(3, "3")
        self.day.write_bytes((line(old)+line(deletion)).encode())
        first = self.index()
        first["events"][deletion["id"]]["source_id"] = "2:delete"
        first["events"][deletion["id"]]["meta"]["is_dm"] = True
        with self.day.open("ab") as f:
            f.write(line(new).encode())
        after = self.index()
        self.assertEqual(after["current_event_ids"], {deletion["id"], new["id"]})
        self.assertEqual(after["events"][deletion["id"]], deletion)

    def test_prefix_rewrite_beyond_tail_then_truncate_and_recover(self):
        beginning = line(event(1))
        padding = "".join(line(dict(event(i, str(i)), text="x" * 10_000)) for i in range(2, 10))
        self.day.write_bytes((beginning + padding).encode())
        self.index()
        changed = beginning.replace("row 1", "ROW 1")
        self.day.write_bytes((changed + padding + line(event(10, "10"))).encode())
        self.assertEqual(self.index()["events"][event(1)["id"]]["text"], "ROW 1")
        self.day.write_bytes(beginning[:-4].encode())
        self.assertFalse(self.index()["events"])
        self.day.write_bytes(beginning.encode())
        self.assertEqual(list(self.index()["events"].values()), [event(1)])
        self.day.write_bytes(beginning.encode() + b"\xff")
        self.assertFalse(self.index()["events"])
        self.day.write_bytes(beginning.encode())
        self.assertEqual(list(self.index()["events"].values()), [event(1)])

    def test_duplicate_invalid_row_counts_and_unterminated_suffix(self):
        valid = line(event(1))
        duplicate = valid.replace('"is_dm": false', '"is_dm": true, "is_dm": false')
        self.day.write_text(valid, encoding="utf-8")
        self.index()
        self.day.write_text(valid + duplicate, encoding="utf-8")
        self.assertEqual(self.index()["duplicate_events"], {event(1)["id"]})
        self.assertFalse(self.index()["events"])
        self.day.write_text(valid.rstrip(), encoding="utf-8")
        self.assertEqual(len(self.index()["events"]), 1)
        self.day.write_text(valid.rstrip() + line(event(2)), encoding="utf-8")
        self.assertFalse(self.index()["events"])

    def test_transient_read_miss_is_not_a_completed_prefix(self):
        self.day.write_text(line(event(1)), encoding="utf-8")
        self.index()
        self.day.write_text(line(event(1)) + line(event(2, "1:delete")), encoding="utf-8")
        with patch.object(Path, "read_text", side_effect=OSError("short read")):
            self.assertFalse(mp.claim_evidence_index(self.root)["events"])
        self.assertEqual(self.index()["current_event_ids"], {event(2)["id"]})

    def test_disjoint_proofs_with_shared_dependency_set_survive_only_valid_changes(self):
        self.day.write_text("".join(line(event(n, str(n))) for n in range(1, 21)), encoding="utf-8")
        idx = self.index()
        parsed = {}
        for n in range(1, 21):
            node = f"node-{n}"
            meta = dict(chat_id="-77", source_event_ids=[event(n)["id"]], source_compact_ids=[],
                        tier=1, depth=1, event_count=1, first_ts=STAMP, last_ts=STAMP)
            idx["compacts"][node] = meta
            parsed[node] = (meta, "")
        answers = mp.compact_validity_batch(parsed, idx)
        self.assertTrue(all(answer["valid"] for answer in answers.values()))
        unchanged = {key: value for key, value in idx.items() if not key.startswith("_")}
        mp._carry_resolutions(idx, unchanged)
        self.assertEqual(len(unchanged[mp._RESOLUTION_MEMO_KEY]), len(idx[mp._RESOLUTION_MEMO_KEY]))
        changed = dict(unchanged, current_event_ids=idx["current_event_ids"] - {event(1)["id"]})
        del changed[mp._RESOLUTION_MEMO_KEY], changed[mp._RESOLUTION_DEPS_KEY]
        mp._carry_resolutions(idx, changed)
        self.assertFalse(mp.compact_validity_batch(parsed, changed)["node-1"]["valid"])
        self.assertTrue(mp.compact_validity_batch(parsed, idx)["node-1"]["valid"])


class ReuseInput(unittest.TestCase):
    def test_detached_compact_text_does_not_reread_path(self):
        import memory_provenance as provenance
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.md"
            self.assertEqual(provenance._compact_file_index(missing, root, text="invalid"), ({}, {}))
            with self.assertRaises(ValueError):
                provenance._compact_file_index(missing, root, text="a"*2_000_001)

    def test_exact_membership_not_rediscovered_during_parse(self):
        import memory_life as life
        from unittest.mock import patch
        with patch.object(life, "_member_keys", side_effect=AssertionError("re-read membership")):
            self.assertEqual(life._parse_place_compacts("room", members=()), ({}, False))
