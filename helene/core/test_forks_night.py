"""Hermetic night readers, with the evaluator/voice always mocked."""
from hashlib import sha256
import json
import os
from pathlib import Path
import time
from unittest.mock import Mock, patch

import archive_repair
import forks_archive
import forks_night
import forks_runtime as runtime
import group_context as archive
import memory_index
import memory_life as life
import night_memory as night
import people
import rooms
from test_coverage_vs_current import Base, ROOM, OTHER


class Night(Base):
    def tearDown(self):
        # Release the SQL lease before Base removes the tree on Windows.
        try:
            self.doCleanups()
        finally:
            super().tearDown()

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(life, '_FOLD_OFFERS', life.MEM_DIR / '.state/fold_offers.json'))
        self.enterContext(patch.multiple(archive, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))
        self.enterContext(patch.object(people, 'PEOPLE_DIR', life.MEM_DIR/'people'))
        self.enterContext(patch.multiple(memory_index, BASE=self.tmp, MEM_DIR=life.MEM_DIR))
        self.enterContext(patch.object(rooms, 'ROOMS_DIR', life.MEM_DIR/'rooms'))
        self.enterContext(patch.multiple(night, GNOME_VERDICTS_PATH=self.tmp/'verdicts.jsonl',
                                         RECEIPTS_PATH=self.tmp/'receipts.jsonl'))
        self.model = self.enterContext(patch.object(night, '_llm')).return_value
        self.model.configured.return_value = True
        self.model.chat.return_value = Mock(text='{}')

    def activate(self):
        store = self.enterContext(runtime.Store())
        store.import_room(ROOM)
        self.enterContext(runtime.activate(store))
        return store

    def test_edition_audits_use_frame_not_ui_and_keep_exact_prose_and_verdicts(self):
        import frame_language
        import interface_language
        import formation
        import consolidate
        payload = 'Écho / 档案 / {id}'
        person = 'Aster'
        people.write('aster', person, {people.FACTS: f'- {payload}\n- statement'})
        row = self._msg(1, person + ' says ' + payload)
        compact = self._compact([row], summary=payload)
        self.activate()
        settings = self.tmp / 'config.json'
        self.enterContext(patch.dict(os.environ, HELENE_CONFIG=str(settings)))
        verdict = dict(subject='aster', verdict='confirmed', against=payload)
        self.model.chat.return_value = Mock(text=json.dumps(dict(verdicts=[verdict])))
        for language, marker in [('ru', 'Перед сном'), ('en', 'Before sleep'),
                                 ('fr', 'Avant de dormir'), ('zh', '睡前')]:
            with self.subTest(language=language):
                ui = 'en' if language == 'ru' else 'ru'
                settings.write_text(json.dumps(dict(lang=ui, agent=dict(frame_language=language))), 'utf8')
                self.assertEqual(interface_language.language(), ui)
                self.assertEqual(consolidate.run(), frame_language.text('night.incremental'))
                text, allowed = formation._source_bundle([compact])
                self.assertEqual(allowed, {row['id']})
                self.assertTrue(text.startswith(frame_language.text('owned.formation.5eba986f948c')))
                self.assertEqual(json.loads(text.split('\n\n')[1])['text'], row['text'])
                night.gnome_compact_audit(language)
                call = self.model.chat.call_args.kwargs
                self.assertIn(frame_language.text('night.audit'), call['system'])
                self.assertIn(payload, call['messages'][0]['content'])
                self.assertNotIn(row['text'], call['messages'][0]['content'])
                night.gnome_contradiction_audit(language)
                self.assertIn(night._CONFLICTS, self.model.chat.call_args.kwargs['system'])
                result = night.verify_pass([dict(kind='person', slug='aster', age_days=42)])
                self.assertEqual(result['confirmed'], 1)
                self.assertEqual(people.last_verified('aster')[1], payload)
                call = self.model.chat.call_args.kwargs
                self.assertTrue(call['system'].startswith(marker))
                self.assertIn(night._VERIFY, call['system'])
                self.assertIn(payload, call['messages'][0]['content'])
                self.assertIn(payload, night.night_report('day', {}, {}, result, [payload]))

    def forbid_walk(self):
        sentinels = []
        # Other tests can leave the cancellation observer running in this
        # process. Never intercept its control directory. Guard every traversal
        # of our fixture (on ANY thread) and every traversal on the night thread.
        import threading
        owner = threading.get_ident()
        def guard(method):
            blocked = Mock(side_effect=AssertionError(method.__name__))
            sentinels.append(blocked)
            def checked(path, *args, **kwargs):
                if threading.get_ident() == owner or path.is_relative_to(self.tmp):
                    blocked(path, *args, **kwargs)
                return method(path, *args, **kwargs)
            return checked
        for method in (Path.glob, Path.iterdir):
            self.enterContext(patch.object(Path, method.__name__, guard(method)))
        for obj, name in [(life, 'iter_events'), (life, '_load_state'), (life, 'compact_text'),
                          (life, '_event_paths'), (life.memory_provenance, 'claim_evidence_index')]:
            sentinels.append(self.enterContext(patch.object(obj, name, side_effect=AssertionError(name))))
        for fn in sentinels:
            self.addCleanup(fn.assert_not_called)

    def test_audit_recent_only_and_current_after_edit(self):
        stale = self._compact([self._msg(1, 'private raw')], summary='withdrawn')
        rows = [self._msg(n, 'private raw') for n in range(2, 65)]
        self._compact(rows, summary='kept recap')  # valid header longer than 2k
        store = self.activate()
        self._edit(1, 'replacement')
        self._msg(1, 'new room', chat=OTHER)
        self.forbid_walk()
        self.assertEqual(night.known_places(), sorted([ROOM, OTHER]))
        self.assertEqual(night.last_activity_ts(ROOM), 10000)
        self.assertEqual(night.last_activity_ts(OTHER), 1)
        self.assertEqual(night.recent_compacts(time.time()+60), [])
        self.assertEqual(len(night.gnome_compact_audit('2026-12-26')), 1)
        self.assertEqual(night.gnome_compact_audit('2026-12-26'), [])
        prompt = self.model.chat.call_args.kwargs['messages'][0]['content']
        self.assertIn('kept recap', prompt)
        self.assertIn(rows[0]['id'], prompt)
        for forbidden in ['private raw', stale['id'], 'withdrawn']:
            self.assertNotIn(forbidden, prompt)
        self.assertEqual([row['source_id'] for row in forks_night.recent(store, 2, ROOM)],
                         ['64', '1:edit:1'])

    def test_per_chat_window_and_new_authored_fold(self):
        metas = [self._compact([self._msg(n, str(n))]) for n in range(1, 14)]
        other = self._compact([self._msg(1, 'other', chat=OTHER)], chat=OTHER)
        self._msg(14, 'pending')
        self.activate()
        selected = life.group_compact_prepare(ROOM, 14, 14)
        result = life.group_compact_write(ROOM, selected['snapshot'], 'published after import')
        self.assertTrue(result['ok'], result)
        self.forbid_walk()
        ids = sorted([m['id'] for m in metas] + [result['compact_id']])[-8:]
        self.assertCountEqual([m['id'] for m in night.recent_compacts(0)], ids + [other['id']])
        self.assertEqual(len(night.recent_compacts(0, limit=2)), 2)

    def test_audit_follows_recap_version_not_id_or_visible_prefix(self):
        prefix = 'a' * 8000
        meta = self._compact([self._msg(1, 'private')], summary=prefix + 'old')
        cid = meta['id']
        store = self.activate()
        self.forbid_walk()
        day = '2026-12-26'
        def rewrite(*args, **kwargs):
            self.assertEqual(store.lock.depth, 0)
            self.assertTrue(life.rewrite_compact_text(cid, prefix + 'new', chat_id=ROOM)['ok'])
            return {'verdict': 'meaning_loss', 'detail': 'obsolete'}
        with patch.object(night, '_gnome_ask', side_effect=rewrite):
            self.assertEqual(night.gnome_compact_audit(day), [])
        self.assertEqual(night._read_jsonl(night.GNOME_VERDICTS_PATH), [])
        self.assertEqual([row['status'] for row in night.receipts(day)], ['skipped'])
        for recap in (prefix + 'new', 'second rewrite'):
            if recap == 'second rewrite':
                self.assertTrue(life.rewrite_compact_text(cid, recap, chat_id=ROOM)['ok'])
            version = sha256(recap.encode()).hexdigest()
            result, = night.gnome_compact_audit(day)
            self.assertEqual((result['compact_id'], result['version']), (cid, version))
            self.assertEqual(night.gnome_compact_audit(day), [])
            row = night._read_jsonl(night.GNOME_VERDICTS_PATH)[-1]
            self.assertEqual((row['subject'], row['version']), (cid, version))
        self.assertEqual(self.model.chat.call_count, 2)

    def test_audit_drops_reply_when_an_unquoted_source_retires(self):
        self._compact([self._msg(n, 'message') for n in range(1, 122)])
        self.activate()
        self.forbid_walk()
        def retire(*args, **kwargs):
            self._edit(121, 'changed after prompt')
            return {'verdict': 'ok'}
        with patch.object(night, '_gnome_ask', side_effect=retire) as ask:
            self.assertEqual(night.gnome_compact_audit(), [])
            ask.assert_called_once()
        self.assertEqual(night._read_jsonl(night.GNOME_VERDICTS_PATH), [])
        self.assertEqual([row['status'] for row in night.receipts()], ['skipped'])

    def test_voice_verdict_cannot_modify_a_newer_dossier(self):
        people.write('anna', 'Anna', {people.ALIASES_KEY: 'Anya',
                                     people.FACTS: '- lives in Berlin', people.NOW: 'before'})
        self._msg(1, 'Anya mentioned')
        store = self.activate()
        self.forbid_walk()
        candidates = [dict(kind='person', slug='anna')]
        for verdict in ('confirmed', 'unverifiable', 'refuted'):
            with self.subTest(verdict=verdict):
                people.set_prose('anna', 'Anna', now='before')
                def answer(*args, **kwargs):
                    self.assertEqual(store.lock.depth, 0)
                    prompt = kwargs['messages'][0]['content']
                    for value in ('before', 'lives in Berlin', 'Anya mentioned'):
                        self.assertIn(value, prompt)
                    people.set_prose('anna', 'Anna', now='edited')
                    return Mock(text=json.dumps({'verdicts': [dict(subject='anna', verdict=verdict,
                                against='obsolete', old_fragments=['lives in Berlin'])]}))
                self.model.chat.side_effect = answer
                with self.assertRaisesRegex(RuntimeError, 'dossier changed'):
                    night.verify_pass(candidates)
                self.assertEqual(people.read('anna'), ('Anna', {people.ALIASES_KEY: 'Anya',
                                 people.FACTS: '- lives in Berlin', people.NOW: 'edited'}))
        self.model.chat.side_effect = None
        self.model.chat.return_value = Mock(text=json.dumps({'verdicts': [dict(
            subject='anna', verdict='confirmed', against='current')]}))
        self.assertEqual(night.verify_pass(candidates)['confirmed'], 1)
        self.assertEqual(people.last_verified('anna')[1], 'current')

    def test_night_rechecks_a_claim_whose_source_is_not_a_name_match(self):
        import formation
        row = self._msg(1, 'source without the person name')
        self.activate()
        refs = [row['id']]
        candidate = formation._clean_claim(dict(subject='Aster', text='depends on a claim',
            confidence='observed', kind='person', evidence_ids=refs), set(refs))
        cid, _ = formation._write_claim(candidate, dict(status='supported', evidence_ids=refs), life._id('rr'))
        people.write('aster', 'Aster', {people.FACTS: '- independent one\n- independent two'})
        people.append_fact('aster', 'Aster', candidate['text'], source_ref=cid + '|observed')
        before = people.read_text('aster')
        selected = [dict(kind='person', slug='aster')]
        def answer(*args, **kwargs):
            prompt = kwargs['messages'][0]['content']
            self.assertIn(candidate['text'], prompt)
            self.assertNotIn(row['text'], prompt)
            self._delete(1)
            return Mock(text=json.dumps(dict(verdicts=[dict(subject='aster', verdict='confirmed')])))
        self.model.chat.side_effect = answer
        with self.assertRaisesRegex(RuntimeError, 'claim changed'):
            night.verify_pass(selected)
        self.assertEqual(people.read_text('aster'), before)
        self.model.chat.side_effect = None
        self.model.chat.reset_mock()
        night.gnome_contradiction_audit()
        night.verify_pass(selected)
        self.assertEqual(self.model.chat.call_count, 2)
        for call in self.model.chat.call_args_list:
            prompt = call.kwargs['messages'][0]['content']
            self.assertIn('independent one', prompt)
            self.assertNotIn(candidate['text'], prompt)
            self.assertNotIn(cid, prompt)

    def test_external_dossier_edit_or_deletion_rejects_entire_voice_batch(self):
        people.write('anna', 'Anna', {people.NOW: 'before'})
        path = people.path_for('anna')
        before = path.read_bytes()
        self.activate()
        self.forbid_walk()
        for delete in (False, True):
            with self.subTest(delete=delete):
                path.write_bytes(before)
                def answer(*args, **kwargs):
                    if delete:
                        path.unlink()
                    else:
                        stamp = path.stat()
                        path.write_bytes(before.replace(b'before', b'edited'))
                        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                    return Mock(text=json.dumps({'verdicts': [
                        dict(subject='room:' + ROOM, verdict='confirmed'),
                        dict(subject='anna', verdict='confirmed')]}))
                self.model.chat.side_effect = answer
                with self.assertRaisesRegex(RuntimeError, 'dossier changed'):
                    night.verify_pass([dict(kind='room', place=ROOM), dict(kind='person', slug='anna')])
                self.assertFalse(rooms.profile_path(ROOM).exists())
                if delete:
                    self.assertFalse(path.exists())
                else:
                    self.assertEqual(path.read_bytes(), before.replace(b'before', b'edited'))

    def test_old_event_or_reply_to_an_obsolete_prompt_never_authorizes_writes(self):
        people.write('anna', 'Anna', {})
        self._msg(1, 'Anna old')
        self._msg(2, 'Anna second')
        self._msg(3, 'other topic', chat=OTHER)
        self.activate()
        self._edit(1, 'Anna fresh')
        self.forbid_walk()
        def answer(*args, **kwargs):
            self._delete(2)
            return Mock(text=json.dumps({'verdicts': [{'subject': 'room:' + ROOM,
                                     'verdict': 'confirmed', 'against': 'obsolete'}]}))
        self.model.chat.side_effect = answer
        with patch.object(rooms, 'profile_read', return_value={'header': {}}), \
                patch.object(rooms, 'profile_update') as apply:
            with self.assertRaisesRegex(RuntimeError, 'superseded'):
                night.verify_pass([dict(kind='room', place=ROOM), dict(kind='person', slug='anna')])
            apply.assert_not_called()
        prompt = self.model.chat.call_args.kwargs['messages'][0]['content']
        self.assertEqual(prompt.count('Anna fresh'), 2)
        self.assertNotIn('Anna old', prompt)
        self.assertNotIn('other topic', prompt)

    def test_unjoined_revision_blocks_only_its_peer(self):
        self._compact([self._msg(1, 'before')])
        self._compact([self._msg(1, 'still current', chat=OTHER)], chat=OTHER, summary='safe')
        self._msg(2, 'idle', chat=OTHER)
        store = self.activate()
        archive.observe_message(peer_id=ROOM, message_id=1, topic_id=None, timestamp=1,
                                sender_id=42, sender_name='Николай', reply_to_message_id=None,
                                text='after', origin='live', edited_at=time.time(), revision_order=3)
        with self.assertRaisesRegex(RuntimeError, 'pending archive revision'):
            forks_night.recent(store, 6, ROOM)
        self.assertIn('still current', forks_night.recent(store, 6, OTHER)[0]['text'])
        self.assertEqual(len(night.gnome_compact_audit()), 1)
        self.assertIn('safe', self.model.chat.call_args.kwargs['messages'][0]['content'])
        with patch.object(night, '_read_jsonl', wraps=night._read_jsonl) as reads:
            self.assertEqual([r['place'] for r in night.freshness_candidates()], [OTHER])
            reads.assert_called_once_with(night.GNOME_VERDICTS_PATH)
        self.assertEqual([r['step'] for r in night.receipts() if r['status']=='skipped'],
                         ['compact_audit', 'freshness'])
        with forks_archive.cut_guard(store, ROOM):
            self.assertIn('after', forks_night.recent(store, 6, ROOM)[0]['text'])

    def test_scheduled_sleep_after_edit_reads_current_cut_without_legacy_work(self):
        import computer_inventory
        import identity
        import memory_catalog
        import runs_nightly
        import runs_prune
        import sleep
        self._msg(1, 'old')
        self.activate()
        self._edit(1, 'fresh')
        self.model.chat.return_value = Mock(text=json.dumps({'verdicts': [
            dict(subject='room:' + ROOM, verdict='confirmed', against='fresh')]}))
        for module, name, result in (
            (sleep, '_journal', None), (sleep, 'svs_dossier_pass', (0, 0)),
            (sleep, 'crystallisation_pass', None), (sleep, 'sweep_inbox', 0),
            (sleep.appetite, 'background_hold', None), (sleep.appetite, 'promise_line', ''),
            (sleep.appetite, 'sleep_depth', 'light'), (sleep.appetite, 'usage_delta', None),
            (sleep.turns, 'day_line', ''), (sleep.rails, 'sync_md', None),
            (sleep.formation, 'run', {}), (identity, 'night_pass', 'ok'),
            (computer_inventory, 'refresh', {}), (runs_nightly, 'night_pass', {}),
            (runs_prune, 'prune', {}), (runs_prune, 'report_line', ''),
        ):
            self.enterContext(patch.object(module, name, return_value=result))
        self.enterContext(patch.object(sleep, 'STATE_PATH', self.tmp/'sleep.json'))
        self.forbid_walk()
        with patch.object(memory_catalog, 'rebuild') as rebuild:
            self.assertIn('Forks', sleep.run_scheduled())
            self.assertIn('Forks', sleep.run_scheduled())
            rebuild.assert_not_called()
        self.model.chat.assert_called_once()
        prompt = self.model.chat.call_args.kwargs['messages'][0]['content']
        self.assertIn('fresh', prompt)
        self.assertNotIn('old', prompt)
        self.assertIn('fresh', rooms.profile_read(ROOM)['header']['last_verified'])
        self.assertEqual([r['status'] for r in night.receipts()], ['ok']*4 + ['skipped']*4)

    def test_no_delayed_legacy_index_build_or_journal_inventory(self):
        import consolidate
        import heartbeat
        import memory_index
        self.activate()
        self.forbid_walk()
        with patch.object(memory_index, 'build') as build, \
                patch.object(memory_index, 'rebuild_index_hooks') as hooks, \
                patch.object(memory_index, '_fulltext_candidates') as search:
            self.assertIn('Forks', consolidate.run())
            self.assertEqual(heartbeat._automatic_memory_context(0), '')
            self.assertEqual(heartbeat._automatic_memory_context(12), '')
            for fn in (build, hooks, search):
                fn.assert_not_called()

    def test_topic_uses_root_profile_and_detects_external_profile_change(self):
        topic = ROOM + '__topic__311'
        self._msg(1, 'root')
        self._msg(2, 'topic line', chat=topic)
        self._msg(3, 'DM', chat='1234')
        rooms.profile_update(ROOM, mode='normal')
        self.activate()
        self.forbid_walk()
        candidates = night.freshness_candidates()
        self.assertEqual([row['place'] for row in candidates], [ROOM])
        self.assertEqual(candidates[0]['feed'], topic)
        def answer(*args, **kwargs):
            rooms.profile_update(ROOM, mode='changed')
            return Mock(text=json.dumps({'verdicts': [dict(subject='room:' + ROOM,
                                                          verdict='confirmed')]}))
        self.model.chat.side_effect = answer
        with self.assertRaisesRegex(RuntimeError, 'room profile changed'):
            night.verify_pass(candidates)
        prompt = self.model.chat.call_args.kwargs['messages'][0]['content']
        self.assertIn('topic line', prompt)
        self.assertNotIn('DM', prompt)
        self.assertFalse(rooms.profile_path(topic).exists())
        self.assertFalse(rooms.profile_read(ROOM)['header'].get('last_verified'))

    def test_audit_and_verify_exclude_credentials_and_deletions(self):
        fake_key = 'sk-' + 'x'*23
        self._compact([self._msg(1, 'secret ' + fake_key)], summary='secret ' + fake_key)
        self._msg(2, 'withdrawn')
        self._msg(3, 'ordinary')
        store = self.activate()
        self._delete(2)
        self.forbid_walk()
        self.assertEqual(night.gnome_compact_audit(), [])
        self.model.chat.assert_not_called()
        for scope in (ROOM, None):
            self.assertEqual([row['source_id'] for row in forks_night.recent(store, 6, scope)], ['3'])
