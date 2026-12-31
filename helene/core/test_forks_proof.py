"""Formation / claims consumers on real, isolated canonical files; no models."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import formation
import forks_proof
import forks_runtime as runtime
import group_context
import identity
import memory_index
import memory_life as life
import memory_provenance as proof
import people
from test_coverage_vs_current import Base, ROOM, OTHER


class Formation(Base):
    def tearDown(self):
        # Release the SQL lease before Base removes the tree on Windows.
        try:
            self.doCleanups()
        finally:
            super().tearDown()

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(life, '_FOLD_OFFERS', life.MEM_DIR / '.state/fold_offers.json'))
        for module, name, value in (
            (group_context, 'GROUPS_DIR', life.MEM_DIR / 'groups'),
            (identity, 'STATE_PATH', life.MEM_DIR / '.state/identity/state.json'),
            (people, 'BASE', self.tmp), (people, 'PEOPLE_DIR', life.MEM_DIR / 'people'),
            (memory_index, 'BASE', self.tmp), (memory_index, 'MEM_DIR', life.MEM_DIR),
            (formation, 'LOCK_PATH', life.STATE_DIR / 'formation.lock'),
            (formation, 'REQUEST_PATH', life.STATE_DIR / 'formation.request.json'),
            (formation, 'STATE_PATH', life.STATE_DIR / 'formation.json'),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.object(formation.appetite, 'usage_delta', return_value='mock'))
        self.enterContext(patch.object(formation, '_recall_probe', return_value=[]))
        self.enterContext(patch.object(formation.llm, 'chat', side_effect=AssertionError('live model')))

    def _claim(self, kind, refs, text='remember', **extra):
        raw = dict(subject='Aster', kind=kind, text=text, confidence='observed', evidence_ids=refs)
        candidate = formation._clean_claim(dict(raw, **extra), set(refs))
        cid, _ = formation._write_claim(candidate, dict(status='supported', evidence_ids=refs), life._id('rr'))
        return cid

    def _open(self):
        store = self.enterContext(runtime.Store())
        store.import_room(ROOM)
        self.enterContext(runtime.activate(store))
        self.enterContext(patch.object(proof, 'claim_evidence_index', side_effect=AssertionError('full proof')))
        self.enterContext(patch.object(formation, '_frontier_metas', side_effect=AssertionError('old cursor')))
        return store

    def test_visible_frontier_reappears_after_sibling_edit_no_cursor_scan(self):
        a, b = self._msg(1, 'left'), self._msg(2, 'right')
        left, right = self._compact([a]), self._compact([b])
        parent = life._write_compact(ROOM, {'summary': 'not evidence'}, tier=2, depth=2,
            continued=False, source_events=[], source_compacts=[left['id'], right['id']],
            event_count=2, first_ts=a['ts'], last_ts=b['ts'])
        self._open()
        self.assertEqual(formation.pending_compacts(), [parent])
        text, allowed = formation._source_bundle([parent])
        self.assertEqual(allowed, {a['id'], b['id']})
        self.assertNotIn('not evidence', text)
        self.assertLess(text.index('left'), text.index('right'))
        self._edit(2, 'replacement')
        self.assertEqual(formation.pending_compacts(), [left])
        with self.assertRaisesRegex(RuntimeError, 'superseded'):
            formation._source_bundle([parent])
        with patch.object(Path, 'glob', side_effect=AssertionError('inventory')):
            self.assertEqual(formation.status()['pending'], 1)
            self.assertEqual(formation.pending_compacts(), [left])

    def test_dossier_projection_rechecks_text_proof_and_localized_label(self):
        import frame_language
        event = self._msg(1, 'source')
        self._open()
        cid = self._claim('person', [event['id']], 'quoted text')
        people.write('aster', 'Aster', {people.WHO: 'authored'})
        people.append_fact('aster', 'Aster', 'quoted text', source_ref=cid + '|observed')
        raw = people.read_text('aster')
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                label = proof.claim_prompt_label(proof.CLAIM_SUPPORTED_INFERRED_KIND)
                view = people.prompt_dossier('aster', raw)
                self.assertIn(f'[{label}] quoted text', view)
                self.assertIn(f'[source:{cid}]', view)
                self.assertNotIn(cid, people.prompt_dossier('aster', raw, wanted=set()))
        for old, new in [('quoted text', 'changed'), ('public', 'private'),
                         ('s2', 's3'), ('|observed', '|inferred')]:
            self.assertNotIn(cid, people.prompt_dossier('aster', raw.replace(old, new)))
        self._edit(1, 'new source')
        view = people.prompt_dossier('aster', raw)
        self.assertIn('authored', view)
        self.assertNotIn(cid, view)
        self.assertEqual(people.read_text('aster'), raw)

    def test_global_shift_lanes_and_edition_authored_note_projection(self):
        import authored_notes
        import brain
        import panel
        self._open()
        life.append_event('identity_note', text='global identity')
        life.append_event('identity_shift', chat_id=ROOM, text='local identity')
        life.append_event('brain_switch', text='global switch')
        life.append_event('brain_switch', chat_id=ROOM, text='local switch')
        with patch.object(life, 'iter_events', side_effect=AssertionError('legacy scan')), \
                patch.object(brain, 'catalog', return_value={}):
            self.assertEqual([x['text'] for x in identity.recent_shifts()], ['global identity'])
            self.assertEqual([x['text'] for x in panel.brain_catalog()['switches']], ['global switch'])
        ledger = authored_notes.AuthoredNoteLedger(self.tmp)
        row = ledger.write('quoted {work}', chat_id=ROOM, work_ref='task:test', audience='chat:' + ROOM)
        ledger.close(row['id'], reason='done')
        projected = ledger.states_from(iter(ledger.events()))
        self.assertEqual(ledger.states(), projected)
        self.assertEqual(projected[row['id']], dict(ledger.get(row['id']), audience='chat:' + ROOM,
                        work_ref='task:test', text='quoted {work}', status='closed', closed_reason='done'))

    def test_incremental_publication_and_claim_retraction(self):
        a, b = self._msg(1, 'one'), self._msg(2, 'two')
        people.write('aster', 'Aster', {})
        store = self._open()
        draft = life.group_compact_prepare(ROOM, 1, 2)
        result = life.group_compact_write(ROOM, draft['snapshot'], 'Two lines.')
        self.assertTrue(result['ok'], result)
        fold, = formation.pending_compacts()
        self.assertEqual(fold['id'], result['compact_id'])
        person = self._claim('person', [a['id']], 'personal', visibility='private')
        self_id = self._claim('self', [fold['id']], 'my memory')
        # One leaf through two paths must not become automatic evidence.
        self._claim('self', [fold['id'], a['id']], 'overlap')
        self.assertEqual([c['id'] for c in identity._fresh_self_claims()], [self_id])
        self.assertFalse(people.compact_profile('aster', trusted_only=True, include_private=False))
        card = people.compact_profile('aster', trusted_only=True)
        self.assertIn(person, card)
        self.assertIn(proof.claim_prompt_label(proof.CLAIM_SUPPORTED_INFERRED_KIND), card)
        self.assertEqual(formation.status()['claims'], 3)
        self._edit(1, 'obsolete')
        self.assertEqual(identity._fresh_self_claims(), [])
        self.assertFalse(people.compact_profile('aster', trusted_only=True))
        self.assertFalse(formation.pending_compacts())
        store.check()

    def test_claim_replacement_and_archival_evidence(self):
        people.write('aster', 'Aster', {})
        a = self._msg(1, 'one')
        self._compact([a])
        cid = self._claim('self', [a['id']])
        direct = life.append_event('owner_clarification', chat_id='42', direction='in', source='telegram',
                                  source_id='53', text='authenticated',
                                  meta=dict(authenticated_owner=True, principal_id='42'))
        person = self._claim('person', [direct['id']], 'direct proof')
        expected = people._trusted_claim_facts('aster')
        self.assertEqual(expected[0]['source_type'], proof.CLAIM_SUPPORTED_OBSERVED_KIND)
        self._open()
        self.assertEqual(people._trusted_claim_facts('aster'), expected)
        self.assertEqual(identity._fresh_self_claims()[0]['id'], cid)
        path = life.CLAIMS_DIR / (person + '.md')
        path.write_text(path.read_text(encoding='utf8').replace('direct proof', 'altered'), encoding='utf8')
        self.assertFalse(people.compact_profile('aster', trusted_only=True))
        self._claim('self', [a['id']], confidence='uncertain')
        self.assertFalse(identity._fresh_self_claims())
        self._claim('self', [a['id']])
        self.assertEqual(identity._fresh_self_claims()[0]['id'], cid)
        self._delete(1)
        self.assertFalse(identity._fresh_self_claims())

    def test_checkpoint_survives_rebuild_failure_retry_and_legacy_export(self):
        old = self._compact([self._msg(1, 'old')])
        current = self._compact([self._msg(2, 'new')])
        formation._atomic(formation.STATE_PATH, dict(schema=1, processed_compacts=[old['id']]))
        life.STATE_DIR.mkdir(parents=True, exist_ok=True)
        digest = dict(kind='run_digest', id='run-digest-123', events=[dict(id='dig-1', text='receipt')])
        (life.STATE_DIR / 'formation_runs.json').write_text(json.dumps({'frontier': [digest]}))
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), patch.object(formation, 'state', side_effect=AssertionError('full cursor')):
                self.assertEqual([m['id'] for m in formation.pending_compacts()], [current['id'], digest['id']])
                with patch.object(formation, '_ask', return_value={}):
                    self.assertFalse(formation.run('light')['ok'])
                self.assertEqual(formation.status()['pending'], 2)
                with patch.object(formation, '_ask', side_effect=[{'claims': []}, {'stop_now': True}, {'verdicts': []}]):
                    out = formation.run('light')
                self.assertTrue(out['ok'])
                self.assertEqual(formation.status()['pending'], 0)
                self.assertEqual(formation.status()['runs'], 2)
                self.assertEqual(formation.status()['patches'], 1)
        runtime.Store.rebuild(ROOM)
        with runtime.Store() as store, runtime.activate(store):
            self.assertFalse(formation.pending_compacts())
            self.assertEqual(formation.status()['last_run']['id'], out['run']['id'])
            forks_proof.export_formation(store)
        self.assertEqual(set(formation.state()['processed_compacts']), {old['id'], current['id'], digest['id']})

    def test_model_race_never_writes_a_superseded_claim(self):
        a = self._msg(1, 'before')
        self._compact([a])
        self._open()
        def ask(system, *args, **kwargs):
            if system == formation._system("harvest"):
                return {'claims': [dict(subject='Aster', text='old', kind='self', evidence_ids=[a['id']])]}
            if system == formation._system("attack"):
                self._edit(1, 'after')
            return {'stop_now': True}
        with patch.object(formation, '_ask', ask), self.assertRaisesRegex(RuntimeError, 'superseded'):
            formation.run('light')
        self.assertFalse(life.CLAIMS_DIR.exists())

    def test_automatic_proof_excludes_deletes_credentials_and_their_parents(self):
        token = 'sk-' + 'q' * 28
        bad = self._msg(1, token)
        ordinary = self._msg(2, 'ordinary')
        mixed = self._compact([bad, ordinary])
        clean = self._compact([self._msg(3, 'separate')])
        deleted = self._delete(4, ts=4.0)
        tomb = self._compact([deleted])
        parent = life._write_compact(ROOM, {'summary': 'parent'}, tier=2, depth=2,
            continued=False, source_events=[], source_compacts=[mixed['id'], tomb['id']],
            event_count=3, first_ts=bad['ts'], last_ts=deleted['ts'])
        self._claim('self', [bad['id']], 'bad event')
        self._claim('self', [deleted['id']], 'deleted event')
        self._claim('self', [parent['id']], 'unsafe ancestor')
        self._claim('self', [ordinary['id']], token)
        ok = self._claim('self', [ordinary['id']], 'clean event')
        store = self._open()
        self.assertEqual(formation.pending_compacts(), [clean])
        self.assertEqual(formation.status()['excluded'], dict(folds=1, digests=0))
        self.assertEqual([m['id'] for m in identity._fresh_self_claims()], [ok])
        for meta in (mixed, tomb, parent):
            with self.assertRaises(RuntimeError):
                formation._source_bundle([meta])
            with self.assertRaises(RuntimeError):
                list(forks_proof.source_events(store, meta['id']))
        with patch.object(formation, '_ask', return_value={'claims': [], 'stop_now': True}) as ask:
            result = formation.run('light')
        self.assertEqual(result['run']['source_ids'], [clean['id']])
        self.assertEqual(ask.call_count, 3)
        for call in ask.call_args_list:
            self.assertIn('separate', call.args[1])
            self.assertNotIn(token, call.args[1])
            self.assertNotIn(deleted['id'], call.args[1])
        self.assertFalse(formation.pending_compacts())
        self.assertEqual(formation.state()['processed_compacts'], [clean['id']])

    def test_new_fold_with_credential_in_actor_is_not_automatic(self):
        life.record_message(ROOM, 'ordinary', actor='sk-' + 'q'*28, direction='in',
                            source_id='1', ts=1.0, dedupe_key='actor')
        self._msg(2, 'second')
        self._open()
        draft = life.group_compact_prepare(ROOM, 1, 2)
        result = life.group_compact_write(ROOM, draft['snapshot'], 'Two lines.')
        self.assertTrue(result['ok'], result)
        self.assertFalse(formation.pending_compacts())
        self._claim('self', [result['compact_id']])
        self.assertFalse(identity._fresh_self_claims())

    def test_digest_floor_and_replacement_before_next_dispatch(self):
        import runs_nightly
        def publish(text):
            path = life.STATE_DIR / 'formation_runs.json'
            rows = [dict(observed=dict(goal=goal, task_id=task))
                    for task, goal in [('unsafe', 'sk-' + 'x'*28), ('clean', text)]]
            self.assertEqual(runs_nightly.publish_for_formation(rows, path=path), 2)
        publish('first receipt')
        self._open()
        self.assertEqual([m['id'] for m in formation.pending_compacts()], ['run-digest-clean'])
        self.assertEqual(formation.status()['excluded'], dict(folds=0, digests=1))
        def chat(*args, **kw):
            self.assertIn('first receipt', kw['messages'][0]['content'])
            self.assertNotIn('unsafe', kw['messages'][0]['content'])
            publish('different receipt')
            return SimpleNamespace(text='{"claims":[]}')
        with patch.object(formation.llm, 'configured', return_value=True), \
                patch.object(formation.llm, 'chat', side_effect=chat) as calls, \
                self.assertRaisesRegex(RuntimeError, 'superseded'):
            formation.run('light')
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(formation.state()['processed_compacts'])
        self.assertIn('different receipt', formation._source_bundle(formation.pending_compacts())[0])

    def test_source_invalidated_during_harvest_cannot_reach_next_prompt_or_retry(self):
        self._compact([self._msg(1, 'before')])
        self._open()
        def chat(*args, **kw):
            self._edit(1, 'after')
            return SimpleNamespace(text='{}', stop_reason='max_tokens')
        with patch.object(formation.llm, 'configured', return_value=True), \
                patch.object(formation.llm, 'chat', side_effect=chat) as calls, \
                self.assertRaisesRegex(RuntimeError, 'superseded'):
            formation.run('light')
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(formation.state()['last_run'])

    def test_stale_report_cannot_advance_checkpoint(self):
        self._compact([self._msg(1, 'before')])
        self._open()
        def probe(*args):
            self._edit(1, 'after')
            return []
        with patch.object(formation, '_ask', return_value={'claims': [], 'stop_now': True}), \
                patch.object(formation, '_recall_probe', side_effect=probe), \
                self.assertRaisesRegex(RuntimeError, 'superseded'):
            formation.run('light')
        self.assertFalse(formation.state()['processed_compacts'])
        self.assertFalse(formation.state()['last_run'])

    def test_restored_floor_cannot_promote_degraded_fold(self):
        row = self._msg(1, 'before')
        meta = life._write_compact(ROOM, {'summary': 'degraded', 'degraded': True}, tier=1,
            depth=1, continued=False, source_events=[row['id']], source_compacts=[],
            event_count=1, first_ts=row['ts'], last_ts=row['ts'])
        self._claim('self', [meta['id']])
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                self.assertFalse(formation.pending_compacts())
                self.assertFalse(identity._fresh_self_claims())
            store.db.execute("UPDATE control SET status='loading'")
            store.db.execute('UPDATE proof_fold SET automatic=1 WHERE id=?', (meta['id'],))
            store._ready()
        with self.assertRaisesRegex(RuntimeError, 'formation proof'), runtime.Store():
            self.fail('corrupt eligibility admitted')

    def test_restored_liveness_cannot_resurrect_edited_fold(self):
        meta = self._compact([self._msg(1, 'old')])
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                self._edit(1, 'new')
            store.db.execute("UPDATE control SET status='loading'")
            # The visibility trigger mirrors this corruption to proof_fold.
            store.db.execute('UPDATE fold SET presentable=1 WHERE id=?', (meta['id'],))
            store._ready()
        with self.assertRaisesRegex(RuntimeError, 'formation proof'), runtime.Store():
            self.fail('stale presentable bit admitted')

    def test_invalidated_store_will_not_yield_even_a_prepared_iterator(self):
        meta = self._compact([self._msg(1, 'before')])
        store = self._open()
        with store.lock:
            prepared = forks_proof.source_events(store, meta['id'])
            store.invalidate()
            with self.assertRaisesRegex(RuntimeError, 'stale'):
                next(prepared)

    def test_point_person_claim_follows_visibility_and_retirement(self):
        first = self._msg(1, 'before')
        fold = self._compact([first])
        cid = self._claim('person', [fold['id']], 'remembered', visibility='private')
        store = self._open()
        get = forks_proof.person_claim
        self.assertIsNone(get(store, cid, include_private=False))
        meta = get(store, cid)
        self.assertEqual(meta['_statement'], 'remembered')
        self.assertEqual(meta['_automatic_kind'], proof.CLAIM_SUPPORTED_INFERRED_KIND)
        self._edit(1, 'after')
        self.assertIsNone(get(store, cid))
        self.assertEqual(self._claim('person', [fold['id']], 'remembered'), cid)
        self.assertIsNone(get(store, cid))

    def test_sampling_does_not_consume_the_unseen_next_source(self):
        first = self._compact([self._msg(i, 'x'*4000) for i in range(1, 19)])
        later = self._compact([self._msg(19, 'next')])
        self._open()
        with patch.object(formation, 'pending_compacts', return_value=[first, later]), \
                patch.object(formation, '_ask', return_value={'claims': [], 'stop_now': True}):
            out = formation.run('light')
        self.assertTrue(out['ok'])
        self.assertEqual(out['run']['source_ids'], [first['id']])
        self.assertTrue(formation.status()['last_run']['source_cut']['truncated'])
        self.assertEqual(formation.pending_compacts(), [later])

    def test_unavailable_harvest_chunk_keeps_the_whole_batch_pending(self):
        fold = self._compact([self._msg(i, 'a' * 4000) for i in range(1, 6)])
        self._open()
        with patch.object(formation, '_ask', side_effect=[{'claims': []}, {},
                                                         {'stop_now': True}, {'verdicts': []}]) as ask:
            result = formation.run('light')
        self.assertFalse(result['ok'])
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(formation.status()['last_run']['stop_reason'], 'model_unavailable')
        self.assertEqual(formation.pending_compacts(), [fold])
        self.assertEqual(formation.status()['patches'], 0)

    def test_fresh_order_and_bound_under_many_eligible_claims(self):
        row = self._msg(1, 'basis')
        first = self._compact([row])
        second = self._msg(2, 'other')
        refs = [first['id'], second['id']]
        cid = self._claim('self', refs, 'mixed')
        for i in range(45):
            self._claim('self', [row['id']], f'topic {i}')
        expected = identity._fresh_self_claims()
        self.assertEqual(len(expected), 8)
        store = self._open()
        with patch.object(forks_proof, '_leaf_ids', side_effect=AssertionError('full branch')):
            self.assertEqual(self._claim('self', refs, 'mixed'), cid)
            with patch.object(proof, 'claim_source', wraps=proof.claim_source) as reads:
                self.assertEqual(identity._fresh_self_claims(), expected)
                self.assertEqual(reads.call_count, 8)
        self._edit(2, 'no longer proof')
        self.assertIsNone(store.db.execute('SELECT 1 FROM proof_claim WHERE id=?', (cid,)).fetchone())

    def test_bounded_harvest_and_dossier_search(self):
        rows = [self._msg(i, 'z'*4000) for i in range(1, 71)]
        self._compact(rows)
        for i in range(1, 65):
            self._compact([self._msg(i, 'unrelated', chat=OTHER)], chat=OTHER)
        store = self._open()
        with patch.object(formation, '_pending_run_digests', return_value=[]):
            steps = []
            store.db.set_progress_handler(lambda: steps.append(1), 1)
            try:
                self.assertEqual(len(formation.pending_compacts(2)), 2)
            finally:
                store.db.set_progress_handler(None, 0)
            self.assertLess(len(steps), 250)
        head = next(m for m in formation.pending_compacts(100) if m['chat_id'] == ROOM)
        cut = {}
        with patch.object(proof, 'event_row_indexable', wraps=proof.event_row_indexable) as check:
            text, allowed = formation._source_bundle([head], receipt=cut)
        self.assertLess(check.call_count, 17)
        self.assertTrue(cut['truncated'])
        self.assertEqual({json.loads(x)['id'] for x in text.split('\n\n')[1:]}, allowed)
        self.assertNotIn(cut['first_omitted'], allowed)
        people.write('aster', 'Aster', {people.FACTS: '- changedmoment'})
        self.assertTrue(memory_index.search('changedmoment'))
        people.write('aster', 'Aster', {people.FACTS: '- othermoment'})
        self.assertFalse(memory_index.search('changedmoment'))
        self.assertTrue(memory_index.search('othermoment'))
