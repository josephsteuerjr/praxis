"""Acting-turn episodic recap: exact selected sources, no auxiliary generation."""
import contextlib
import hashlib
import json
import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
import memory_life as ml
import agent
from test_coverage_vs_current import Base, OTHER, ROOM

class AuthoredFold(Base):
    def test_explicit_large_hot_batch_bypasses_refresh_and_reduces_hot(self):
        for i in range(1, 122):
            self._msg(i, f'source {i} ' + 'x' * 600)
        before = {p: p.read_bytes() for p in ml.EVENTS_DIR.glob('*.jsonl')}
        hot_before = ml.rebuild_state(ROOM)['hot']
        with mock.patch.object(ml, '_refresh_snapshot', side_effect=AssertionError('refresh detour')), \
             mock.patch.object(ml, 'plan_hot_fold', side_effect=AssertionError('legacy48k planner')), \
             mock.patch.object(ml, '_model_compact', side_effect=AssertionError('helper forbidden')):
            small = ml.prepare_authored_fold(ROOM, source_kind='hot', limit=500)
            large = ml.prepare_authored_fold(ROOM, source_kind='hot', limit=500, budget_chars=96000)
            self.assertGreater(len(large['sources']), len(small['sources']))
            self.assertGreater(len(large['sources']), 50)
            self.assertGreater(large['source_chars'], 48000)
            self.assertLessEqual(large['source_chars'], 96000)
            self.assertEqual(large['sources'], hot_before[:len(large['sources'])])
            self.assertNotIn(hot_before[-1], large['sources'])
            out = ml.apply_authored_fold(ROOM, large['selection'], 'My authored recap.')
        self.assertTrue(out['ok'], out)
        self.assertEqual(len(ml.rebuild_state(ROOM)['hot']), len(hot_before) - len(large['sources']))
        for path, data in before.items():
            self.assertEqual(path.read_bytes()[:len(data)], data)
        self.assertEqual(len(list(ml.iter_events(chat_id=ROOM, kinds={'conversation_message'}))), 121)

    def test_hot_mode_is_explicit_and_keeps_source_checks(self):
        self.seed()
        self.assertEqual(ml.prepare_authored_fold(ROOM, source_kind='oops')['reason'], 'invalid_source_kind')
        self.assertEqual(ml.prepare_authored_fold(ROOM, source_kind='hot', compact_id='old')['reason'],
                         'hot_conflicts_with_compact_id')
        selected = ml.prepare_authored_fold(ROOM, source_kind='hot', budget_chars=999999)
        self.assertEqual(selected['budget_chars'], 96000)
        self._edit(1, 'changed after selection')
        self.assertFalse(ml.apply_authored_fold(ROOM, selected['selection'], 'Stale recap')['ok'])

    def test_hot_fold_creates_real_markdown_episodes_from_selected_sources(self):
        # The planner is controlled only to select two timestamp-separated groups;
        # canonical events, selection, compact and episode writes are all real.
        for i, ts in enumerate((1, 2, ml.EPISODE_GAP_SEC + 3,
                                ml.EPISODE_GAP_SEC + 4), 1):
            self._msg(i, f'episode source {i}', ts=ts)
        with mock.patch.object(ml, 'plan_hot_fold', return_value={
                'fold': 4, 'continued': False}):
            selected = ml.prepare_authored_fold(ROOM, limit=3)
        self.assertEqual(selected['kind'], 'hot')
        self.assertEqual(len(selected['sources']), 3)
        with mock.patch.object(ml, '_model_compact', side_effect=AssertionError('helper forbidden')):
            out = ml.apply_authored_fold(ROOM, selected['selection'], 'Author recap only.')
        self.assertTrue(out['ok'], out)
        files = sorted(ml.EPISODES_DIR.glob('*/*.md'))
        self.assertEqual(len(files), 2)
        by_sources = {}
        for path in files:
            self.assertTrue(path.is_relative_to(self.tmp))
            body = path.read_text(encoding='utf-8')
            meta = json.loads(body.splitlines()[0].removeprefix('<!-- praxis-episode: ').removesuffix(' -->'))
            self.assertEqual(meta['schema'], 'praxis.life.episode.v1')
            self.assertEqual(meta['compact_id'], out['compact_id'])
            self.assertEqual(meta['chat_id'], ROOM)
            self.assertEqual(meta['path'], path.relative_to(self.tmp).as_posix())
            by_sources[tuple(meta['source_event_ids'])] = meta
            for source_id in meta['source_event_ids']:
                source = next(r for r in selected['sources'] if r['id'] == source_id)
                self.assertIn(source['line'], body)
                self.assertIn(source_id, body.split('## Events\n', 1)[1])
            self.assertNotIn('episode source 4', body)
            self.assertNotIn('Author recap only.', body)
        rows = selected['sources']
        self.assertEqual(set(by_sources), {(rows[0]['id'], rows[1]['id']), (rows[2]['id'],)})
        self.assertEqual(by_sources[(rows[0]['id'], rows[1]['id'])]['status'], 'closed')
        self.assertEqual(by_sources[(rows[2]['id'],)]['status'], 'continued')
        before = {p: p.read_bytes() for p in files}
        self.assertFalse(ml.apply_authored_fold(ROOM, selected['selection'], 'retry')['ok'])
        self.assertEqual({p: p.read_bytes() for p in ml.EPISODES_DIR.glob('*/*.md')}, before)
        ml.rebuild_state(ROOM)
        self.assertEqual({p: p.read_bytes() for p in ml.EPISODES_DIR.glob('*/*.md')}, before)

    def test_rejected_fold_does_not_create_episodes(self):
        selected = self.seed()
        self._edit(1, 'changed after selection')
        out = ml.apply_authored_fold(ROOM, selected['selection'], 'Stale recap')
        self.assertFalse(out['ok'], out)
        self.assertEqual(list(ml.EPISODES_DIR.glob('*/*.md')), [])

    def test_two_large_tier_sources_are_complete_not_permanently_stalled(self):
        self.seed()
        rows = [{'id': f'compact-{n}', 'text': 'x' * 30000} for n in range(2)]
        candidate = {'inputs': rows, 'sources': [{'id': r['id'], 'depth': 1} for r in rows], 'tier': 1}
        with mock.patch.object(ml, 'plan_hot_fold', return_value={'fold': 0}), \
             mock.patch.object(ml, '_refresh_snapshot', return_value={'unresolved_groups': []}), \
             mock.patch.object(ml, '_tier_fold_candidate', return_value=candidate):
            out = ml.prepare_authored_fold(ROOM, limit=1)
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['sources'], rows)
        self.assertTrue(out['shown_complete'])
        self.assertTrue(out['over_size_hint'])

    def test_completed_refresh_target_never_selects_unrelated_hot(self):
        self.seed()
        group = {'target_rows': [], 'covered_positions': set(), 'receipt_complete': True}
        with mock.patch.object(ml, '_refresh_snapshot', return_value={'artifact_group': {'old': 'g'}}), \
             mock.patch.object(ml, '_refresh_group', return_value=group):
            out = ml.prepare_authored_fold(ROOM, compact_id='old')
        self.assertEqual(out['reason'], 'already_refreshed')
        self.assertEqual(out['sources'], [])

    def test_explicit_unknown_refresh_target_never_falls_back_to_hot(self):
        self.seed()
        out = ml.prepare_authored_fold(ROOM, compact_id='missing-compact')
        self.assertFalse(out['ok'])
        self.assertEqual(out['reason'], 'no_refresh_group_for_target')
        self.assertEqual(out['sources'], [])

    def test_soft_pressure_offers_even_when_episode_is_open(self):
        self.seed()
        with mock.patch.object(ml, 'hot_bounds', return_value=(2, 5, 20, 10000)), \
             mock.patch.object(ml, 'plan_hot_fold', return_value={'due': False, 'reason': 'open_episode'}), \
             mock.patch.object(ml, '_note_fold_offer') as offer:
            out = ml.compact_if_due(ROOM)
        self.assertTrue(out['offered'])
        self.assertEqual(out['folded'], 0)
        self.assertFalse(offer.call_args.kwargs['hard'])

    def test_night_preserves_offers_without_an_auxiliary_writer(self):
        import night_memory
        with mock.patch.object(ml, '_model_compact', side_effect=AssertionError('helper forbidden')):
            out = night_memory.resolve_fold_offers({ROOM: {'place': ROOM}})
        self.assertTrue(out['author_required'])
        self.assertEqual(out['accepted'], 0)

    def test_offer_projection_names_fold_and_expected_remainder(self):
        rows = agent._fold_offer_places({
            ROOM: {"count": 260, "fold": 110, "keep": 150, "reason": "hard_window"},
        })
        self.assertEqual((rows[0]["place"], rows[0]["hot"], rows[0]["fold"],
                          rows[0]["after"], rows[0]["keep"], rows[0]["reason"]),
                         (ROOM, 260, 110, 150, 150, "hard_window"))

    def test_accept_requires_an_existing_offer(self):
        out = json.loads(agent.tool_memory_compact("accept", place=ROOM))
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_fold_offer")

    def test_accept_uses_saved_keep_when_current_bounds_change(self):
        for i in range(1, 9):
            self._msg(i, f"source {i}", ts=float(i * ml.EPISODE_GAP_SEC))
        with mock.patch.object(ml, "hot_bounds", return_value=(4, 6, 12, 1000000)):
            self.assertTrue(ml.compact_if_due(ROOM)["offered"])
            self.assertEqual(ml.fold_offers()[ROOM]["keep"], 4)
        with mock.patch.object(ml, "hot_bounds", return_value=(2, 6, 12, 1000000)):
            out = json.loads(agent.tool_memory_compact("accept", place=ROOM))
            self.assertTrue(out["ok"], out)
            self.assertEqual((out["target_keep"], out["offer_fold"],
                              out["selected_count"], out["hot_after_if_no_new_events"]),
                             (4, 4, 4, 4))
            folded = ml.apply_authored_fold(ROOM, out["selection"], "Author recap.")
            self.assertTrue(folded["ok"], folded)
            self.assertEqual((folded["folded"], folded["hot"]), (4, 4))

    def test_accept_is_fresh_and_the_next_fold_rolls_the_previous_compact(self):
        bounds = (150, 250, 300, 1000000)
        with mock.patch.object(ml, "hot_bounds", return_value=bounds), \
             mock.patch.object(agent.context_policy, "inline_chars", return_value=96000):
            for i in range(1, 261):
                self._msg(i, f"source {i}", ts=float(i * ml.EPISODE_GAP_SEC))
            self.assertTrue(ml.compact_if_due(ROOM)["offered"])
            self.assertEqual(ml.fold_offers()[ROOM]["fold"], 110)
            rows = agent._fold_offer_places(ml.fold_offers())
            self.assertEqual((rows[0]["fold"], rows[0]["after"]), (110, 150))

            for i in range(261, 271):
                self._msg(i, f"new tail {i}", ts=float(i * ml.EPISODE_GAP_SEC))
            first = json.loads(agent.tool_memory_compact("accept", place=ROOM))
            self.assertTrue(first["ok"], first)
            self.assertEqual(first["hot"], 270)
            self.assertEqual(first["offer_fold"], 120)
            self.assertEqual(first["target_keep"], 150)
            self.assertEqual(first["selected_count"], 120)
            self.assertEqual(first["hot_after_if_no_new_events"], 150)
            self.assertEqual(first["remaining_unselected"], 0)
            self.assertNotIn("previous_compact", first)
            first_out = json.loads(agent.tool_memory_compact(
                "fold", place=ROOM, selection=first["selection"],
                text="Первая авторская сводка."))
            self.assertTrue(first_out["ok"], first_out)
            self.assertEqual((first_out["folded"], first_out["hot"]), (120, 150))
            first_path = ml.BASE / first_out["path"]
            first_bytes = first_path.read_bytes()

            for i in range(271, 371):
                self._msg(i, f"later {i}", ts=float(i * ml.EPISODE_GAP_SEC))
            self.assertTrue(ml.compact_if_due(ROOM)["offered"])
            second = json.loads(agent.tool_memory_compact("accept", place=ROOM))
            self.assertTrue(second["ok"], second)
            self.assertEqual(second["offer_fold"], 100)
            self.assertEqual(second["previous_compact"]["id"], first_out["compact_id"])
            self.assertEqual(second["previous_compact"]["recap"], "Первая авторская сводка.")
            self.assertIn("историч", second["instruction"])
            self.assertIn("недавн", second["instruction"])
            second_out = json.loads(agent.tool_memory_compact(
                "fold", place=ROOM, selection=second["selection"],
                text="Цельная сводка: вехи сохранены, недавнее подробнее."))
            self.assertTrue(second_out["ok"], second_out)
            self.assertEqual(second_out["merged_compact_id"], first_out["compact_id"])
            self.assertTrue(second_out["history_preserved"])
            self.assertEqual((second_out["folded"], second_out["hot"]), (100, 150))

            meta = ml.read_artifact_meta(ml.BASE / second_out["path"])
            self.assertEqual(meta["source_compact_ids"], [first_out["compact_id"]])
            self.assertEqual(len(meta["source_event_ids"]), 100)
            self.assertEqual(meta["event_count"], 220)
            self.assertEqual(meta["depth"], 2)
            self.assertEqual(first_path.read_bytes(), first_bytes,
                             "прежний компакт остаётся неизменной историей")
            summary = ml.context_summary(ROOM)
            self.assertIn("Цельная сводка", summary)
            self.assertNotIn("Первая авторская сводка", summary)
            self.assertEqual(len(list(ml.iter_events(
                chat_id=ROOM, kinds={"conversation_message"}))), 370,
                "свёртка не удаляет первичные события")

    def test_rolling_apply_refuses_unavailable_new_coverage_proof(self):
        old = self._compact([self._msg(1, "old source")], summary="old recap")
        self._msg(2, "new source")
        self._msg(3, "hot tail")
        prepared = ml.prepare_authored_fold(ROOM, source_kind="hot", limit=1)
        self.assertTrue(prepared["ok"], prepared)
        self.assertEqual(prepared["previous_compact"]["id"], old["id"])
        before = ml.rebuild_state(ROOM)
        old_bytes = (ml.BASE / old["path"]).read_bytes()
        raw_ids = [r["id"] for r in ml.iter_events(chat_id=ROOM, kinds={"conversation_message"})]
        receipts = list(ml.iter_events(chat_id=ROOM, kinds={"memory_compact"}))
        proof = ml.memory_provenance.compact_coverage
        failures = []

        def coverage(compact_id, evidence, *args, **kwargs):
            if compact_id != old["id"]:
                failures.append(compact_id)
                raise RuntimeError("synthetic new compact coverage outage")
            return proof(compact_id, evidence, *args, **kwargs)

        with mock.patch.object(ml.memory_provenance, "compact_coverage", side_effect=coverage):
            out = ml.apply_authored_fold(ROOM, prepared["selection"], "new recap")
        new_id, = failures
        self.assertFalse(ml.read_compact(new_id, ROOM)["ok"])
        self.assertEqual([r["id"] for r in ml.iter_events(
            chat_id=ROOM, kinds={"conversation_message"})], raw_ids)
        self.assertEqual(list(ml.iter_events(chat_id=ROOM, kinds={"memory_compact"})), receipts)
        self.assertEqual((ml.BASE / old["path"]).read_bytes(), old_bytes)
        after = ml.rebuild_state(ROOM)
        for key in ("hot", "frontier"):
            self.assertEqual(after[key], before[key], key)
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["reason"], "compact_readback_failed")
        self.assertEqual(out["folded"], 0)

    def test_unproved_rolling_candidate_is_invisible_to_a_delayed_reader(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        self._compact([self._msg(1, "old source")], summary="old recap")
        self._msg(2, "new source")
        self._msg(3, "hot tail")
        prepared = ml.prepare_authored_fold(ROOM, source_kind="hot", limit=1)
        self.assertTrue(prepared.get("previous_compact"), prepared)
        old = prepared["previous_compact"]["id"]
        before = {p: p.read_bytes() for p in ml.COMPACTS_DIR.glob("*/*.md")}
        proving, release = Event(), Event()
        candidate_ids = []
        proof = ml.memory_provenance.compact_coverage

        def delayed(cid, evidence, *args, **kwargs):
            if cid != old:
                candidate_ids.append(cid)
                proving.set()
                if not release.wait(10):
                    raise RuntimeError("reader did not finish")
                raise RuntimeError("synthetic proof outage")
            return proof(cid, evidence, *args, **kwargs)

        with mock.patch.object(ml.memory_provenance, "compact_coverage", side_effect=delayed), \
             ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(ml.apply_authored_fold, ROOM, prepared["selection"], "new recap")
            try:
                self.assertTrue(proving.wait(10), "candidate proof not reached")
                cid, = candidate_ids
                self.assertFalse(ml.read_compact(cid, ROOM)["ok"])
                self.assertNotIn(cid, ml.memory_provenance.claim_evidence_index(ml.MEM_DIR)["compacts"])
                self.assertEqual(ml.read_compact(old, ROOM)["recap"], "old recap")
                self.assertEqual({p: p.read_bytes() for p in ml.COMPACTS_DIR.glob("*/*.md")}, before)
            finally:
                release.set()
            self.assertFalse(pending.result(timeout=10)["ok"])
        self.assertEqual({p: p.read_bytes() for p in ml.COMPACTS_DIR.glob("*/*.md")}, before)

    def test_rolling_refuses_unreadable_day_that_hides_a_revision(self):
        old = self._compact([self._msg(1, "old source")], summary="old recap")
        self._msg(2, "new source")
        self._msg(3, "hot tail")
        prepared = ml.prepare_authored_fold(ROOM, source_kind="hot", limit=1)
        self.assertEqual(prepared["previous_compact"]["id"], old["id"])
        edit = self._edit(2, "edited on next day", ts=86401.0)
        hidden_day = ml._event_file(86401.0)
        self.assertIn(edit["id"].encode(), hidden_day.read_bytes())
        state_path = ml._state_path(ROOM)
        paths = lambda: set(ml.COMPACTS_DIR.glob("*/*.md")) | set(ml.EVENTS_DIR.glob("*.jsonl"))
        before = {p: p.read_bytes() for p in paths()}
        state_before = state_path.read_bytes()
        real_open = type(hidden_day).open

        def unreadable(path, *args, **kwargs):
            if path == hidden_day:
                raise PermissionError("synthetic unreadable daily log")
            return real_open(path, *args, **kwargs)

        # Warm the ordinary index: neither a warm result nor a cache miss may
        # stand in for a successful complete source read at publication time.
        ml.memory_provenance.claim_evidence_index(ml.MEM_DIR)
        with mock.patch.object(type(hidden_day), "open", unreadable):
            refused = ml.apply_authored_fold(ROOM, prepared["selection"], "recap of stale text")
        self.assertEqual(refused["reason"], "compact_evidence_unavailable", refused)
        self.assertEqual({p: p.read_bytes() for p in paths()}, before)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(ml.read_compact(old["id"], ROOM)["recap"], "old recap")

        # The same file may be accessible but not decodable. No canonical or
        # derived write is permitted on that refusal either.
        hidden_day.write_bytes(b"\xff" + before[hidden_day])
        corrupt = {p: p.read_bytes() for p in paths()}
        refused = ml.apply_authored_fold(ROOM, prepared["selection"], "recap of stale text")
        self.assertEqual(refused["reason"], "compact_evidence_unavailable", refused)
        self.assertEqual({p: p.read_bytes() for p in paths()}, corrupt)
        self.assertEqual(state_path.read_bytes(), state_before)

    def test_rolling_refuses_when_evidence_changes_after_private_proof(self):
        old = self._compact([self._msg(1, "old source")], summary="old recap")
        self._msg(2, "new source")
        self._msg(3, "hot tail")
        prepared = ml.prepare_authored_fold(ROOM, source_kind="hot", limit=1)
        self.assertEqual(prepared["previous_compact"]["id"], old["id"])
        before = {p: p.read_bytes() for p in ml.COMPACTS_DIR.glob("*/*.md")}
        state_path = ml._state_path(ROOM)
        state_before = state_path.read_bytes()
        proof = ml.memory_provenance.compact_evidence
        proved = []

        def advance_after_proof(cid, evidence):
            result = proof(cid, evidence)
            if cid != old["id"]:
                proved.append(result["valid"])
                # Simulate an external append after the evidence was acquired. 06.12: the row
                # belongs to THIS place; a row of another place is the subject of the tests below.
                ml.append_event("test_observation", chat_id=ROOM, ts=86401.0)
            return result

        with mock.patch.object(ml.memory_provenance, "compact_evidence", side_effect=advance_after_proof):
            refused = ml.apply_authored_fold(ROOM, prepared["selection"], "new recap")
        self.assertEqual(proved, [True])
        self.assertEqual(refused["reason"], "compact_readback_failed", refused)
        self.assertEqual({p: p.read_bytes() for p in ml.COMPACTS_DIR.glob("*/*.md")}, before)
        self.assertEqual(state_path.read_bytes(), state_before)

    # ---- 06.12.2026: публикация места и записи других мест (ревью, пункт 2) ------------------
    # The proof of a new compact rests on the sources of its own place. Until now the publication
    # compared the stamp of the WHOLE life: an append anywhere, another room's message included,
    # refused a fold that was already proved. The tests below write into the journal after the
    # proof and before the publication, through the hook of the test above.

    def _rolling_selection(self):
        old = self._compact([self._msg(1, 'old source')], summary='old recap')
        self._msg(2, 'new source')
        self._msg(3, 'hot tail')
        prepared = ml.prepare_authored_fold(ROOM, source_kind='hot', limit=1)
        self.assertEqual(prepared['previous_compact']['id'], old['id'])
        return old, prepared

    def _apply_with_late_write(self, selection, text, write):
        """Apply while `write()` lands in the journal right after the first proof the apply asks for."""
        proof = ml.memory_provenance.compact_evidence
        fired = []

        def after_proof(cid, evidence):
            result = proof(cid, evidence)
            if not fired:
                fired.append(cid)
                write()
            return result

        with mock.patch.object(ml.memory_provenance, 'compact_evidence', side_effect=after_proof):
            out = ml.apply_authored_fold(ROOM, selection, text)
        self.assertEqual(len(fired), 1, 'the hook did not fire: the apply asked for no proof')
        return out

    def _compacts(self):
        return {p: p.read_bytes() for p in ml.COMPACTS_DIR.glob('*/*.md')}

    def test_rolling_publishes_when_another_place_writes_after_the_proof(self):
        old, prepared = self._rolling_selection()
        before = self._compacts()
        out = self._apply_with_late_write(
            prepared['selection'], 'new recap',
            lambda: ml.append_event('test_observation', chat_id=OTHER, ts=86401.0))
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['merged_compact_id'], old['id'])
        self.assertEqual([m['id'] for m in ml.rebuild_state(ROOM)['frontier']], [out['compact_id']])
        self.assertEqual(ml.read_compact(out['compact_id'], ROOM)['recap'], 'new recap')
        after = self._compacts()
        self.assertEqual({path: after[path] for path in before}, before)
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual([r['chat_id'] for r in ml.iter_events(chat_id=OTHER)], [OTHER],
                         'the other place keeps its row')

    def test_a_message_of_another_room_during_publish_does_not_stop_this_one(self):
        """The same through the live path: `record_message` of another room, with its own rebuild."""
        _old, prepared = self._rolling_selection()
        out = self._apply_with_late_write(prepared['selection'], 'new recap',
                                          lambda: self._msg(900, 'another room', chat=OTHER))
        self.assertTrue(out['ok'], out)
        self.assertEqual([r['source_id'] for r in ml.rebuild_state(ROOM)['hot']], ['3'])
        self.assertEqual(len(ml.iter_events(chat_id=OTHER, kinds={'conversation_message'})), 1)

    def test_a_compact_of_another_room_during_publish_does_not_stop_this_one(self):
        def other_room_folds():
            rows = [self._msg(901, 'other first', chat=OTHER), self._msg(902, 'other second', chat=OTHER)]
            ml._write_compact(OTHER, {'summary': 'other recap'}, tier=1, depth=1,
                              source_events=[r['id'] for r in rows], source_compacts=[],
                              event_count=2, continued=False,
                              first_ts=rows[0]['ts'], last_ts=rows[-1]['ts'])

        _old, prepared = self._rolling_selection()
        out = self._apply_with_late_write(prepared['selection'], 'new recap', other_room_folds)
        self.assertTrue(out['ok'], out)
        self.assertEqual(len(list(ml.COMPACTS_DIR.glob('*/*.md'))), 3)

    def test_rolling_refuses_when_a_source_is_revised_after_the_proof(self):
        """A change of the place itself still stops the stale publication: a revision of an input."""
        _old, prepared = self._rolling_selection()
        before = self._compacts()
        refused = self._apply_with_late_write(prepared['selection'], 'new recap',
                                              lambda: self._edit(2, 'revised after the proof'))
        self.assertEqual(refused['reason'], 'compact_readback_failed', refused)
        self.assertEqual(self._compacts(), before)

    def test_a_binding_of_this_place_after_the_proof_refuses_and_a_foreign_one_does_not(self):
        _old, prepared = self._rolling_selection()
        out = self._apply_with_late_write(
            prepared['selection'], 'new recap',
            lambda: ml.bind_place(OTHER, [OTHER + '__topic__3']))
        self.assertTrue(out['ok'], out)
        self._msg(40, 'after the first fold')
        selected = ml.prepare_authored_fold(ROOM, source_kind='hot', limit=1)
        self.assertEqual(selected['previous_compact']['id'], out['compact_id'])
        before = self._compacts()
        refused = self._apply_with_late_write(
            selected['selection'], 'one more', lambda: ml.bind_place(ROOM, [ROOM + '__topic__7']))
        self.assertEqual(refused['reason'], 'compact_readback_failed', refused)
        self.assertEqual(self._compacts(), before)

    def test_a_journal_file_rewritten_after_the_proof_refuses(self):
        """A file that was not appended to cannot be judged row by row: it stops the publication,
        even when the rewritten row belongs to another place."""
        self._msg(900, 'other room text', chat=OTHER)
        _old, prepared = self._rolling_selection()

        def rewrite_a_foreign_row():
            for path in ml.EVENTS_DIR.glob('*.jsonl'):
                raw = path.read_bytes()
                if b'other room text' in raw:
                    path.write_bytes(raw.replace(b'other room text', b'OTHER ROOM TEXT'))

        refused = self._apply_with_late_write(prepared['selection'], 'new recap', rewrite_a_foreign_row)
        self.assertEqual(refused['reason'], 'compact_readback_failed', refused)

    def test_rolling_refuses_when_previous_compact_text_changes_after_its_check(self):
        old, prepared = self._rolling_selection()
        before = self._compacts()

        def rewrite_previous_text():
            path = ml.BASE / old['path']
            replacement = path.with_suffix('.replacement')
            replacement.write_text(path.read_text(encoding='utf-8')
                                   + '\nПоздняя строка вне recap и открытых нитей.\n', encoding='utf-8')
            replacement.replace(path)

        refused = self._apply_with_late_write(
            prepared['selection'], 'new recap', rewrite_previous_text)
        self.assertEqual(refused['reason'], 'compact_readback_failed', refused)
        self.assertEqual(set(self._compacts()), set(before))
        self.assertIn('Поздняя строка', (ml.BASE / old['path']).read_text(encoding='utf-8'))

    def test_atomic_journal_replacement_is_not_an_append_even_with_the_same_prefix(self):
        old, prepared = self._rolling_selection()
        before = self._compacts()
        source_id = old['source_event_ids'][0]
        day = next(path for path in ml.EVENTS_DIR.glob('*.jsonl')
                   if source_id.encode('utf-8') in path.read_bytes())
        foreign = {'id': 'evt-1970-01-01T000003000000Z-00000000',
                   'ts': '1970-01-01T00:00:03.000Z', 'chat_id': OTHER}

        def replace_journal():
            replacement = day.with_suffix('.replacement')
            replacement.write_bytes(day.read_bytes()
                                    + json.dumps(foreign).encode('utf-8') + b'\n')
            replacement.replace(day)

        refused = self._apply_with_late_write(
            prepared['selection'], 'new recap', replace_journal)
        self.assertEqual(refused['reason'], 'compact_readback_failed', refused)
        self.assertEqual(set(self._compacts()), set(before))
        self.assertIn(foreign['id'].encode('utf-8'), day.read_bytes())

    def test_unterminated_foreign_row_after_the_proof_stops_publication(self):
        _old, prepared = self._rolling_selection()
        before = self._compacts()
        foreign = {'id': 'evt-1970-01-01T000003000000Z-00000000',
                   'ts': '1970-01-01T00:00:03.000Z', 'chat_id': OTHER}
        day = next(ml.EVENTS_DIR.glob('*.jsonl'))

        def append_without_newline():
            with day.open('ab') as stream:
                stream.write(json.dumps(foreign).encode('utf-8'))

        refused = self._apply_with_late_write(
            prepared['selection'], 'new recap', append_without_newline)
        self.assertFalse(refused['ok'], refused)
        self.assertEqual(refused['reason'], 'compact_readback_failed', refused)
        self.assertEqual(self._compacts(), before)

    def test_publication_evidence_index_refuses_unterminated_jsonl(self):
        self._msg(1, 'first')
        day = next(ml.EVENTS_DIR.glob('*.jsonl'))
        foreign = {'id': 'evt-1970-01-01T000003000000Z-00000000',
                   'ts': '1970-01-01T00:00:03.000Z', 'chat_id': OTHER}
        with day.open('ab') as stream:
            stream.write(json.dumps(foreign).encode('utf-8'))
        with self.assertRaises(ValueError):
            ml.memory_provenance.publication_evidence_index(ml.MEM_DIR)

    def test_foreign_binding_after_own_new_binding_does_not_stop_publication(self):
        _old, prepared = self._rolling_selection()
        alias = ROOM + '__topic__new'
        previous = ml.STATE_DIR / 'authored' / (prepared['selection'] + '.json')
        payload = json.loads(previous.read_bytes())
        payload['inputs'][0]['chat_id'] = alias
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        selection = hashlib.sha256(raw).hexdigest()
        path = ml.STATE_DIR / 'authored' / (selection + '.json')
        path.write_bytes(raw)
        before = self._compacts()
        out = self._apply_with_late_write(
            selection, 'new recap', lambda: ml.bind_place(OTHER, [OTHER + '__topic__late']))
        self.assertTrue(out['ok'], out)
        self.assertNotEqual(self._compacts(), before)
        self.assertEqual(ml.bindings()[alias], ROOM)
        self.assertEqual(ml.bindings()[OTHER + '__topic__late'], OTHER)

    def test_publication_compact_hash_uses_raw_crlf_bytes(self):
        rows = [self._msg(1, 'first')]
        meta = self._compact(rows)
        path = ml.BASE / meta['path']
        path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
        evidence, _stamp = ml.memory_provenance.publication_evidence_index(ml.MEM_DIR)
        stored = evidence[ml.memory_provenance._PUBLICATION_READ_COMPACTS][path.as_posix()]
        self.assertEqual(stored, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_publication_drift_accepts_mtime_only_crlf_compact(self):
        meta = self._compact([self._msg(1, 'first')])
        path = ml.BASE / meta['path']
        path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
        raw = path.read_bytes()
        evidence, stamp = ml.memory_provenance.publication_evidence_index(ml.MEM_DIR)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        self.assertEqual(path.read_bytes(), raw)
        answer = ml.memory_provenance.publication_drift(
            ml.MEM_DIR, evidence, stamp, place=ROOM, belongs=ml._publication_belongs(ROOM))
        self.assertEqual(answer, {'changed': 1, 'foreign': 1})
        self.assertEqual(path.read_bytes(), raw)

    def test_publication_drift_refuses_changed_crlf_compact_bytes(self):
        meta = self._compact([self._msg(1, 'first')])
        path = ml.BASE / meta['path']
        path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
        evidence, stamp = ml.memory_provenance.publication_evidence_index(ml.MEM_DIR)
        path.write_bytes(path.read_bytes() + b'Late byte change.\r\n')
        with self.assertRaisesRegex(ValueError, 'canonical compact text changed before publication'):
            ml.memory_provenance.publication_drift(
                ml.MEM_DIR, evidence, stamp, place=ROOM, belongs=ml._publication_belongs(ROOM))

    def test_bindings_lock_covers_the_publication_link(self):
        _old, prepared = self._rolling_selection()
        entered = threading.Event()
        release = threading.Event()
        real_link = ml.os.link

        def delayed_link(source, target):
            entered.set()
            self.assertTrue(release.wait(5))
            return real_link(source, target)

        with mock.patch.object(ml.os, 'link', side_effect=delayed_link), ThreadPoolExecutor(max_workers=2) as pool:
            publication = pool.submit(
                ml.apply_authored_fold, ROOM, prepared['selection'], 'new recap')
            self.assertTrue(entered.wait(5))
            foreign = pool.submit(ml.bind_place, ROOM, [ROOM + '__topic__during-link'])
            time.sleep(0.1)
            try:
                self.assertFalse(foreign.done(), 'another writer entered before os.link')
            finally:
                release.set()
            out = publication.result(timeout=10)
            foreign.result(timeout=10)
        self.assertTrue(out['ok'], out)

    def test_publication_drift_separates_the_place_from_other_places(self):
        """The check itself, without a fold: what changed since the complete read, and whose it is."""
        rows = [self._msg(1, 'first'), self._msg(2, 'second')]
        self._compact(rows)
        self._msg(900, 'other room', chat=OTHER)
        provenance = ml.memory_provenance
        state = {}

        def read():
            state['evidence'], state['stamp'] = provenance.publication_evidence_index(ml.MEM_DIR)

        def check():
            return provenance.publication_drift(ml.MEM_DIR, state['evidence'], state['stamp'],
                                                place=ROOM, belongs=ml._publication_belongs(ROOM))

        def foreign(write):
            read()
            write()
            answer = check()
            self.assertGreater(answer['changed'], 0)
            self.assertEqual(answer['foreign'], answer['changed'], 'a foreign change stopped the fold')

        def own(write):
            read()
            write()
            with self.assertRaises(ValueError, msg='a change of the place did not stop the fold'):
                check()

        read()
        self.assertEqual(check(), {'changed': 0, 'foreign': 0})
        other = self._msg(901, 'other first', chat=OTHER, ts=200.0)
        foreign(lambda: ml.append_event('test_observation', chat_id=OTHER, ts=86401.0))
        foreign(lambda: self._msg(902, 'other later', chat=OTHER, ts=86402.0))
        foreign(lambda: ml._write_compact(
            OTHER, {'summary': 'other recap'}, tier=1, depth=1, source_events=[other['id']],
            source_compacts=[], event_count=1, continued=False,
            first_ts=other['ts'], last_ts=other['ts']))
        foreign(lambda: ml.bind_place(OTHER, [OTHER + '__topic__3']))
        own(lambda: ml.append_event('test_observation', chat_id=ROOM, ts=86401.0))
        own(lambda: self._msg(3, 'own later', ts=86403.0))
        own(lambda: ml.bind_place(ROOM, [ROOM + '__topic__7']))
        topic = ROOM + '__topic__9'
        own(lambda: ml.record_message(
            topic, 'Николай: revised under a topic key', actor='Николай', direction='in',
            source_id='1:edit:1', ts=86405.0, dedupe_key=f'telegram:{topic}:1:edit:in'))

    def test_a_half_written_line_is_read_again_and_a_persistent_one_stops(self):
        self._msg(1, 'first')
        provenance = ml.memory_provenance
        evidence, stamp = provenance.publication_evidence_index(ml.MEM_DIR)
        day = ml.EVENTS_DIR / '1970-01-01.jsonl'
        line = (b'{"id": "evt-1970-01-01T000002000000Z-00000000", "ts": "1970-01-01T00:00:02.000Z", '
                b'"chat_id": "' + OTHER.encode('ascii') + b'"}\n')
        waits = []

        def finish(seconds):
            waits.append(seconds)
            with day.open('ab') as stream:
                stream.write(line[len(b'{"id": "evt-'):])

        with day.open('ab') as stream:
            stream.write(line[:len(b'{"id": "evt-')])          # another writer is mid-line
        with mock.patch.object(provenance._time, 'sleep', side_effect=finish):
            answer = provenance.publication_drift(ml.MEM_DIR, evidence, stamp, place=ROOM)
        self.assertEqual((answer, waits), ({'changed': 1, 'foreign': 1}, [0.02]))
        evidence, stamp = provenance.publication_evidence_index(ml.MEM_DIR)
        with day.open('ab') as stream:
            stream.write(b'{"id": "evt-')                      # and this one never completes
        with mock.patch.object(provenance._time, 'sleep') as sleep:
            with self.assertRaises(ValueError):
                provenance.publication_drift(ml.MEM_DIR, evidence, stamp, place=ROOM)

    # ---- 06.12.2026: книга предложений свёртки — нечитаемая книга не «пуста» ------------------
    # A missing offers file is an empty book: the first offer creates it. A file that cannot be
    # read or parsed is an unknown state. It used to read as `{}`: the next offer replaced it with
    # a one-row book (the offers of other places were gone), the frame showed nothing, and prepare
    # answered `no_fold_offer`.

    def _unreadable_offers(self):
        real = Path.read_text

        def unreadable(self, *args, **kwargs):
            if self == ml._FOLD_OFFERS:
                raise PermissionError(13, 'Permission denied')
            return real(self, *args, **kwargs)

        return mock.patch.object(Path, 'read_text', unreadable)

    def test_an_offers_store_nobody_can_read_is_not_replaced(self):
        ml._fold_offers_write({ROOM: {'place': ROOM}, OTHER: {'place': OTHER}})
        raw = ml._FOLD_OFFERS.read_bytes()
        with self._unreadable_offers():
            self.assertFalse(ml._note_fold_offer(ROOM, {'count': 9, 'tokens': 1, 'fold': 2}))
            self.assertFalse(ml.clear_fold_offer(ROOM))
        self.assertEqual(ml._FOLD_OFFERS.read_bytes(), raw,
                         'the store nobody could read was replaced by a book of one row')
        self.assertEqual(sorted(ml.fold_offers()), sorted([OTHER, ROOM]))

    def test_an_unreadable_or_damaged_offers_store_is_unknown_not_empty(self):
        for damage in ('unreadable', 'damaged', 'not an object', 'invalid utf-8'):
            with self.subTest(damage=damage):
                ml._fold_offers_write({ROOM: {'place': ROOM}, OTHER: {'place': OTHER}})
                if damage == 'damaged':
                    ml._FOLD_OFFERS.write_text('{"-1001240718803": {"place": ', encoding='utf-8')
                elif damage == 'not an object':
                    ml._FOLD_OFFERS.write_text('[]', encoding='utf-8')
                elif damage == 'invalid utf-8':
                    ml._FOLD_OFFERS.write_bytes(b'\xff\xfe{"broken": true}')
                raw = ml._FOLD_OFFERS.read_bytes()
                guard = self._unreadable_offers() if damage == 'unreadable' else contextlib.nullcontext()
                with guard:
                    with self.assertRaises(ml.FoldOffersUnavailable):
                        ml.fold_offers()
                    with self.assertRaises(ml.FoldOffersUnavailable):
                        ml.reject_fold(ROOM, 'voice decision')
                    prepared = ml.prepare_authored_fold(ROOM, source_kind='offer')
                    self.assertEqual((prepared['ok'], prepared['reason'], prepared['sources']),
                                     (False, 'fold_offers_unavailable', []))
                    self.assertIn('fold_offers_unreadable', agent.build_state_evidence_block())
                    self.assertFalse(ml._note_fold_offer(ROOM, {'count': 9, 'tokens': 1, 'fold': 2}))
                self.assertEqual(ml._FOLD_OFFERS.read_bytes(), raw)

    def test_a_missing_offers_store_is_a_proven_empty_one(self):
        self.assertFalse(ml._FOLD_OFFERS.exists())
        self.assertEqual(ml.fold_offers(), {})
        self.assertEqual(ml.prepare_authored_fold(ROOM, source_kind='offer')['reason'], 'no_fold_offer')
        self.assertFalse(ml.clear_fold_offer(ROOM))
        self.assertNotIn('fold_offers_unreadable', agent.build_state_evidence_block())
        ml._note_fold_offer(ROOM, {'count': 9, 'tokens': 1, 'fold': 2})
        self.assertEqual(sorted(ml.fold_offers()), [ROOM])
        self.assertNotIn('"label":"fold_offers"', agent.build_state_evidence_block())
        self.assertTrue(ml.clear_fold_offer(ROOM))
        self.assertEqual(ml.fold_offers(), {})

    def test_a_published_fold_is_kept_when_its_offer_cannot_be_cleared(self):
        selected = self.seed()
        ml._fold_offers_write({ROOM: {'place': ROOM}})
        with self._unreadable_offers():
            out = ml.apply_authored_fold(ROOM, selected['selection'], 'Authored recap.')
        self.assertTrue(out['ok'], out)
        self.assertEqual(ml.read_compact(out['compact_id'], ROOM)['recap'], 'Authored recap.')
        self.assertEqual(sorted(ml.fold_offers()), [ROOM],
                         'nothing was cleared from a store nobody read')

    def test_rolling_budget_counts_complete_predecessor_and_pins_open_threads(self):
        recap = 'Сохранённые вехи 🐺 "' + "х" * 1800
        old = self._compact([self._msg(1, "old source")], summary=recap)
        thread = 'Продолжить 🐺 "эту нить"\nс дополнительной строкой'
        self.assertTrue(ml.rewrite_compact_text(old["id"], recap, chat_id=ROOM,
                                                open_threads=[thread])["ok"])
        old_bytes = (ml.BASE / old["path"]).read_bytes()
        for i in range(2, 6):
            self._msg(i, f"new {i}")
        hot = ml.rebuild_state(ROOM)["hot"]
        all_sources = ml.prepare_authored_fold(ROOM, source_kind="hot")
        self.assertEqual(all_sources["sources"], hot[:-1])
        previous = all_sources["previous_compact"]
        self.assertEqual(previous["recap"], recap)
        self.assertEqual(previous["open_threads"], "- " + thread)
        self.assertEqual(previous["sha256"], hashlib.sha256(old_bytes).hexdigest())
        required = sum(len(json.dumps(row, ensure_ascii=False)) for row in (previous, hot[0]))
        for budget in (required, 1):
            selected = ml.prepare_authored_fold(ROOM, source_kind="hot", budget_chars=budget)
            self.assertEqual(selected["sources"], hot[:1])
            self.assertEqual(selected["previous_compact"], previous)
            self.assertEqual(selected["source_chars"], required)
            self.assertEqual(selected["over_size_hint"], required > budget)
            snapshot = (ml.STATE_DIR / "authored" / (selected["selection"] + ".json")).read_bytes()
            self.assertEqual(json.loads(snapshot)["previous_compact"], previous)
            self.assertEqual(hashlib.sha256(snapshot).hexdigest(), selected["selection"])
        # Change only the separate section, not any raw IDs or the prior recap.
        self.assertTrue(ml.rewrite_compact_text(old["id"], recap, chat_id=ROOM,
                                                open_threads=["Edited thread only"])["ok"])
        refused = ml.apply_authored_fold(ROOM, selected["selection"], "new recap")
        self.assertEqual(refused["reason"], "previous_compact_changed")
        self.assertEqual(ml.rebuild_state(ROOM)["hot"], hot)

    def test_two_rolling_folds_preserve_separate_threads_and_raw_sources(self):
        rows = [self._msg(i, f"synthetic source {i}") for i in range(1, 7)]
        original = self._compact(rows[:1], summary="Seed recap")
        thread = 'Продолжить 🐺 "эту нить"  \r\n  с отступом и продолжением'
        expected_threads = "- " + thread + "\n- Вторая нить"
        self.assertTrue(ml.rewrite_compact_text(
            original["id"], "Seed recap", chat_id=ROOM,
            open_threads=[thread, "Вторая нить"])["ok"])
        history = {ml.BASE / original["path"]: (ml.BASE / original["path"]).read_bytes()}
        wal = {p: p.read_bytes() for p in ml.EVENTS_DIR.glob("*.jsonl")}
        self.assertTrue(wal)
        predecessor = original["id"]
        for generation, start in enumerate((1, 3), 1):
            hot = ml.rebuild_state(ROOM)["hot"]
            self.assertEqual([r["id"] for r in hot], [r["id"] for r in rows[start:]])
            selected = ml.prepare_authored_fold(ROOM, source_kind="hot", limit=2)
            self.assertTrue(selected["ok"], selected)
            previous = selected["previous_compact"]
            self.assertEqual(previous["id"], predecessor)
            self.assertEqual(previous["open_threads"], expected_threads)
            self.assertEqual(selected["sources"], hot[:2])
            recap = f"Authored recap {generation}"
            result = ml.apply_authored_fold(ROOM, selected["selection"], recap)
            self.assertTrue(result["ok"], result)
            cid = result["compact_id"]
            read = ml.read_compact(cid, ROOM)
            self.assertTrue(read["ok"], read)
            self.assertEqual(read["recap"], recap)
            self.assertEqual(read["open_threads"], expected_threads)
            path = ml.BASE / result["path"]
            meta = ml.read_artifact_meta(path)
            self.assertEqual(meta["source_compact_ids"], [predecessor])
            self.assertEqual(meta["source_event_ids"], [r["id"] for r in rows[start:start + 2]])
            evidence = self._evidence()
            for resolve in (ml.memory_provenance.compact_evidence,
                            ml.memory_provenance.compact_coverage):
                proof = resolve(cid, evidence)
                self.assertTrue(proof["valid"], proof)
                self.assertCountEqual(proof["leaves"], [r["id"] for r in rows[:start + 2]])
            self.assertEqual([r["id"] for r in ml.rebuild_state(ROOM)["hot"]],
                             [r["id"] for r in rows[start + 2:]])
            self.assertCountEqual(list(ml.iter_events(chat_id=ROOM, kinds={"conversation_message"})),
                                  rows)
            for artifact, raw in history.items():
                self.assertEqual(artifact.read_bytes(), raw)
            for artifact, raw in wal.items():
                self.assertEqual(artifact.read_bytes()[:len(raw)], raw)
            history[path] = path.read_bytes()
            predecessor = cid

    def test_long_rolling_chain_resolves_applies_refreshes_and_keeps_old_reads(self):
        # Exceed a deliberately smaller Python recursion budget without flooding
        # the fixture with production-size history. No mocks of graph or proof.
        depth = 240
        rows = [self._msg(i, f"synthetic {i}") for i in range(1, depth + 3)]
        chain = [self._compact(rows[:1], summary="first recap")]
        for n, row in enumerate(rows[1:depth], 2):
            chain.append(ml._write_compact(
                ROOM, {"summary": f"recap {n}"}, tier=1, depth=n,
                source_events=[row["id"]], source_compacts=[chain[-1]["id"]],
                event_count=n, continued=False, first_ts=rows[0]["ts"], last_ts=row["ts"]))
        history = {meta["id"]: (ml.BASE / meta["path"]).read_bytes() for meta in chain}
        previous_limit = sys.getrecursionlimit()
        try:
            sys.setrecursionlimit(200)
            tip = chain[-1]["id"]
            evidence = ml.memory_provenance.claim_evidence_index(ml.MEM_DIR)
            expect = [r["id"] for r in reversed(rows[:depth])]
            for resolve in (ml.memory_provenance.compact_evidence, ml.memory_provenance.compact_coverage):
                proof = resolve(tip, evidence)
                self.assertTrue(proof["valid"], proof)
                self.assertEqual(proof["leaves"], expect)
            self.assertEqual([r["id"] for r in ml._subtree_event_rows(evidence, tip)], expect)
            prepared = ml.prepare_authored_fold(ROOM, source_kind="hot")
            self.assertEqual(prepared["previous_compact"]["id"], tip)
            out = ml.apply_authored_fold(ROOM, prepared["selection"], "one more generation")
            self.assertTrue(out["ok"], out)
            rebuilt = ml.rebuild_state(ROOM)
            self.assertEqual([m["id"] for m in rebuilt["frontier"]], [out["compact_id"]])
            self.assertEqual([r["id"] for r in rebuilt["hot"]], [rows[-1]["id"]])
            revised = self._edit(1, "edited historical root")
            refresh = ml.prepare_authored_fold(ROOM, compact_id=out["compact_id"], limit=2)
            self.assertTrue(refresh["ok"], refresh)
            self.assertEqual([r["id"] for r in refresh["sources"]], [revised["id"], rows[1]["id"]])
            self.assertEqual({r["id"] for r in ml.iter_events(chat_id=ROOM, kinds={"conversation_message"})},
                             {r["id"] for r in (*rows, revised)})
            for cid, raw in history.items():
                read = ml.read_compact(cid, ROOM)
                self.assertTrue(read["ok"], cid)
                self.assertEqual(read["text"].encode("utf-8"), raw)
        finally:
            sys.setrecursionlimit(previous_limit)

    def test_compact_writer_respects_preservation_priority_limit(self):
        # Exercise the writer and cold metadata validation without constructing
        # thousands of ancestors. This does not test graph resolution at this depth.
        row = self._msg(1, "synthetic source")
        for depth, expected in ((2855, 999.9), (2856, 1000.0), (3000, 1000.0)):
            with self.subTest(depth=depth):
                meta = ml._write_compact(
                    ROOM, {"summary": "synthetic recap"}, tier=1, depth=depth,
                    source_events=[row["id"]], source_compacts=[], event_count=1,
                    continued=False, first_ts=row["ts"], last_ts=row["ts"])
                path = ml.BASE / meta["path"]
                self.assertEqual(meta["depth"], depth)
                self.assertEqual(meta["preservation_priority"], expected)
                self.assertTrue(ml.memory_provenance._valid_compact(
                    meta, path.read_text(encoding="utf-8"), path, ml.MEM_DIR))

    def test_accept_refuses_to_merge_a_stale_previous_compact(self):
        old = self._compact([self._msg(1, "old source")], summary="stale recap")
        for i in range(2, 262):
            self._msg(i, f"fresh {i}", ts=float(i * ml.EPISODE_GAP_SEC))
        with mock.patch.object(ml, "hot_bounds", return_value=(150, 250, 300, 1000000)):
            ml._note_fold_offer(ROOM, {"count": 260, "tokens": 1, "fold": 110})
            self._edit(1, "edited after the old recap")
            out = json.loads(agent.tool_memory_compact("accept", place=ROOM))
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["reason"], "previous_compact_needs_refresh")
        self.assertNotIn("selection", out)
        self.assertIn(ROOM, ml.fold_offers(), "неуспех не должен снимать предложение")

    def _fold_hot_pair(self, first, summary):
        self._msg(first, f"source {first}")
        self._msg(first + 1, f"source {first + 1}")
        prepared = ml.prepare_authored_fold(ROOM, source_kind="hot", limit=2)
        self.assertTrue(prepared["ok"], prepared)
        self.assertEqual(len(prepared["sources"]), 2, prepared)
        out = ml.apply_authored_fold(ROOM, prepared["selection"], summary)
        self.assertTrue(out["ok"], out)
        return out

    def test_refresh_of_rolling_chain_keeps_unchanged_inherited_events(self):
        self._msg(1, "first source")
        chain = [self._fold_hot_pair(first, f"recap {first}") for first in (2, 4, 6)]
        history = {row["compact_id"]: (ml.BASE / row["path"]).read_bytes() for row in chain}
        revised = self._edit(1, "revised first source")
        raw_ids = {r["id"] for r in ml.iter_events(chat_id=ROOM, kinds={"conversation_message"})}
        expected = [revised["id"], chain[0]["source_ids"][1],
                    *chain[1]["source_ids"], *chain[2]["source_ids"]]
        self.assertEqual(ml.rebuild_state(ROOM)["frontier"], [])

        for old in (chain[0], chain[-1]):
            prepared = ml.prepare_authored_fold(ROOM, compact_id=old["compact_id"])
            self.assertTrue(prepared["ok"], prepared)
            self.assertEqual(prepared["kind"], "refresh")
            self.assertEqual([r["id"] for r in prepared["sources"]], expected)
        out = ml.apply_authored_fold(ROOM, prepared["selection"], "Refreshed complete history.")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["remaining_count"], 0)
        receipt, = ml.iter_events(chat_id=ROOM, kinds={"memory_compact_refresh"})
        self.assertEqual(receipt["meta"]["target_event_count"], 6)
        self.assertEqual(set(receipt["meta"]["stale_compact_ids"]), set(history))
        state = ml.rebuild_state(ROOM)
        self.assertEqual([m["id"] for m in state["frontier"]], [out["compact_id"]])
        self.assertNotIn(revised["id"], [r["id"] for r in state["hot"]])
        self.assertEqual({r["id"] for r in ml.iter_events(
            chat_id=ROOM, kinds={"conversation_message"})}, raw_ids)
        for cid, before in history.items():
            read = ml.read_compact(cid, ROOM)
            self.assertTrue(read["ok"], read)
            self.assertEqual(read["text"].encode("utf-8"), before)

    def test_rolling_reconciles_partial_refresh_without_refolding_covered_events(self):
        originals = [self._msg(i, f"original {i}") for i in range(1, 4)]
        stale = self._compact(originals)
        self._edit(1, "revised first", ts=100)
        self._edit(3, "revised last", ts=101)
        self._msg(4, "hot tail", ts=102)
        selected = ml.prepare_authored_fold(ROOM, compact_id=stale["id"], limit=2)
        partial = ml.apply_authored_fold(ROOM, selected["selection"], "Partial refresh.")
        self.assertTrue(partial["ok"], partial)
        self.assertEqual(partial["remaining_count"], 1)
        hot = ml.prepare_authored_fold(ROOM, source_kind="hot", limit=1)
        self.assertEqual(hot["previous_compact"]["id"], partial["compact_id"])
        rolled = ml.apply_authored_fold(ROOM, hot["selection"], "Full rolling recap.")
        self.assertTrue(rolled["ok"], rolled)

        snapshot = ml._refresh_snapshot(ROOM)
        group = snapshot["groups"][snapshot["artifact_group"][stale["id"]]]
        self.assertEqual(group["receipt"]["replacement_compact_ids"], [partial["compact_id"]])
        self.assertEqual(group["receipt"]["remaining_count"], 1)
        reconciled = ml.prepare_authored_fold(ROOM, compact_id=stale["id"])
        self.assertEqual(reconciled.get("reason"), "refresh_reconciled", reconciled)
        self.assertNotIn("selection", reconciled)
        receipts = list(ml.iter_events(chat_id=ROOM, kinds={"memory_compact_refresh"}))
        self.assertEqual([r["meta"]["replacement_compact_ids"] for r in receipts],
                         [[partial["compact_id"]], [rolled["compact_id"]]])
        self.assertEqual(ml.refresh_debt(ROOM)["needs_refresh"], 0)
        self.assertTrue(ml.read_compact(partial["compact_id"], ROOM)["ok"])

    def test_tier_skips_compact_that_shares_only_an_inherited_event(self):
        shared = self._msg(1, "shared inherited source")
        self._fold_hot_pair(2, "first recap")
        rolled = self._fold_hot_pair(4, "rolled recap")
        other = self._msg(6, "overlapping branch source")
        overlap = self._compact([shared, other])
        disjoint = self._compact([self._msg(7, "disjoint branch source")])
        with mock.patch.object(ml, "TIER_HI", 3), mock.patch.object(ml, "TIER_LO", 1):
            prepared = ml.prepare_authored_fold(ROOM)
        self.assertEqual(prepared["kind"], "tier", prepared)
        self.assertEqual({r["id"] for r in prepared["sources"]},
                         {rolled["compact_id"], disjoint["id"]})
        self.assertNotIn(overlap["id"], [r["id"] for r in prepared["sources"]])
        out = ml.apply_authored_fold(ROOM, prepared["selection"], "Disjoint tier recap.")
        self.assertTrue(out["ok"], out)

    def test_rolling_refuses_a_predecessor_consumed_after_prepare(self):
        before = self._compact([self._msg(1, "older compact source")])
        newest = self._compact([self._msg(2, "latest compact source")])
        self._msg(3, "hot source")
        self._msg(4, "hot tail")
        hot = ml.prepare_authored_fold(ROOM, source_kind="hot")
        self.assertEqual(hot["previous_compact"]["id"], newest["id"])
        upper = ml._write_compact(
            ROOM, {"summary": "tier recap"}, tier=2, depth=2, source_events=[],
            source_compacts=[before["id"], newest["id"]], event_count=2, continued=False,
            first_ts=before["first_ts"], last_ts=newest["last_ts"])
        out = ml.apply_authored_fold(ROOM, hot["selection"], "Keep this draft.")
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["reason"], "previous_compact_changed")
        self.assertEqual(out["retained_text"], "Keep this draft.")
        prepared = ml.prepare_authored_fold(ROOM, source_kind="hot")
        self.assertEqual(prepared["previous_compact"]["id"], upper["id"])
        out = ml.apply_authored_fold(ROOM, prepared["selection"], "Roll from current tier.")
        self.assertTrue(out["ok"], out)
        state = ml.rebuild_state(ROOM)
        self.assertEqual([m["id"] for m in state["frontier"]], [out["compact_id"]])
        receipt, = ml.iter_events(chat_id=ROOM, kinds={"memory_compact"})
        self.assertEqual(receipt["meta"]["tier"], state["frontier"][0]["tier"])

    def test_rolling_ignores_consumed_children_outside_history_page(self):
        rows = [self._msg(i, f"source {i}") for i in range(1, 24)]
        children = [self._compact([row]) for row in rows[:21]]
        upper = ml._write_compact(
            ROOM, {"summary": "broad current recap"}, tier=2, depth=2, source_events=[],
            source_compacts=[m["id"] for m in children], event_count=len(children),
            continued=False, first_ts=children[0]["first_ts"], last_ts=children[-1]["last_ts"])
        self.assertNotIn(upper["id"], [m["id"] for m in ml.list_compacts(ROOM)])
        prepared = ml.prepare_authored_fold(ROOM, source_kind="hot")
        self.assertEqual(prepared["previous_compact"]["id"], upper["id"])
        self.assertEqual([r["id"] for r in prepared["sources"]], [rows[21]["id"]])

    def test_invalid_rolling_child_does_not_supply_partial_coverage(self):
        rows = [self._msg(i, f"source {i}") for i in range(1, 3)]
        child = ml._write_compact(
            ROOM, {"summary": "invalid event-only tier"}, tier=2, depth=2,
            source_events=[rows[0]["id"]], source_compacts=[], event_count=1, continued=False,
            first_ts=rows[0]["ts"], last_ts=rows[0]["ts"])
        rolled = ml._write_compact(
            ROOM, {"summary": "recap with an invalid child"}, tier=2, depth=3,
            source_events=[rows[1]["id"]], source_compacts=[child["id"]],
            event_count=2, continued=False, first_ts=rows[0]["ts"], last_ts=rows[1]["ts"])
        evidence = self._evidence()
        self.assertFalse(ml.memory_provenance.compact_coverage(rolled["id"], evidence)["valid"])
        self.assertFalse(ml.memory_provenance.compact_evidence(rolled["id"], evidence)["valid"])
        state = ml.rebuild_state(ROOM)
        self.assertEqual(state["frontier"], [])
        self.assertEqual([r["id"] for r in state["hot"]], [r["id"] for r in rows])
        prepared = ml.prepare_authored_fold(ROOM, compact_id=rolled["id"])
        self.assertEqual(prepared["reason"], "no_refresh_group_for_target")
        self.assertNotIn("selection", prepared)
        self.assertTrue(ml.read_compact(rolled["id"], ROOM)["ok"], "history stays readable")

    def seed(self):
        for i in range(1, 12): self._msg(i, f'original {i}')
        return ml.prepare_authored_fold(ROOM, limit=3)

    def test_selected_recap_survives_rebuild_and_appended_tail(self):
        selected = self.seed()
        self.assertTrue(selected['shown_complete'])
        self._msg(100, 'later unsummarized tail')
        with mock.patch.object(ml, '_model_compact', side_effect=AssertionError('helper forbidden')):
            out = ml.apply_authored_fold(ROOM, selected['selection'], 'I retain what happened, with limits.')
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['source_ids'], [r['id'] for r in selected['sources']])
        self.assertEqual(ml.compact_text(out['compact_id'], ROOM), out['recap'])
        state = ml.rebuild_state(ROOM)
        self.assertTrue(any('later unsummarized' in r.get('line','') for r in state['hot']))
        self.assertTrue(list(ml.iter_events(chat_id=ROOM, kinds={'conversation_message'})))
        again = ml.apply_authored_fold(ROOM, selected['selection'], 'do not duplicate')
        self.assertFalse(again['ok'])

    def test_only_successful_author_commit_clears_offer(self):
        selected = self.seed()
        ml._fold_offers_write({ROOM: {'place': ROOM}})
        self._edit(1, 'changed before commit')
        refused = ml.apply_authored_fold(ROOM, selected['selection'], 'retained proposal')
        self.assertFalse(refused['ok'], refused)
        self.assertIn(ROOM, ml.fold_offers())
        current = ml.prepare_authored_fold(ROOM, limit=3)
        accepted = ml.apply_authored_fold(ROOM, current['selection'], 'Current authored recap.')
        self.assertTrue(accepted['ok'], accepted)
        self.assertNotIn(ROOM, ml.fold_offers())

    def test_changed_selection_and_empty_author_do_not_advance(self):
        selected = self.seed()
        out = ml.apply_authored_fold(ROOM, selected['selection'], '')
        self.assertFalse(out['ok'])
        self._edit(1, 'changed original')
        out = ml.apply_authored_fold(ROOM, selected['selection'], 'old recap')
        self.assertFalse(out['ok'])
        self.assertEqual(out['folded'], 0)
        self.assertEqual(out['retained_text'], 'old recap')

    def test_h2_refusal_never_becomes_canonical_after_rebuild(self):
        selected = self.seed()
        before = [r['id'] for r in ml.rebuild_state(ROOM)['hot']]
        out = ml.apply_authored_fold(ROOM, selected['selection'], 'Intro\n## Decisions\nImportant')
        self.assertFalse(out['ok'])
        self.assertEqual([r['id'] for r in ml.rebuild_state(ROOM)['hot']], before)
        self.assertFalse(list(ml.COMPACTS_DIR.rglob('*.md')))

    def test_force_hard_and_refresh_never_use_helper(self):
        self.seed()
        with mock.patch.object(ml, '_model_compact', side_effect=AssertionError('helper forbidden')):
            self.assertTrue(ml.fold_now(ROOM)['author_required'])
            self.assertTrue(ml.compact_if_due(ROOM, force=True)['author_required'])
            self.assertEqual(ml.refresh_compacts(ROOM)['reason'], 'acting_author_required')
            self.assertEqual(ml._fold_tiers_transactional(ROOM), ([], []))

    def test_rewrite_rejects_h2_and_rolls_back_nonempty_partial_readback(self):
        selected = self.seed()
        out = ml.apply_authored_fold(ROOM, selected['selection'], 'Original complete recap.')
        self.assertTrue(out['ok'], out)
        cid = out['compact_id']
        rejected = ml.rewrite_compact_text(cid, 'Intro\n## Decisions\nImportant', chat_id=ROOM)
        self.assertFalse(rejected['ok'])
        self.assertEqual(ml.compact_text(cid, ROOM), 'Original complete recap.')
        read = ml._read_compact_candidate
        def partial(path, chat):
            meta, recap = read(path, chat)
            return meta, 'partial' if recap == 'Replacement complete recap.' else recap
        with mock.patch.object(ml, '_read_compact_candidate', side_effect=partial):
            rejected = ml.rewrite_compact_text(cid, 'Replacement complete recap.', chat_id=ROOM)
        self.assertFalse(rejected['ok'])
        ml.rebuild_state(ROOM)
        self.assertEqual(ml.compact_text(cid, ROOM), 'Original complete recap.')

    def test_hard_hot_pressure_precedes_refresh_and_reduces_hot(self):
        hot, snapshot = self._messages_with_refresh()
        with mock.patch.object(ml, 'hot_bounds', return_value=(2, 3, 4, 1)), \
             mock.patch.object(ml, '_refresh_snapshot', return_value=snapshot):
            selected = ml.prepare_authored_fold(ROOM, limit=50)
        self.assertEqual(selected['kind'], 'hot', selected)
        self.assertTrue(selected['sources'])
        self.assertTrue(selected['pressure']['hard'])
        self.assertIn('token_cap', selected['pressure']['hard_reasons'])
        self.assertEqual(selected['selection_cause'], 'hard_hot_before_refresh')
        self.assertEqual(selected['hot_after_if_no_new_events'],
                         len(hot) - len(selected['sources']))
        self.assertEqual([r['id'] for r in selected['sources']],
                         [r['id'] for r in hot[:len(selected['sources'])]])
        before = len(ml.rebuild_state(ROOM)['hot'])
        out = ml.apply_authored_fold(ROOM, selected['selection'], 'Authored hot-pressure recap.')
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['hot'], before - len(selected['sources']))

    def test_broken_refresh_does_not_block_hard_hot_repair(self):
        hot, snapshot = self._messages_with_refresh()
        snapshot['groups']['g']['target_error'] = 'broken_refresh_source'
        with mock.patch.object(ml, 'hot_bounds', return_value=(2, 3, 4, 1)), \
             mock.patch.object(ml, '_refresh_snapshot', return_value=snapshot):
            selected = ml.prepare_authored_fold(ROOM, limit=50)
        self.assertEqual(selected['kind'], 'hot', selected)
        self.assertTrue(selected['sources'])
        self.assertEqual(selected['hot_after_if_no_new_events'],
                         len(hot) - len(selected['sources']))

    def test_soft_residual_pressure_still_offers_and_sizes_from_physical_hot(self):
        for i in range(1, 3):
            self._msg(i, f'provable {i}')
        self._save_legacy_residual(20)
        with mock.patch.object(ml, 'hot_bounds', return_value=(2, 3, 4, 10000)), \
             mock.patch.object(ml, '_drop_unprovable_inputs',
                               side_effect=lambda rows, _chat: [
                                   row for row in rows if row.get('id') != 'old-cursor-only']), \
             mock.patch.object(ml, 'plan_hot_fold', wraps=ml.plan_hot_fold) as planner, \
             mock.patch.object(ml, '_note_fold_offer'):
            offer = ml.compact_if_due(ROOM)
        self.assertTrue(offer['offered'], offer)
        self.assertEqual(offer['hot'], 3)
        self.assertEqual(offer['plan']['count'], 3)
        self.assertEqual(planner.call_args.kwargs['physical_pressure']['count'], 3)

    def test_hard_hot_pressure_does_not_read_refresh_state(self):
        self._messages_with_refresh()
        with mock.patch.object(ml, 'hot_bounds', return_value=(2, 3, 4, 1)), \
             mock.patch.object(ml, '_refresh_snapshot', side_effect=OSError('refresh unreadable')):
            selected = ml.prepare_authored_fold(ROOM, limit=50)
        self.assertEqual(selected['kind'], 'hot', selected)
        self.assertTrue(selected['sources'])

    def test_soft_pressure_keeps_refresh_priority(self):
        _, snapshot = self._messages_with_refresh()
        with mock.patch.object(ml, '_refresh_snapshot', return_value=snapshot):
            selected = ml.prepare_authored_fold(ROOM, limit=50)
        self.assertEqual(selected['kind'], 'refresh', selected)
        self.assertEqual([r['id'] for r in selected['sources']], snapshot['groups']['g']['target_ids'])

    def test_explicit_refresh_target_is_not_preempted_by_hard_hot(self):
        _, snapshot = self._messages_with_refresh()
        with mock.patch.object(ml, 'hot_bounds', return_value=(2, 3, 4, 1)), \
             mock.patch.object(ml, '_refresh_snapshot', return_value=snapshot):
            selected = ml.prepare_authored_fold(ROOM, limit=50, compact_id='old')
        self.assertEqual(selected['kind'], 'refresh', selected)
        self.assertEqual([r['id'] for r in selected['sources']], snapshot['groups']['g']['target_ids'])

    def test_fold_offer_stores_structured_pressure_reasons(self):
        rows = [{'line': '1234567890', 'tokens': 5} for _ in range(4)]
        with mock.patch.object(ml, 'hot_bounds', return_value=(1, 2, 3, 4)):
            pressure = ml._fold_pressure(rows, place=ROOM, tape_chars=15, tier_due=True)
        self.assertEqual(pressure['hard_reasons'], ['token_cap', 'tape_chars', 'hard_window'])
        self.assertIn('tier_window', pressure['other_reasons'])
        ml._note_fold_offer(ROOM, {'count': 4, 'tokens': 20, 'fold': 2,
                                   'reason': 'token_cap'}, hard=True, pressure=pressure)
        saved = ml.fold_offers()[ROOM]
        self.assertEqual(saved['pressure'], pressure)
        self.assertEqual(saved['reason'], 'token_cap')

    def test_residual_bytes_can_make_auto_prefer_a_provable_hot_prefix(self):
        hot, snapshot = self._messages_with_refresh()
        tape_limit = sum(len(row['line']) for row in hot) + 50
        self._save_legacy_residual(60)
        with mock.patch.object(ml, 'hot_bounds', return_value=(100, 200, 400, 1000000)), \
             mock.patch.object(ml, 'tape_chars_for', return_value=tape_limit), \
             mock.patch.object(ml, '_refresh_snapshot', return_value=snapshot):
            offer = ml.compact_if_due(ROOM)
            prepared = ml.prepare_authored_fold(ROOM, limit=1)
        self.assertTrue(offer['offered'])
        self.assertEqual(prepared['kind'], 'hot')
        self.assertIn('tape_chars', prepared['pressure']['hard_reasons'])
        self.assertEqual(prepared['sources'], hot[:1])

    def test_hot_forecast_counts_residual_rows_preserved_by_apply(self):
        for i in range(1, 6):
            self._msg(i, f'canonical {i}')
        self._save_legacy_residual(60)
        selected = ml.prepare_authored_fold(ROOM, source_kind='hot', limit=1)
        applied = ml.apply_authored_fold(ROOM, selected['selection'], 'Authored canon recap.')
        self.assertTrue(applied['ok'], applied)
        self.assertEqual(selected['hot'], 6)
        self.assertEqual(applied['hot'], selected['hot_after_if_no_new_events'])
        self.assertEqual(applied['hot'], 5)

    def test_residual_token_pressure_uses_current_bytes_not_old_cached_tokens(self):
        hot, snapshot = self._messages_with_refresh()
        token_limit = sum(row['tokens'] for row in hot) + hot[0]['tokens']
        self._save_legacy_residual(300)
        with mock.patch.object(ml, 'hot_bounds', return_value=(100, 200, 400, token_limit)), \
             mock.patch.object(ml, 'tape_chars_for', return_value=0), \
             mock.patch.object(ml, '_refresh_snapshot', return_value=snapshot):
            selected = ml.prepare_authored_fold(ROOM, limit=1)
        self.assertEqual(selected['kind'], 'hot')
        self.assertEqual(selected['pressure']['hard_reasons'], ['token_cap'])

    def test_hard_pressure_without_legal_prefix_explains_blocker(self):
        self._msg(1, 'sole provable source')
        self._save_legacy_residual(300)
        with mock.patch.object(ml, 'tape_chars_for', return_value=200), \
             mock.patch.object(ml, '_refresh_snapshot', side_effect=AssertionError('refresh detour')):
            self.assertTrue(ml.compact_if_due(ROOM)['offered'])
            selected = ml.prepare_authored_fold(ROOM)
        self.assertEqual(selected['reason'], 'hard_hot_no_selectable_prefix')
        self.assertEqual(selected['sources'], [])
        self.assertTrue(selected['pressure']['hard'])

    def _save_legacy_residual(self, characters):
        state = ml._load_state(ROOM, rebuild=False)
        state['hot'].append(dict(state['hot'][0], id='old-cursor-only',
                                 source_id='999', line='x' * characters))
        ml._save_state(state)

    def _messages_with_refresh(self):
        for i in range(1, 12):
            self._msg(i, f'pressure source {i}')
        hot = ml._drop_unprovable_inputs(ml.rebuild_state(ROOM)['hot'], ROOM)
        group = {
            'group_id': 'g', 'target_ids': [r['id'] for r in hot[:2]],
            'root_ids': ['old'], 'stale_ids': ['old'],
            'target_rows': hot[:2], 'covered_positions': set(),
            'receipt_complete': False, 'replacement_compact_ids': [],
        }
        snapshot = {'unresolved_groups': [group], 'artifact_group': {'old': 'g'},
                    'groups': {'g': group}}
        return hot, snapshot


def _label(row):
    return str(row.get('source_id') or row.get('id'))


def early_edit_answers(case, *, limit):
    """Две последовательные свёртки, правка раннего источника, refresh — ответы места поимённо.

    Источники названы по номеру сообщения (правка — `1:edit:1`), поэтому ответы двух прогонов
    в разных деревьях сравнимы: id свёрток и событий несут время.
    """
    rows = [case._msg(i, f'synthetic source {i}') for i in range(1, 7)]
    seed = case._compact(rows[:1], summary='Seed recap')
    rewritten = ml.rewrite_compact_text(
        seed['id'], 'Seed recap', chat_id=ROOM,
        open_threads=['Продолжить 🐺 "эту нить"  \r\n  с отступом и продолжением', 'Вторая нить'])
    assert rewritten['ok'], rewritten
    folds, predecessor = [], seed['id']
    for start in (1, 3):
        hot = ml.rebuild_state(ROOM)['hot']
        selected = ml.prepare_authored_fold(ROOM, source_kind='hot', limit=2)
        out = ml.apply_authored_fold(ROOM, selected['selection'], f'Authored recap {start}')
        assert out['ok'], out
        folds.append({'sources': [_label(r) for r in selected['sources']],
                      'hot_prefix': [_label(r) for r in hot[:2]],
                      'previous_is_tip': selected['previous_compact']['id'] == predecessor,
                      'threads': ml.read_compact(out['compact_id'], ROOM)['open_threads']})
        predecessor = out['compact_id']
    revised = case._edit(1, 'edited early source')
    expected = [_label(revised), *(_label(r) for r in rows[1:5])]
    groups = [[_label(r) for r in group['target_rows']]
              for group in ml._refresh_snapshot(ROOM)['unresolved_groups']]
    steps = []
    for _ in range(6):
        selected = ml.prepare_authored_fold(ROOM, compact_id=predecessor, limit=limit)
        if not selected.get('selection'):
            steps.append(selected.get('reason'))
            break
        out = ml.apply_authored_fold(ROOM, selected['selection'], f'Refreshed part {len(steps) + 1}.')
        assert out['ok'], out
        steps.append([_label(r) for r in selected['sources']])
    return {'folds': folds, 'targets': groups, 'steps': steps, 'expected': expected,
            'hot': [_label(r) for r in ml.rebuild_state(ROOM)['hot']],
            'debt': ml.refresh_debt(ROOM)['needs_refresh']}


class _FormerLeaves(dict):
    """Листья всех показных свёрток, собранные заранее — как `_refresh_snapshot` делал до 05.12."""

    def __init__(self, graph):
        super().__init__()
        for compact_id in graph:
            ml._refresh_graph_leaves(compact_id, graph, self)


class _FormerCandidates(dict):
    """«Событие → кандидаты», собранный заранее из тех же листьев."""

    def __init__(self, graph):
        super().__init__()
        leaves = _FormerLeaves(graph)
        for compact_id in graph:
            for event_id in set(leaves[compact_id]):
                self.setdefault(event_id, set()).add(compact_id)


def _former_traversal(parsed, evidence_index, *, require_current=True):
    """Полный обход каждой свёртки вместо пакета валидности — как до 05.12."""
    return {cid: ml.memory_provenance._memoized_resolution(cid, evidence_index,
                                                            require_current=require_current)
            for cid in sorted(parsed, key=lambda cid: parsed[cid][0]['depth'])}


def _in_a_fresh_place(function):
    """Прогнать `function(case)` на новом дереве жизни: пути модуля подменены на время вызова."""
    case = Base('setUp')
    case.setUp()
    try:
        return function(case)
    finally:
        case.tearDown()


class EarlyEditRestoresEveryExpectedEvent(Base):
    """Ревью 06.12, пункт 1: две последовательные свёртки и правка раннего источника.

    «2 из 5» — это первый шаг refresh с явным `limit=2` (так узко сделан пробник и
    `test_long_rolling_chain…`): выборка — начало списка целей, остальные цели остаются в
    доле группы и приходят следующими шагами. Штатный вызов инструмента берёт все пять сразу.
    Здесь закреплено, что на этом пути не теряется ни один источник и ни одна нить.
    """

    EXPECTED_THREADS = '- Продолжить 🐺 "эту нить"  \r\n  с отступом и продолжением\n- Вторая нить'

    def test_two_consecutive_folds_keep_exact_sources_and_open_threads(self):
        answer = early_edit_answers(self, limit=50)
        first, second = answer['folds']
        self.assertEqual(first['sources'], ['2', '3'])
        self.assertEqual(second['sources'], ['4', '5'])
        for fold, sources in ((first, ['2', '3']), (second, ['4', '5'])):
            self.assertEqual(fold['hot_prefix'], sources)
            self.assertTrue(fold['previous_is_tip'], 'the second fold did not continue the first')
            self.assertEqual(fold['threads'], self.EXPECTED_THREADS)
        self.assertEqual((answer['hot'], answer['debt']), (['6'], 0))

    def test_edit_of_an_early_source_restores_all_five_expected_events(self):
        answer = early_edit_answers(self, limit=50)
        self.assertEqual(answer['expected'], ['1:edit:1', '2', '3', '4', '5'])
        self.assertEqual(answer['targets'], [answer['expected']], 'the group names five events')
        self.assertEqual(answer['steps'], [answer['expected'], 'already_refreshed'],
                         'one refresh takes all five — not two — and the group is closed')
        self.assertEqual((answer['hot'], answer['debt']), (['6'], 0))

    def test_a_narrow_refresh_covers_all_five_in_steps_and_loses_none(self):
        answer = early_edit_answers(self, limit=2)
        self.assertEqual(answer['targets'], [answer['expected']])
        self.assertEqual(answer['steps'], [answer['expected'][:2], answer['expected'][2:4],
                                           answer['expected'][4:], 'already_refreshed'])
        self.assertEqual((answer['hot'], answer['debt']), (['6'], 0))

    def test_the_tool_takes_all_five_and_says_what_a_narrow_call_leaves(self):
        rows = [self._msg(i, f'synthetic source {i}') for i in range(1, 7)]
        predecessor = self._compact(rows[:1], summary='Seed recap')['id']
        for start in (1, 3):
            selected = ml.prepare_authored_fold(ROOM, source_kind='hot', limit=2)
            predecessor = ml.apply_authored_fold(
                ROOM, selected['selection'], f'Authored recap {start}')['compact_id']
        self._edit(1, 'edited early source')
        usual = json.loads(agent.tool_memory_compact('prepare', place=ROOM, compact_id=predecessor))
        self.assertEqual([_label(r) for r in usual['sources']], ['1:edit:1', '2', '3', '4', '5'])
        self.assertEqual(usual['remaining_unselected'], 0)
        narrow = json.loads(agent.tool_memory_compact('prepare', place=ROOM, compact_id=predecessor,
                                                      limit=2))
        self.assertEqual([_label(r) for r in narrow['sources']], ['1:edit:1', '2'])
        self.assertEqual(narrow['remaining_unselected'], 3, 'the rest is named, not dropped')

    def test_the_narrow_variant_answers_the_same_with_the_former_index_and_traversal(self):
        """«Узкий вариант со старым обходом»: заранее собранные листья и справочник кандидатов
        и полный обход вместо пакета валидности дают те же пять и те же шаги."""
        for limit in (2, 50):
            with self.subTest(limit=limit):
                current = _in_a_fresh_place(lambda case: early_edit_answers(case, limit=limit))

                def as_before(case):
                    with mock.patch.object(ml, '_PresentableLeaves', _FormerLeaves), \
                         mock.patch.object(ml, '_RefreshCandidates', _FormerCandidates), \
                         mock.patch.object(ml.memory_provenance, 'compact_validity_batch',
                                           _former_traversal):
                        return early_edit_answers(case, limit=limit)

                former = _in_a_fresh_place(as_before)
                self.assertEqual(former['folds'], current['folds'])
                self.assertEqual((former['targets'], former['steps'], former['hot'], former['debt']),
                                 (current['targets'], current['steps'], current['hot'], current['debt']))
                self.assertEqual(current['steps'][:1], [current['expected'][:limit]])


if __name__ == '__main__': unittest.main()
