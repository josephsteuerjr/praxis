"""Synthetic sources only. Exercise the edition's dispatch, SQL indexes and return to files."""
from contextlib import contextmanager, ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

import agent
import archive_repair
import forks_documents
import forks_freshness as freshness
import forks_runtime as runtime
import frame_epoch
import frame_language
import group_context as archive
import memory_catalog
import memory_fts as fts
import memory_index as index
import memory_life as life
import run_context
import run_manager
import run_resume
import telegram_routes as routes
from test_coverage_vs_current import Base, ROOM, OTHER


def ref(hit):
    return dict(address=hit['address'], version=hit['version'])


def navigate(action, *, corpus='places', **kwargs):
    return json.loads(agent.TOOL_IMPL['memory_navigate'](action, corpus=corpus, mode='fts', **kwargs))


class Search(Base):
    def setUp(self):
        super().setUp()
        memory = life.MEM_DIR
        self.args = dict(base=self.tmp, memory_dir=memory, skills_dir=self.tmp / 'soul/skills')
        self.enterContext(patch.multiple(index, BASE=self.tmp, MEM_DIR=memory,
            PEOPLE_DIR=memory / 'people', SKILLS_DIR=self.args['skills_dir']))
        self.enterContext(patch.multiple(archive, BASE=self.tmp, MEM_DIR=memory,
            STATE_DIR=routes.DIR, GROUPS_DIR=memory / 'groups', _KEY_CACHE={}, _MAP_SIGNATURES={}))
        self.enterContext(patch.multiple(frame_epoch, STORE=memory / '.state/epoch', _RECEIPT_CACHE=None))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))
        self.enterContext(patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR='', PRAXIS_KEAT_CAPTURE='off'))
        self.manager = run_manager.RunManager(self.tmp)
        self.enterContext(patch.object(agent, '_RUN_MANAGER', self.manager))
        self.enterContext(patch.object(agent, '_helene_continuity', None, create=True))
        self.enterContext(patch.object(agent.social, 'owner_id', return_value=42))
        self.ctx = agent.ChannelContext(chat_id='42', principal_id=42, owner=True)

    def tearDown(self):
        self.doCleanups()  # close the WAL and release file handles before removing the sandbox
        super().tearDown()

    @contextmanager
    def turn(self, ctx):
        current = run_context.RunContext.create(kind='chat_turn', goal='search fixture',
            principal_id=str(ctx.principal_id), scope=ctx.scope, origin_chat_id=ctx.chat_id,
            delivery_chat_id=ctx.chat_id)
        self.manager.create(current, 'fixture')
        self.manager.transition(current.run_id, 'running')
        token = agent._TURN_CHANNEL.set(ctx)
        try:
            with run_context.bind_run(self.manager.context(current.run_id)):
                yield current.run_id
        finally:
            agent._TURN_CHANNEL.reset(token)

    def record(self, peer, mid, text, *, reply=None, edit=None):
        chat = peer + '__topic__17'
        stamp = 1_700_000_000 + mid + (100 if peer == OTHER else 0)
        order = 1 if edit else None
        original = None if edit else dict(source_id=str(mid), direction='in', line='Николай: ' + text)
        self.assertTrue(archive.observe_message(peer_id=peer, topic_id=17, message_id=mid,
            timestamp=stamp, sender_id=2, sender_name='Николай', reply_to_message_id=reply,
            text=text, origin='live', life_source=original, edited_at=edit, revision_order=order,
            reply_scope='local'))
        sid, direction, line = archive.epoch_life_signature(archive.latest_message(peer, mid))
        event = life.record_message(chat, line, actor='Николай', direction=direction, is_dm=False,
            ts=edit or stamp, source_id=sid, revision_order=order,
            dedupe_key=f'telegram:{chat}:{sid}:{direction}')
        if edit:
            life.note_message_revision(chat, mid, line, actor='Николай', ts=edit)
        return event

    def test_blind_one_word_to_folded_original_and_reply_revalidated_across_places(self):
        for peer in (ROOM, OTHER):
            routes.observe(peer, kind='get_forum_topics_ok', message_id=1)
        seed = self.record(ROOM, 31, 'Вечером репетиция?')
        self._compact([seed], chat=seed['chat_id'], summary='Обсуждали планы.')
        self.record(ROOM, 32, 'Проходил мимо')
        self.record(ROOM, 33, 'Сменили зал', reply=31)
        self.record(OTHER, 31, 'Утром репетиция?')
        self.record(OTHER, 33, 'Другой ответ', reply=31)
        store = self.enterContext(runtime.Store())
        store.import_room('42')  # Neither group belongs to the initial warm cut.
        with runtime.activate(store):
            search = dict(action='search', query='репетиция', limit=1)
            with self.turn(self.ctx):
                first = navigate(**search)
                self.assertTrue(first['ok'], first)
                self.assertTrue(first['coverage']['partial'])
                self.assertEqual(first['next_offset'], 1)
                morning, = first['results']
                page = dict(search, offset=first['next_offset'], link_version=first['link_version'])
                second = navigate(**page)
                self.assertIsNone(second['next_offset'])
                evening, = second['results']
                self.assertIn('Утром', morning['text'])
                self.assertTrue(evening['covered'])
                self.assertEqual(morning['source_id'], evening['source_id'])
                self.assertNotEqual(morning['chat'], evening['chat'])
                original, = navigate('open', **ref(evening))['results']
                self.assertEqual(original['text'], seed['text'])
                reply, = navigate('replies', **ref(original))['results']
                self.assertIn('Сменили зал', reply['text'])
                self.assertEqual((reply['chat'], reply['source_id']), (original['chat'], '33'))
                changed = self.record(ROOM, 33, 'Сменили дату', reply=31, edit=1_700_000_300)
                stale = navigate('open', **ref(reply))
                self.assertFalse(stale['ok'])
                self.assertNotIn('Сменили зал', str(stale))
                current, = navigate('replies', **ref(original))['results']
                self.assertEqual(navigate('open', **ref(current))['results'][0]['text'], changed['text'])
                self.assertEqual(navigate(**page)['reason'], 'places_changed_restart_search')
                self._delete(33, chat=original['chat'], ts=1_700_000_350)
                self.assertFalse(navigate('open', **ref(current))['ok'])
                self.assertNotIn('Сменили дату', str(navigate('replies', **ref(original))))
            group = replace(self.ctx, chat_id=morning['chat'], room_id=OTHER, is_dm=False,
                            origin_message_id=31, telegram_group_source='telegram')
            with self.turn(group):
                local = navigate(**search, corpus='history')
                self.assertTrue(local['ok'], local)
                self.assertEqual([ref(hit) for hit in local['results']], [ref(morning)])
                for request in (search, dict(action='open', **ref(evening)), dict(action='replies', **ref(evening))):
                    refused = navigate(**request)
                    self.assertFalse(refused['ok'])
                    self.assertNotIn('репетиция', str(refused))

    def test_no_legacy_scan_or_delayed_reindex_and_offline_rollback(self):
        path = life.MEM_DIR / 'journal' / '2026-12-26.md'
        path.parent.mkdir(parents=True)
        path.write_text('apricot 全文', encoding='utf8')
        self.assertTrue(fts.request_refresh(memory_dir=life.MEM_DIR))
        store = self.enterContext(runtime.Store())
        store.import_room('42')
        with runtime.activate(store):
            self.assertFalse(fts.refresh_requested(memory_dir=life.MEM_DIR))
            for maintenance in (index.build, index.rebuild_index_hooks, lambda: fts.rebuild(**self.args),
                                lambda: memory_catalog.rebuild(memory_dir=life.MEM_DIR)):
                with self.assertRaises(RuntimeError):
                    maintenance()
            with ExitStack() as stack:
                # The shared worker can have a live cancellation monitor. Do
                # not intercept its control queue while trapping archive scans.
                real_glob = Path.glob
                legacy_glob = Mock(side_effect=AssertionError('glob'))
                def check_glob(directory, pattern, *args, **kwargs):
                    if directory.parts[-3:] == ('memory', '.control', 'run-cancel') and pattern == 'run-*.json':
                        return real_glob(directory, pattern, *args, **kwargs)
                    return legacy_glob(directory, pattern, *args, **kwargs)
                stack.enter_context(patch.object(Path, 'glob', check_glob))
                guards = [stack.enter_context(patch.object(obj, name, side_effect=AssertionError(name)))
                    for obj, name in [(Path, 'rglob'), (fts, 'iter_sources'),
                        (fts, 'request_refresh'), (fts, 'rebuild'), (index, '_all_chunks'),
                        (index, '_vector_candidates'), (agent._threading, 'Timer')]]
                guards.append(legacy_glob)
                control = life.MEM_DIR / '.control/run-cancel'
                self.assertEqual(list(control.glob('run-*.json')), list(real_glob(control, 'run-*.json')))
                stack.enter_context(patch.object(index, '_semantic_rerank', return_value=[]))
                hit, = index.search('apricot')
                self.assertIn(hit['version'], hit['provenance'][0])
                old = path.stat()
                path.write_text('vanilla 全文', encoding='utf8')
                os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
                self.assertFalse(index.search('apricot'))
                agent._reindex(path)
                new, = index.search('vanilla')
                self.assertNotEqual(new['version'], hit['version'])
                self.assertFalse(index.search('vanilla', purpose='automatic'))
                self.assertFalse(fts.search('vanilla', purpose='automatic', **self.args))
                labels = set()
                for lang in frame_language.LANGUAGES:
                    with frame_language.use(lang):
                        coverage = index.search_coverage()
                        labels.add(coverage)
                        self.assertIn(coverage, agent.tool_recall('nothing'))
                        self.assertIn('vanilla 全文', agent.tool_recall('vanilla'))
                self.assertEqual(len(labels), 4)
                path.unlink()
                agent._reindex(path)
                self.assertFalse(index.search('vanilla'))
                for guard in guards:
                    guard.assert_not_called()
        self.assertFalse(fts._db_path(life.MEM_DIR).exists())
        self.assertTrue(fts.refresh_requested(memory_dir=life.MEM_DIR))
        self.assertEqual(index.search_coverage(), '')
        path.write_text('rollbackword', encoding='utf8')
        fts.rebuild(**self.args)
        self.assertIn('rollbackword', fts.search('rollbackword', **self.args)[0]['text'])

    def botapi(self):
        account = '9988'
        ctx = replace(self.ctx, chat_id=ROOM, room_id=ROOM, is_dm=False,
                      origin_message_id=15, telegram_group_source='botapi:' + account)
        profile = life.MEM_DIR / 'rooms' / f'{ROOM}.md'
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_bytes(b'FirstProfile')
        store = self.enterContext(runtime.Store())
        store.import_room(ROOM)
        self.enterContext(runtime.activate(store))
        revisions = dict(blocked=set(), owner_id='42')

        @contextmanager
        def guarded(actual, wake):
            self.assertEqual((actual, wake), (account, ROOM))
            yield revisions

        self.enterContext(patch.object(life, 'botapi_archive_guard', guarded))
        self.enterContext(patch.object(agent, 'BASE', self.tmp))
        return ctx, profile, revisions

    @contextmanager
    def group_input(self, ctx):
        store = runtime.active()
        account = ctx.telegram_group_source.partition(':')[2]
        with life.botapi_archive_guard(account, ctx.chat_id) as revisions:
            cut = life.botapi_store_cut(ctx.chat_id, account, revisions)
        tape = dict(desk=True, chat=ctx.chat_id, botapi_account=account, botapi_store_cut=cut)
        with freshness.bind(ctx):
            freshness.rendered(tape, forks_documents.snapshot(store, ctx.chat_id))
            yield

    def test_stale_group_profile_does_not_dispatch_or_claim_a_provider_request(self):
        ctx, profile, _ = self.botapi()
        with self.turn(ctx) as rid, self.group_input(ctx), patch.object(agent.llm, 'chat') as provider:
            hit, = navigate('search', corpus='profile', query='FirstProfile')['results']
            profile.write_bytes(b'NextProfile')
            self.assertFalse(navigate('open', corpus='profile', **ref(hit))['ok'])
            with self.assertRaises(agent._GroupRefreshPaused):
                agent._terminal_tool_loop(system='test', messages=[dict(role='user', content='original')],
                                          tools=[], max_iters=1)
            provider.assert_not_called()
            self.assertEqual(self.manager.manifest(rid)['status'], 'paused')
            self.assertTrue(any(r['kind'] == 'run_checkpoint' for r in self.manager.iter_events(rid)))
            failed, = [r for r in self.manager.iter_events(rid) if r['kind'] == 'model_failed']
            self.assertIs(failed['group_not_dispatched'], True)

    def test_botapi_saved_model_input_gates_first_delivery_not_existing_transport(self):
        ctx, profile, revisions = self.botapi()
        wire = dict(chat_id=ROOM, text_chars=5, media_count=0)
        for already_started in (False, True):
            with self.turn(ctx) as rid, self.group_input(ctx), patch.object(agent.llm, 'chat',
                    return_value=agent.llm.LLMResponse(text='draft')) as provider:
                agent._model_call('test', [dict(role='user', content='original')], [])
                provider.assert_called_once()
                item, = [r for r in self.manager.iter_events(rid) if r['kind'] == 'model_input']
                saved = run_resume.read_full_json_result(self.manager, rid, item['result'])
                self.assertEqual(saved['forks_frame'], freshness.evidence()['forks_frame'])
                self.assertEqual(saved['forks_frame']['botapi_account'], '9988')
                if already_started:
                    intent = agent.run_delivery_started(rid, **wire)
                revisions['15'] = (1 + int(already_started), 0)
                self.assertTrue(freshness.stale())
            self.assertFalse(freshness.evidence())  # recover from the saved evidence, not the live frame
            if already_started:
                profile.write_bytes(b'\xff')
                self.assertEqual(agent.run_delivery_started(rid, **wire), intent)
            else:
                with self.assertRaisesRegex(agent.DurableExecutionError, 'frame retired'):
                    agent.run_delivery_started(rid, **wire)
                self.assertEqual(self.manager.manifest(rid)['status'], 'blocked')
            starts = [r for r in self.manager.iter_events(rid) if r['kind'] == 'tool_started']
            self.assertEqual(len(starts), int(already_started))

    def test_correction_in_flight_refuses_the_effect_and_pauses_instead_of_switching_archives(self):
        ctx, _, revisions = self.botapi()

        def receive(*args, **kwargs):
            revisions['15'] = (1, 0)
            return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[
                dict(type='tool_use', id='send', name='reply', input=dict(text='stale quotation'))])

        with self.turn(ctx) as rid, self.group_input(ctx), patch.object(agent.llm, 'chat', receive), \
                patch.dict(agent.TOOL_IMPL, reply=lambda **k: self.fail('stale effect executed')), \
                patch.object(frame_epoch, 'prepare_tape', side_effect=AssertionError('wrong archive')):
            with self.assertRaises(agent._GroupRefreshPaused):
                agent._terminal_tool_loop(system='test', messages=[dict(role='user', content='original')],
                                          tools=[dict(name='reply')], max_iters=2)
            self.assertEqual(self.manager.manifest(rid)['status'], 'paused')
            events = list(self.manager.iter_events(rid))
            start, = [r for r in events if r['kind'] == 'tool_started']
            self.assertIs(start['side_effect'], False)
            receipt, = [r for r in events if r['kind'] == 'tool_result']
            self.assertEqual(receipt['metadata']['outcome'], 'refused')

    def test_running_script_does_not_grant_a_later_nested_effect(self):
        ctx, _, revisions = self.botapi()
        with self.turn(ctx) as rid, self.group_input(ctx), agent._bind_tool_catalog(ctx, [dict(name='reply')]), \
                patch.dict(agent.TOOL_IMPL, reply=lambda **k: self.fail('stale nested effect executed')):
            freshness.admit()
            bridge = agent._AgentHandRuntime({'call_id': 'script', 'tool': 'python', 'run_id': rid})
            revisions['15'] = (1, 0)
            result = bridge.dispatch('nested', 'reply', dict(text='outdated quotation'))
            self.assertEqual(result.get('outcome'), 'refused', result)
            start, = [r for r in self.manager.iter_events(rid) if r['kind'] == 'tool_started']
            self.assertIs(start['side_effect'], False)

    def test_returned_disputed_witnesses_are_labeled_and_delete_wins_in_warm_cache(self):
        import forks_file_view
        import forks_service as service
        self._msg(41, 'EarlierLife')
        self._msg(44, 'Ordinary')
        for mid, text, stamp in ((41, 'ArchiveWitness', 100), (44, 'Ordinary', None)):
            self.assertTrue(archive.observe_message(peer_id=ROOM, topic_id=None, message_id=mid,
                sender_id=2, sender_name='Николай', reply_to_message_id=None, timestamp=1,
                edited_at=stamp, text=text, origin='live'))
        raw = archive.archive_path(ROOM).read_bytes()
        report = service.maintain('migrate-preserving')
        self.assertEqual(report['dated']['unconfirmed'], 1)
        with service.service() as store:
            self.assertIsNotNone(store)
            self.assertTrue(archive.search(ROOM, 'ArchiveWitness')[0]['disputed'])
        self.assertEqual(service.maintain('rollback')['mode'], 'legacy')
        with service.service() as store:
            self.assertIsNone(store)
            fts.rebuild(**self.args)
            for lang in frame_language.LANGUAGES:
                with frame_language.use(lang):
                    for purpose in ('explicit', 'automatic'):
                        hits = fts.search('EarlierLife', purpose=purpose, limit=1, **self.args)
                        self.assertTrue(hits, (lang, purpose))
                        old, = hits
                        self.assertIn(forks_file_view.life_notice() + 'Николай: EarlierLife', old['text'])
                        witness, = fts.search('ArchiveWitness', purpose=purpose, limit=1, **self.args)
                        self.assertIn('ArchiveWitness', witness['text'])
                        self.assertIn(archive.disputed_notice(), witness['text'])
            self._delete(41, ts=150)
            for rebuild in (False, True):
                if rebuild:
                    fts.rebuild(**self.args)
                for purpose in ('explicit', 'automatic'):
                    for query in ('EarlierLife', 'ArchiveWitness'):
                        self.assertFalse(fts.search(query, purpose=purpose, **self.args))
            self.assertTrue(fts.search('Ordinary', **self.args))
        self.assertEqual(archive.archive_path(ROOM).read_bytes(), raw)

    def test_numeric_dm_rechecks_the_detached_cut_on_resume_and_first_intent(self):
        from types import SimpleNamespace
        store = self.enterContext(runtime.Store())
        store.import_room('42')
        self.enterContext(runtime.activate(store))
        revisions = dict(blocked=set(), owner_id='42')

        @contextmanager
        def guarded(account, chat):
            self.assertEqual((account, chat), ('99', '42'))
            yield revisions

        self.enterContext(patch.object(life, 'botapi_archive_guard', guarded))
        tape = dict(desk=True, chat='42', botapi_account='99',
                    botapi_store_cut=life.botapi_store_cut('42', '99', revisions))
        gate = SimpleNamespace(dm_frame=tape, presented=lambda *a, **k: None)
        with self.turn(self.ctx) as rid, patch.object(agent.llm, 'chat',
                return_value=agent.llm.LLMResponse(text='draft')):
            token = agent._TURN_ADDRESSED_INBOUND.set(gate)
            try:
                with agent._group_source_frame(self.ctx):
                    agent._model_call('test', [dict(role='user', content='original')], [])
                    self.assertFalse(freshness.stale())
                    evidence = freshness.evidence()
                    self.assertEqual(evidence['forks_frame']['botapi_store_cut'], tape['botapi_store_cut'])
            finally:
                agent._TURN_ADDRESSED_INBOUND.reset(token)
        revisions['31'] = (1, 0)
        with agent._group_source_frame(self.ctx, saved=evidence):
            self.assertTrue(freshness.continuing())
            self.assertTrue(freshness.stale())
        with patch.object(agent, '_helene_continuity', object()):
            with self.assertRaisesRegex(agent.DurableExecutionError, 'frame retired'):
                agent.run_delivery_started(rid, chat_id='42', text_chars=5, media_count=0)
        self.assertEqual(self.manager.manifest(rid)['status'], 'blocked')
