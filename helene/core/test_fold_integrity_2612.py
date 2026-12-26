"""Hélène: a failed offer is not an empty book; rolling folds bind both inputs."""
import hashlib
import json
import re
from pathlib import Path
from unittest import mock

import agent
import frame_language
import memory_life as ml
import run_context
import tool_language
from run_manager import RunManager
from test_coverage_vs_current import Base, ROOM, OTHER


class FoldIntegrity(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(ml, '_FOLD_OFFERS', ml.MEM_DIR / '.state/fold_offers.json'))

    def test_unreadable_then_writable_preserves_other_places_and_retries(self):
        ml._fold_offers_write({ROOM: {'place': ROOM}, OTHER: {'place': OTHER}})
        before = ml._FOLD_OFFERS.read_bytes()
        read = Path.read_text

        def blocked(path, *args, **kwargs):
            if path == ml._FOLD_OFFERS:
                raise PermissionError('locked')
            return read(path, *args, **kwargs)

        with mock.patch.object(Path, 'read_text', blocked):
            out = ml.compact_if_due('window', force=True)
            self.assertFalse(out['offered'], out)
            self.assertTrue(out['offer_due'])
            self.assertEqual(out['reason'], 'fold_offers_unavailable')
            self.assertFalse(ml.clear_fold_offer(ROOM))
            with self.assertRaises(ml.FoldOffersUnavailable):
                ml.reject_fold(OTHER)
            self.assertEqual(ml._FOLD_OFFERS.read_bytes(), before)
        self.assertTrue(ml.compact_if_due('window', force=True)['offered'])
        self.assertCountEqual(ml.fold_offers(), [ROOM, OTHER, 'window'])

    def test_corruption_is_visible_and_not_replaced(self):
        self.assertEqual(ml.fold_offers(), {})
        self.assertEqual(json.loads(agent.tool_memory_compact('accept', place=ROOM))['reason'], 'no_fold_offer')
        ml._FOLD_OFFERS.parent.mkdir(parents=True, exist_ok=True)
        for damaged in (b'[]', b'{"-2":', b'\xff', b'{"-2":null}', b'{"-2":{},"-2":{}}'):
            with self.subTest(damaged=damaged):
                ml._FOLD_OFFERS.write_bytes(damaged)
                self.assertFalse(ml._note_fold_offer(ROOM, {'count': 1}))
                self.assertEqual(ml._FOLD_OFFERS.read_bytes(), damaged)
                out = json.loads(agent.tool_memory_compact('accept', place=ROOM))
                self.assertEqual(out['reason'], 'fold_offers_unavailable')
                self.assertNotIn('selection', out)
                with frame_language.use('fr'):
                    state = agent.build_state_evidence_block()
                    self.assertIn('fold_offers_unreadable', state)
                    self.assertIn(frame_language.text('memory.offer.unavailable'), state)
        ml._FOLD_OFFERS.write_text('{}', encoding='utf8')
        self.assertTrue(ml._note_fold_offer(ROOM, {'count': 1}))
        self.assertNotIn('fold_offers_unreadable', agent.build_state_evidence_block())

    def test_failed_write_does_not_claim_offer_or_obscure_published_compact(self):
        for i in range(1, 7):
            self._msg(i, f'source {i}')
        ml._fold_offers_write({ROOM: {'place': ROOM}, OTHER: {'place': OTHER}})
        before = ml._FOLD_OFFERS.read_bytes()
        draft = ml.prepare_authored_fold(ROOM, source_kind='hot')
        with mock.patch.object(ml, '_fold_offers_write', side_effect=PermissionError('locked')):
            result = ml.compact_if_due(ROOM, force=True)
            self.assertFalse(result['ok'] or result['offered'])
            self.assertTrue(result['offer_due'])
            self.assertEqual(result['reason'], 'fold_offers_unavailable')
            out = ml.apply_authored_fold(ROOM, draft['selection'], 'Authored text')
            self.assertTrue(out['ok'], out)
            self.assertEqual(ml.read_compact(out['compact_id'], ROOM)['recap'], 'Authored text')
        self.assertEqual(ml._FOLD_OFFERS.read_bytes(), before)
        self.assertFalse(ml.compact_if_due(ROOM)['offered'])
        self.assertEqual(list(ml.fold_offers()), [OTHER])

    def test_accept_remeasures_offer_and_respects_previous_keep(self):
        with mock.patch.object(ml, 'hot_bounds', return_value=(4, 6, 12, 1000000)):
            for i in range(1, 9):
                self._msg(i, f'source {i}', ts=float(i * ml.EPISODE_GAP_SEC))
            self.assertTrue(ml.compact_if_due(ROOM)['offered'])
            self.assertEqual(ml.fold_offers()[ROOM]['fold'], 4)
        self._msg(9, 'new tail', ts=float(9 * ml.EPISODE_GAP_SEC))
        with mock.patch.object(ml, 'hot_bounds', return_value=(2, 6, 12, 1000000)):
            prepared = json.loads(agent.tool_memory_compact('accept', place=ROOM))
            self.assertEqual((prepared['target_keep'], prepared['offer_fold'], prepared['selected_count']), (4, 5, 5))
        # An offer that no longer applies must not turn into force or refresh.
        self.assertNotIn('selection', json.loads(agent.tool_memory_compact('accept', place=ROOM)))

    def test_offer_receipt_is_not_the_planners_intent(self):
        for failure in ('_note_fold_offer', '_fold_offers_write'):
            with self.subTest(failure=failure), mock.patch.object(ml, failure, return_value=False):
                out = ml.compact_if_due(ROOM, force=True)
                self.assertTrue(out['offer_due'])
                self.assertFalse(out['ok'] or out['offered'])
                self.assertEqual(ml.fold_offers(), {})
        self.assertTrue(ml.compact_if_due(ROOM, force=True)['offered'])

    def test_context_language_does_not_change_offer_selection_or_source(self):
        for i in range(1, 5):
            self._msg(i, f'original 🐺 {i}', ts=float(i * ml.EPISODE_GAP_SEC))
        with mock.patch.object(ml, 'hot_bounds', return_value=(2, 3, 4, 100000)):
            self.assertTrue(ml.compact_if_due(ROOM)['offered'])
            selections = set()
            for ui, language in zip(frame_language.LANGUAGES, ('zh', 'ru', 'en', 'fr')):
                with mock.patch.object(frame_language, 'settings', return_value={
                        'lang': ui, 'agent': {'frame_language': language}}):
                    tool, = tool_language.apply([agent.MEMORY_COMPACT_TOOL])
                    self.assertIn('accept', tool['input_schema']['properties']['action']['enum'])
                    self.assertEqual(tool['description'], frame_language.text('schema.tool.4cd2a2339188c794'))
                    draft = json.loads(agent.tool_memory_compact('accept', place=ROOM))
                    self.assertEqual(draft['instruction'], frame_language.text('memory.fold.prepare'))
                    self.assertIn('original 🐺 1', draft['sources'][0]['line'])
                    selections.add(draft['selection'])
            self.assertEqual(len(selections), 1)

    def test_two_rolling_folds_pin_threads_and_cover_only_local_sources(self):
        for chat in ('window', '42'):
            with self.subTest(chat=chat):
                rows = [self._msg(i, f'{chat} source {i}', chat=chat) for i in range(1, 7)]
                first = ml.prepare_authored_fold(chat, source_kind='hot', limit=1)
                self.assertNotIn('previous_compact', first)
                old = ml.apply_authored_fold(chat, first['selection'], f'first {chat}')
                cid = old['compact_id']
                thread = 'Exact  \r\n  continuation 🐺'
                self.assertTrue(ml.rewrite_compact_text(cid, f'first {chat}', chat_id=chat, open_threads=[thread])['ok'])
                before = (ml.BASE / old['path']).read_bytes()
                for index in (1, 3):
                    draft = ml.prepare_authored_fold(chat, source_kind='hot', limit=2)
                    previous = draft['previous_compact']
                    self.assertEqual(previous['id'], cid)
                    self.assertEqual(previous['open_threads'], '- ' + thread)
                    self.assertEqual(previous['sha256'], hashlib.sha256(before).hexdigest())
                    self.assertEqual([r['id'] for r in draft['sources']], [r['id'] for r in rows[index:index+2]])
                    result = ml.apply_authored_fold(chat, draft['selection'], f'rolling {chat} {index}')
                    self.assertTrue(result['ok'], result)
                    self.assertEqual(result['merged_compact_id'], cid)
                    self.assertEqual((ml.BASE / old['path']).read_bytes(), before)
                    cid, old = result['compact_id'], result
                    before = (ml.BASE / result['path']).read_bytes()
                    proof = ml.memory_provenance.compact_evidence(cid, self._evidence())
                    self.assertCountEqual(proof['leaves'], [r['id'] for r in rows[:index+2]])
                    self.assertEqual(ml._tier_fold_leaves(ml.read_artifact_meta(ml.BASE / result['path']), []),
                                     frozenset(proof['leaves']))
                self.assertEqual([r['id'] for r in ml.rebuild_state(chat)['hot']], [rows[-1]['id']])

    def test_exact_inline_boundary_and_stale_thread_refusal(self):
        old = self._compact([self._msg(1, 'old')], summary='previous 🐺 ' * 340)
        for i in range(2, 7):
            self._msg(i, f'new {i}')
        with frame_language.use('zh'):
            with mock.patch.object(agent, '_tool_inline_chars', return_value=4000):
                blocked = json.loads(agent.tool_memory_compact('prepare', place=ROOM, source_kind='hot'))
            self.assertEqual(blocked['reason'], 'previous_compact_exceeds_tool_view')
            self.assertNotIn('selection', blocked)
            self.assertFalse(list((ml.STATE_DIR / 'authored').glob('*.json')))
            boundary = blocked['required_view_chars']
            with mock.patch.object(agent, '_tool_inline_chars', return_value=boundary):
                response = agent.tool_memory_compact('prepare', place=ROOM, source_kind='hot')
            self.assertEqual(len(response), boundary)
            self.assertFalse(RunManager._inline_text(response, boundary)['truncated'])
            out = json.loads(response)
            self.assertEqual(len(out['sources']), 1)
            self.assertEqual(out['previous_compact']['recap'], ('previous 🐺 ' * 340).strip())
            self.assertIn('previous_compact', out['instruction'])
        draft = ml.prepare_authored_fold(ROOM, source_kind='hot', budget_chars=1)
        self.assertEqual(draft['selection'], out['selection'])
        self.assertTrue(draft['over_size_hint'])
        self.assertEqual(draft['source_chars'], sum(len(json.dumps(x, ensure_ascii=False))
                         for x in [draft['previous_compact'], *draft['sources']]))
        self.assertTrue(ml.rewrite_compact_text(old['id'], out['previous_compact']['recap'],
                                               chat_id=ROOM, open_threads=['edited'])['ok'])
        rejected = ml.apply_authored_fold(ROOM, out['selection'], 'keep this draft')
        self.assertEqual(rejected['reason'], 'previous_compact_changed')
        self.assertEqual(rejected['retained_text'], 'keep this draft')
        self.assertEqual(len(ml.rebuild_state(ROOM)['hot']), 5)

    def test_rolling_result_ref_requires_every_byte_in_the_answered_model_input(self):
        from test_agent_read_admission_230 import sdk_fixture, response

        previous = self._compact([self._msg(1, 'first')], summary='previous recap 🐺')
        self._msg(2, 'x' * 5000 + ' END-SOURCE')
        self._msg(3, 'latest')
        manager = RunManager(self.tmp / 'runs')
        context = manager.create(run_context.RunContext.create(kind='computer', goal='fold',
                                 principal_id='owner', scope='owner'), 'synthetic')
        manager.transition(context.run_id, 'running')
        token = run_context.set_run(context.with_status('running'))
        self.addCleanup(run_context.reset_run, token)
        selections = set()
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                draft = json.loads(agent.tool_memory_compact('prepare', place=ROOM, source_kind='hot'))
                self.assertEqual(draft['previous_compact']['id'], previous['id'])
                self.assertTrue(draft['sources'][0]['line'].endswith(' END-SOURCE'))
                selections.add(draft['selection'])
        self.assertEqual(len(selections), 1)
        selection, = selections
        fold = {'action': 'fold', 'selection': selection, 'place': ROOM, 'text': 'combined'}
        state = {'phase': 'prepare', 'n': 0}

        def call(name, args):
            state['n'] += 1
            return response(call={'id': f"tool-{state['n']}", 'name': name, 'input': args})

        def read(offset):
            return call('read_run_result', dict(result=state['id'], byte_offset=offset, byte_limit=700))

        def create(**kw):
            phase = state['phase']
            if phase == 'prepare':
                state['phase'] = 'unread'
                return call('memory_compact', dict(action='prepare', place=ROOM, source_kind='hot'))
            body = next(b['content'] for b in kw['messages'][-1]['content'] if b.get('type') == 'tool_result')
            if phase == 'unread':
                state['id'] = re.search(r'\[ResultRef run=\S+ id=(\S+)', body).group(1)
                state['phase'] = 'refused'
                return call('memory_compact', fold)
            data, _ = json.JSONDecoder().raw_decode(body)
            if phase in ('refused', 'gap'):
                self.assertEqual(data['reason'], 'fold_review_incomplete')
                self.assertEqual(data['retained_text'], 'combined')
                self.assertEqual(len(list(ml.COMPACTS_DIR.rglob('*.md'))), 1)
                state['phase'] = 'read' if phase == 'refused' else 'last'
                return read(1 if phase == 'refused' else 0)
            if phase == 'read':
                if not data['eof']:
                    return read(data['next_offset'])
                state['phase'] = 'gap'
                return call('memory_compact', fold)
            if phase == 'last':
                state['phase'] = 'publish'
                self.assertEqual(data['offset'], 0)
                return call('memory_compact', fold)
            self.assertTrue(data['ok'], data)
            self.assertEqual(data['merged_compact_id'], previous['id'])
            self.assertEqual(data['hot'], 1)
            self.assertEqual(ml.read_compact(data['compact_id'], ROOM)['recap'], 'combined')
            state['phase'] = 'done'
            return response()

        with sdk_fixture(self.tmp, create), mock.patch.object(agent, '_RUN_MANAGER', manager):
            tools = [t for t in agent.catalog_tools_for(agent.ChannelContext(owner=True))
                     if t['name'] in ('memory_compact', 'read_run_result')]
            agent._terminal_tool_loop(system='synthetic', messages=[{'role': 'user', 'content': 'fold'}],
                                      tools=tools, max_iters=30)
        self.assertEqual(state['phase'], 'done')
