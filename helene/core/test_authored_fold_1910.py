"""Acting-turn episodic recap: exact selected sources, no auxiliary generation."""
import json
import unittest
from unittest import mock
import memory_life as ml
from test_coverage_vs_current import Base, ROOM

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
        # Издание, 03.12.2026 (адверсарное ревью): давление, которое держат ТОЛЬКО
        # несвёртываемые строки, предложением не становится. В окно десктопа вставляют текст
        # любой длины, строка, которой не принимает индекс доказательств, остаётся в кольце
        # навсегда — предложение ждало бы автора вечно. В живом ядре этот сценарий выставляет
        # предложение и отвечает `hard_hot_no_selectable_prefix`; у издания автор, который
        # спросит сам, видит предел в `pressure.unrelievable`.
        self._msg(1, 'sole provable source')
        self._save_legacy_residual(300)
        with mock.patch.object(ml, 'tape_chars_for', return_value=200), \
             mock.patch.object(ml, '_refresh_snapshot', side_effect=AssertionError('refresh detour')):
            offered = ml.compact_if_due(ROOM)
            selected = ml.prepare_authored_fold(ROOM, source_kind='hot')
        self.assertFalse(offered['offered'], offered)
        self.assertFalse(ml.fold_offers().get(ROOM))
        self.assertEqual(selected['reason'], 'nothing_to_fold')
        self.assertEqual(selected['sources'], [])
        self.assertEqual(selected['pressure']['unrelievable'], ['tape_chars'])
        self.assertFalse(selected['pressure']['hard'])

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


if __name__ == '__main__': unittest.main()
