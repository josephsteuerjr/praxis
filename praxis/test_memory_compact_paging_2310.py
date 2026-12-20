"""Complete compact pages must survive the durable 4000-character model view."""
from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent
import memory_life as ml
import tool_text_en
from run_context import RunContext
from run_manager import RunManager
from test_coverage_vs_current import Base, ROOM


COMPACT = "cmp-20261023T000000000000Z-abcdef12"
META = {"id": COMPACT, "tier": 1, "first_ts": "2026-10-22T00:00:00Z",
        "last_ts": "2026-10-23T00:00:00Z", "events": 3}


def unpack(response):
    header, body = response.split("\n\n", 1)
    _, metadata = header.split("\n", 1)
    return json.loads(metadata), body


def read(**kwargs):
    return agent.tool_memory_compact("read", place=ROOM, compact_id=COMPACT, **kwargs)


class PageAssertions:
    def collect(self, compact_id=COMPACT, manager=None, context=None):
        offset, pinned, pieces = 0, "", []
        for index in range(1000):
            response = agent.tool_memory_compact(
                "read", place=ROOM, compact_id=compact_id,
                start_char=offset, expected_sha256=pinned)
            self.assertLessEqual(len(response), 4000)
            if manager is not None:
                ref = manager.store_result(context.run_id, response,
                                           call_id=f"compact-page-{index}", inline_chars=4000)
                self.assertFalse(ref["inline"]["truncated"])
                visible = agent._result_for_model(ref)
                self.assertTrue(visible.startswith(response + "\n[ResultRef "))
                self.assertNotIn("chars externalized", visible)
            page, body = unpack(response)
            self.assertTrue(page["ok"])
            self.assertEqual(page["compact_id"], compact_id)
            self.assertEqual(page["start_char"], offset)
            self.assertEqual(page["end_char"], offset + len(body))
            if pinned:
                self.assertEqual(page["sha256"], pinned)
            pinned = page["sha256"]
            pieces.append(body)
            if page["eof"]:
                self.assertIsNone(page["next_start_char"])
                result = "".join(pieces)
                self.assertEqual(len(result), page["total_chars"])
                self.assertEqual(hashlib.sha256(result.encode("utf-8")).hexdigest(), pinned)
                return result, pieces
            self.assertEqual(page["next_start_char"], offset + len(body))
            self.assertGreater(page["next_start_char"], offset)
            offset = page["next_start_char"]
        self.fail("compact pagination did not terminate")


class CompactReadPages(PageAssertions, unittest.TestCase):
    def setUp(self):
        self.source = ""
        patcher = mock.patch.object(ml, "read_compact", side_effect=lambda *_: {
            "ok": True, "meta": dict(META), "text": self.source})
        self.backend = patcher.start()
        self.addCleanup(patcher.stop)

    def test_long_unicode_single_line_and_whitespace_tail_survive_model_store(self):
        # More than the former 12000 cap, no line boundary to hide cursor errors.
        self.source = ('Я🐺漢字e\u0301"\\\u2028\u0085' * 2400) + "\n\nХВОСТ\t  \n \t"
        with tempfile.TemporaryDirectory() as directory:
            manager = RunManager(Path(directory))
            context = manager.create(RunContext.create(
                kind="computer", goal="read complete synthetic compact",
                principal_id="telegram:1", scope="owner"), "# Synthetic read\n")
            result, pieces = self.collect(manager=manager, context=context)
        self.assertGreater(len(pieces), 3)
        self.assertEqual(result, self.source)

    def test_first_page_is_complete_in_the_actual_inline_view(self):
        self.source = "середина🐺" * 2000 + "КОНЕЦ"
        # Old signatures support this call, but their 12000-character answer loses
        # its middle at the real 4000-character durable result boundary.
        response = read()
        self.assertLessEqual(len(response), 4000)
        inline = RunManager._inline_text(response, 4000)
        self.assertFalse(inline["truncated"])
        page, body = unpack(response)
        self.assertEqual(body, self.source[:page["next_start_char"]])
        self.assertFalse(page["eof"])

    def test_budget_edges_and_empty_text_reconstruct_exactly(self):
        for size in (0, 1, 3500, 3600, 3999, 4000, 4001, 9999, 10000, 12000, 12001):
            with self.subTest(size=size):
                self.source = "Ж" * size + (" \n\t" if size else "")
                result, _ = self.collect()
                self.assertEqual(result, self.source)

    def test_same_length_rewrite_rejects_continuation_and_can_restart(self):
        self.source = "А" * 15000
        page, _ = unpack(read())
        self.source = "Б" * len(self.source)
        out = json.loads(read(start_char=page["next_start_char"], expected_sha256=page["sha256"]))
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "version_conflict")
        self.assertNotEqual(out["sha256"], page["sha256"])
        self.assertNotIn("text", out)
        result, _ = self.collect()
        self.assertEqual(result, self.source)

    def test_continuation_requires_hash_before_backend_read(self):
        self.assertEqual(json.loads(read(start_char=1))["reason"], "expected_sha256_required")
        self.backend.assert_not_called()

    def test_invalid_offsets_and_hashes_fail_before_backend_read(self):
        for offset in (-1, True, False, 1.5, "2", None):
            with self.subTest(offset=offset):
                self.assertEqual(json.loads(read(start_char=offset))["reason"], "invalid_start_char")
        for digest in ("no", "a" * 63, "a" * 65, "z" * 64):
            with self.subTest(digest=digest):
                self.assertEqual(json.loads(read(expected_sha256=digest))["reason"], "invalid_expected_sha256")
        self.backend.assert_not_called()

    def test_exact_eof_and_out_of_range(self):
        self.source = "хвост🐺 \n"
        digest = hashlib.sha256(self.source.encode()).hexdigest()
        page, body = unpack(read(start_char=len(self.source), expected_sha256=digest.upper()))
        self.assertEqual(body, "")
        self.assertTrue(page["eof"])
        self.assertIsNone(page["next_start_char"])
        out = json.loads(read(start_char=len(self.source) + 1, expected_sha256=digest))
        self.assertEqual(out["reason"], "start_char_out_of_range")
        self.assertEqual(out["total_chars"], len(self.source))

    def test_short_legacy_call_keeps_header_and_complete_body(self):
        self.source = "Я сама записала.\n  "
        response = agent.tool_memory_compact("read", ROOM, COMPACT)
        page, body = unpack(response)
        self.assertTrue(response.startswith(COMPACT + " · tier 1 · "))
        self.assertEqual(body, self.source)
        self.assertTrue(page["eof"])
        self.backend.assert_called_once_with(COMPACT, ROOM)

    def test_missing_unknown_and_unreadable_compacts_keep_existing_responses(self):
        self.assertEqual(agent.tool_memory_compact("read", place=ROOM), "Для read нужен compact_id.")
        for reason in ("unknown_compact", "compact_unreadable"):
            self.backend.side_effect = None
            self.backend.return_value = {"ok": False, "reason": reason}
            self.assertEqual(read(), f"Свёртку {COMPACT} не нашла ({reason}).")

    def test_paging_cannot_mutate_a_compact(self):
        with mock.patch.object(ml, "rewrite_compact_text") as rewrite:
            out = agent.tool_memory_compact("rewrite", ROOM, COMPACT, "replacement", start_char=1)
            self.assertEqual(json.loads(out)["reason"], "paging_only_for_read")
            rewrite.assert_not_called()
        with mock.patch.object(ml, "prepare_authored_fold", return_value={"ok": True}) as prepare:
            self.assertEqual(json.loads(agent.tool_memory_compact("prepare", ROOM)), {"ok": True})
            prepare.assert_called_once_with(ROOM, limit=50, compact_id="", source_kind="auto", budget_chars=48000,
                                            view_chars=agent.context_policy.inline_chars())
            prepare.reset_mock()
            agent.tool_memory_compact("prepare", ROOM, source_kind="hot", budget_chars=96000, limit=500)
            prepare.assert_called_once_with(ROOM, limit=500, compact_id="", source_kind="hot", budget_chars=96000,
                                            view_chars=agent.context_policy.inline_chars())
        with mock.patch.object(ml, "prepare_authored_fold", return_value={"ok": True}) as accept:
            self.assertEqual(json.loads(agent.tool_memory_compact("accept", ROOM)), {"ok": True})
            accept.assert_called_once_with(ROOM, limit=0, compact_id="", source_kind="offer", budget_chars=48000,
                                           view_chars=agent.context_policy.inline_chars())

    def test_schema_and_english_description_explain_the_same_cursor(self):
        tool = agent.MEMORY_COMPACT_TOOL
        props = tool["input_schema"]["properties"]
        self.assertEqual(props["start_char"]["type"], "integer")
        self.assertEqual(props["start_char"]["minimum"], 0)
        self.assertEqual(props["expected_sha256"]["type"], "string")
        self.assertEqual(tool["input_schema"]["required"], ["action"])
        self.assertIn("accept", props["action"]["enum"])
        for language in (tool, tool_text_en.apply([tool])[0]):
            self.assertIn("accept", language["description"])
            self.assertIn("previous_compact", language["description"])
            for term in ("next_start_char", "expected_sha256", "eof", "version_conflict"):
                self.assertIn(term, language["description"])
        coverage = tool_text_en.coverage([tool])
        for field in ("ru_descriptions", "undescribed_params", "stale_translations"):
            self.assertEqual(coverage[field], [])


class FoldOfferProjection(unittest.TestCase):
    def test_pressure_reasons_reach_the_frame_and_legacy_offers_remain_readable(self):
        offers = {
            ROOM: {
                'count': 12, 'tokens': 999, 'keep': 5, 'hi': 10, 'hard_hi': 20,
                'hard': True, 'since': '2026-11-29T00:00:00Z', 'reason': 'token_cap',
                'pressure': {'hard': True, 'hard_reasons': ['token_cap'], 'other_reasons': []},
            },
            'legacy': {
                'count': 3, 'keep': 1, 'hi': 2, 'hard_hi': 4,
                'hard': False, 'since': '2026-11-28T00:00:00Z',
            },
        }
        rows = agent._fold_offer_places(offers)
        current = next(row for row in rows if row['place'] == ROOM)
        self.assertEqual(current['reason'], 'token_cap')
        self.assertEqual(current['pressure']['hard_reasons'], ['token_cap'])
        self.assertNotIn('count', current['pressure'])
        self.assertNotIn('hard', current['pressure'])
        self.assertEqual(current['tokens'], 999)
        legacy = next(row for row in rows if row['place'] == 'legacy')
        self.assertNotIn('reason', legacy)
        self.assertNotIn('tokens', legacy)
        self.assertNotIn('pressure', legacy)


class CanonicalCompactRead(PageAssertions, Base):
    def test_rolling_tool_fits_complete_json_or_refuses_before_selection(self):
        recap = "Суть 🐺 " * 140
        previous = self._compact([self._msg(1, "old")], summary=recap)
        self.assertTrue(ml.rewrite_compact_text(previous["id"], recap, chat_id=ROOM,
                                                open_threads=["Нить 🐺 " * 80])["ok"])
        for i in range(2, 5):
            self._msg(i, ('Новая строка "🐺"\\ ' * 60) + str(i))
        with mock.patch.object(agent.context_policy, "inline_chars", return_value=1000):
            refused = json.loads(agent.tool_memory_compact("prepare", place=ROOM, source_kind="hot"))
        self.assertFalse(refused["ok"], refused)
        self.assertEqual(refused["reason"], "previous_compact_exceeds_tool_view")
        self.assertEqual(refused["previous_compact_id"], previous["id"])
        self.assertNotIn("selection", refused)
        self.assertFalse(list((ml.STATE_DIR / "authored").glob("*.json")))
        exact_view = refused["required_view_chars"]
        with mock.patch.object(agent.context_policy, "inline_chars", return_value=exact_view):
            response = agent.tool_memory_compact("prepare", place=ROOM, source_kind="hot")
        self.assertEqual(len(response), exact_view)
        out = json.loads(response)
        self.assertTrue(out["shown_complete"], out)
        self.assertEqual(len(out["sources"]), 1)
        self.assertEqual(out["remaining_unselected"], 1)
        self.assertEqual(out["previous_compact"]["recap"], recap.strip())
        self.assertTrue(out["previous_compact"]["open_threads"].startswith("- Нить"))

        manager = RunManager(self.tmp / "runs")
        context = manager.create(RunContext.create(kind="computer", goal="synthetic rolling view",
                                 principal_id="telegram:1", scope="owner"), "# Synthetic rolling\n")
        ref = manager.store_result(context.run_id, response, call_id="rolling", inline_chars=exact_view)
        self.assertFalse(ref["inline"]["truncated"])
        self.assertTrue(agent._result_for_model(ref).startswith(response + "\n[ResultRef "))
        folded = ml.apply_authored_fold(ROOM, out["selection"], "Synthetic complete recap.")
        self.assertTrue(folded["ok"], folded)
        self.assertEqual(folded["source_ids"], [out["sources"][0]["id"]])

    def test_oversized_hot_prepare_survives_durable_result_byte_cursor(self):
        self._msg(1, 'canonical source')
        # Explicit hot must retain the newest event; only the first is eligible.
        self._msg(2, 'latest stays hot')
        state = ml.rebuild_state(ROOM)
        hot_before = state['hot']
        events_before = {p: p.read_bytes() for p in ml.EVENTS_DIR.glob('*.jsonl')}
        # Canonical provenance caps conversation text at 20000 chars. Inject a
        # synthetic hot row at the state boundary to exercise the defensive
        # single-source oversize path without weakening that independent guard.
        source = dict(hot_before[0], line=('Я🐺漢字e\u0301"\\' * 15000) + '\nХВОСТ\t  \n')
        synthetic = dict(state, hot=[source, hot_before[1]])
        self.assertGreater(len(source['line']), 96000)
        with mock.patch.object(ml, '_rebuild_state_locked', return_value=synthetic):
            response = agent.tool_memory_compact(
                'prepare', place=ROOM, source_kind='hot', limit=500, budget_chars=96000)
        prepared = json.loads(response)
        self.assertTrue(prepared['ok'], prepared)
        self.assertEqual(prepared['kind'], 'hot')
        self.assertEqual(prepared['sources'], [source])
        self.assertEqual(prepared['sources'][0]['line'], source['line'])
        self.assertEqual(prepared['sources'][0]['id'], source['id'])
        self.assertTrue(prepared['shown_complete'])
        self.assertTrue(prepared['over_size_hint'])
        self.assertEqual(prepared['budget_chars'], 96000)
        self.assertEqual(prepared['source_chars'],
                         len(json.dumps(source, ensure_ascii=False)))
        self.assertGreater(prepared['source_chars'], prepared['budget_chars'])
        self.assertEqual(prepared['remaining_unselected'], 0)
        self.assertEqual(prepared['hot'], 2)

        raw = response.encode('utf-8')
        digest = hashlib.sha256(raw).hexdigest()
        manager = RunManager(self.tmp / 'runs')
        context = manager.create(RunContext.create(
            kind='computer', goal='synthetic oversized hot prepare',
            principal_id='telegram:1', scope='owner'), '# Synthetic prepare\n')
        ref = manager.store_result(context.run_id, response,
                                   call_id='oversized-prepare', inline_chars=4000)
        self.assertTrue(ref['inline']['truncated'])
        self.assertEqual(ref['size'], len(raw))
        self.assertEqual(ref['sha256'], digest)
        self.assertEqual((manager.path(context.run_id) / ref['path']).read_bytes(), raw)
        self.assertIn('[ResultRef ', agent._result_for_model(ref))

        # Reopen durable storage, not a cached response. Non-aligned byte pages
        # deliberately cross UTF-8 characters; text previews are not lossless.
        reader = RunManager(self.tmp / 'runs')
        gathered, offset, pages = bytearray(), 0, 0
        while True:
            page = reader.read_result(context.run_id, ref['result_id'],
                                      byte_offset=offset, byte_limit=4093)
            self.assertEqual(page['size'], len(raw))
            self.assertEqual(page['sha256'], digest)
            self.assertEqual(page['offset'], offset)
            chunk = base64.b64decode(page['data_base64'], validate=True)
            self.assertEqual(page['bytes'], len(chunk))
            self.assertEqual(page['next_offset'], offset + len(chunk))
            self.assertGreater(len(chunk), 0)
            gathered.extend(chunk)
            offset = page['next_offset']
            pages += 1
            if page['eof']:
                break
            self.assertLess(offset, len(raw))
        recovered = bytes(gathered)
        self.assertGreater(pages, 2)
        self.assertEqual(offset, len(raw))
        self.assertEqual(recovered, raw)
        self.assertEqual(hashlib.sha256(recovered).hexdigest(), digest)
        self.assertEqual(json.loads(recovered)['sources'], prepared['sources'])
        self.assertEqual(json.loads(recovered)['sources'][0]['line'], source['line'])
        self.assertEqual(ml.rebuild_state(ROOM)['hot'], hot_before)
        self.assertEqual({p: p.read_bytes() for p in ml.EVENTS_DIR.glob('*.jsonl')}, events_before)
        self.assertEqual(list(ml.COMPACTS_DIR.glob('**/*.json')), [])

    def test_real_compact_pages_preserve_canonical_bytes_and_sources(self):
        meta = self._compact([self._msg(1, "источник"), self._msg(2, "продолжение")],
                             summary=("Моя память🐺漢字\n" * 1800) + "последние слова")
        canonical = ml.BASE / meta["path"]
        before = canonical.read_bytes()
        expected = ml.read_compact(meta["id"], ROOM)["text"]
        result, pieces = self.collect(meta["id"])
        self.assertGreater(len(pieces), 3)
        self.assertEqual(result, expected)
        self.assertEqual(canonical.read_bytes(), before)

    def test_canonical_rewrite_invalidates_old_cursor(self):
        meta = self._compact([self._msg(1, "источник")], summary="старое " * 2200)
        first, _ = unpack(agent.tool_memory_compact("read", ROOM, meta["id"]))
        changed = ml.rewrite_compact_text(meta["id"], "новое " * 2200, chat_id=ROOM)
        self.assertTrue(changed["ok"], changed)
        out = json.loads(agent.tool_memory_compact(
            "read", ROOM, meta["id"], start_char=first["next_start_char"],
            expected_sha256=first["sha256"]))
        self.assertEqual(out["reason"], "version_conflict")
        result, _ = self.collect(meta["id"])
        self.assertEqual(result, ml.read_compact(meta["id"], ROOM)["text"])
        self.assertTrue((ml.BASE / changed["history"]).exists())


if __name__ == "__main__":
    unittest.main()
