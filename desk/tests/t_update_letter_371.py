"""Local package handoff, durable update event and actual offline provider input."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK), str(DESK/'localharness')]
import package_notice as notice
import update_inspection

# Independent release expectations: bumping the version alone is not enough.
RELEASE = '4.0.4'
CURRENT_GOALS = ['runtime', 'life_upgrade', 'portable_profile', 'legacy_directory',
                 'server_transfer', 'relay_speech', 'desktop_recovery', 'desktop_launcher',
                 'life_mode', 'windows_mcp_progress', 'desktop_log', 'windows_portable_update',
                 'compatibility']
SERVER_GOALS = ['runtime', 'life_search', 'activity_sql', 'archive_search',
                'window_return', 'forge_return', 'server_transfer', 'compatibility']
MEMORY_MENU = {'ru': 'Хранение памяти', 'en': 'Memory storage',
               'fr': 'Stockage de la mémoire', 'zh': '记忆存储'}
FEATURES = ('Life', 'memory_navigate', 'Activity 5', 'activity_sql', 'model_input', 'coverage',
            'reply', 'commitment', 'Forge', 'linked_task_id', 'proposal', 'test', 'submit',
            'helene.carry.v2', 'VPS', 'Relay 1.6.0', 'Mini App', 'STT', 'TTS', 'Codex CLI', 'unverified')
LAUNCHER = {'ru': ('окно запуска', 'прежних установок', 'памяти'),
            'en': ('launcher', 'previous installations', 'memory'),
            'fr': ('lanceur', 'installations précédentes', 'mémoire'),
            'zh': ('启动窗口', '旧安装', '记忆')}
DOWNLOADS = {'ru': 'Загрузок', 'en': 'Downloads', 'fr': 'Téléchargements', 'zh': '下载'}
WINDOWS_ONLY = {'ru': 'Только в Windows', 'en': 'Windows only',
                'fr': 'Sous Windows uniquement', 'zh': '仅限 Windows'}
SHORTCUTS = {'ru': ('рабочем столе', 'меню «Пуск»', 'ручная распаковка'),
             'en': ('desktop', 'start menu', 'manually extracting'),
             'fr': ('bureau', 'menu démarrer', 'extraction manuelle'),
             'zh': ('桌面', '“开始”菜单', '手动解压')}


def programme(path, version):
    path.mkdir(exist_ok=True)
    notice.write(path/'python-app.json', {'format': 'helene-python-app.v1', 'version': version,
                                        'description': 'UNTRUSTED_CHANNEL_DESCRIPTION'})
    notice.write(path/'helene-build.json', {'platform': 'windows-x86_64', 'version': version})
    return path.resolve()


def switch(old, new, tree, state):
    note = dict(format='helene-python-migration.v1', id='a'*32, state=state,
                old_root=str(old), new_root=str(new), data_paths=[str(tree)],
                normal_python_update=True, source_policy='clean',
                note='UNTRUSTED_CHANNEL_DESCRIPTION')
    if state != 'prepared':
        note['startup_proof'] = {'tree': str(tree), 'channel_pid': 123, 'runner_pid': 124}
    notice.write(new/'python-migration.json', note)


class Letter(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.tree = self.home/'data'; self.tree.mkdir()
        self.old = programme(self.home/'Helene-update-0123', '3.7.2')
        self.new = programme(self.home/f'Helene {RELEASE}', RELEASE)

    def test_clean_first_start_and_unrelated_import_are_quiet(self):
        notice.observe(self.tree, self.new, {})
        self.assertIsNone(notice.pending(self.tree))
        notice.observe(self.tree, self.old, {})
        switch(self.old, self.new, self.home/'different', 'completed')
        notice.observe(self.tree, self.new, {})
        self.assertIsNone(notice.pending(self.tree))

    def test_in_place_and_folder_updates_wait_for_commit_not_merely_launch(self):
        for folder in (True, False):
            tree = self.tree/str(folder); tree.mkdir()
            programme(self.old, '3.7.2'); notice.observe(tree, self.old, {})
            new = self.new if folder else programme(self.old, RELEASE)
            for state in ('prepared', 'new_app_started', 'failed_before_retirement', 'completed'):
                switch(self.old, new, tree, state)
                path = new/'python-migration.json'
                row = notice.read(path)
                if not folder:
                    row.pop('normal_python_update'); row['update_source'] = str(self.new)
                if state == 'completed': row.pop('startup_proof')
                notice.write(path, row)
                self.assertIs(notice.observe(tree, new, {}), False)
                self.assertIsNone(notice.pending(tree))
                self.assertEqual(notice.read(tree/'memory/.state/package-version.json')['version'], '3.7.2')
            row.update(state='retirement_incomplete', startup_proof={'tree': str(tree), 'channel_pid': 123})
            notice.write(path, row); notice.observe(tree, new, {})
            request = notice.pending(tree)
            self.assertEqual((request['from_version'], request['to_version']), ('3.7.2', RELEASE))
            notice.mark(tree, request, done=True)
            notice.observe(tree, new, {})
            self.assertIsNone(notice.pending(tree))

    def test_fresh_upgrade_assigns_this_releases_checks_in_each_frame_language(self):
        # A previous valid request would be reused even if this manifest were stale.
        receipt = dict(id='upgrade', from_version='3.10.0', to_version=RELEASE, platform='windows-x86_64')
        for language in ('en', 'ru', 'fr', 'zh'):
            with self.subTest(language=language):
                tree = self.tree/language
                config = tree/'helene.json'
                notice.write(config, {'lang': 'zh' if language == 'ru' else 'ru', 'agent': {'frame_language': language}})
                with patch.dict(os.environ, HELENE_CONFIG=str(config)), \
                        patch.object(sys, 'path', [*sys.path, str(DESK.parent/'helene/core')]):
                    request = update_inspection.ensure(tree, receipt)
                self.assertEqual(notice.read(update_inspection.path(tree)), request)
                self.assertEqual([g['id'] for g in request['goals']], CURRENT_GOALS)
                titles = {g['id']: g['title'] for g in request['goals']}
                for goal, markers in [
                    ('life_upgrade', ('Life', 'SQLite', 'life-before-sql*.zip')),
                    ('portable_profile', ('ZIP', '~/Helene/desktop')),
                    ('legacy_directory', ('.praxis-desktop', '3.10', DOWNLOADS[language], 'Stop')),
                    ('desktop_recovery', ('Portable-', 'Helene '+RELEASE, 'Telegram', 'Bot API', 'SQLite')),
                    ('desktop_launcher', (*LAUNCHER[language], 'SQLite')),
                    ('life_mode', ('Life', MEMORY_MENU[language], 'SQLite')),
                    ('windows_mcp_progress', ('Windows MCP',)),
                    ('desktop_log', ('deskapp.log',)),
                    ('windows_portable_update', (WINDOWS_ONLY[language], '.lnk', 'helene.exe', 'ZIP')),
                ]:
                    for marker in (*markers, 'unverified'):
                        self.assertIn(marker, titles[goal], (goal, language))

    def test_letter_catalogs_cover_shipped_version_and_frame_independently(self):
        version = notice.read(DESK/'app/package.json')['version']
        self.assertEqual(version, RELEASE, 'Review the inspection goals for this release')
        inspection = notice.read(DESK/'resources/update-inspection.json')
        self.assertEqual(inspection['version'], RELEASE)
        self.assertEqual(inspection['current_goals'], CURRENT_GOALS)
        self.assertEqual(inspection['server_goals'], SERVER_GOALS)
        # Direct upgrades from before 3.4 still receive the historical goals.
        definitions = {g['id']: g for g in inspection['goals']}
        server = {'en': 'server-only', 'ru': 'сервер', 'fr': 'serveur', 'zh': '服务器'}
        groups = {'en': 'groups', 'ru': 'групп', 'fr': 'groupes', 'zh': '群聊'}
        for language in ('en','ru','fr','zh'):
            for goal, markers in [('r6', ('R6', 'coding_session', 'defer', 'automatic_return=false', 'results=[]', 'resume')),
                                  ('selfdev', ('Selfdev', 'proposal', 'test', 'submit', 'skip_tests')),
                                  ('test_scope', (server[language],)),
                                  ('life_search', ('Life', 'memory_navigate', 'history', 'address', 'version', 'memory_link')),
                                  ('activity_sql', ('Activity 5', 'activity_sql', 'SQL', groups[language])),
                                  ('archive_search', ('model_input', 'run_file', 'original(', 'coverage')),
                                  ('window_return', ('reply', 'commitment', 'report_required', 'report_text')),
                                  ('forge_return', ('Forge', 'linked_task_id', 'linked_window')),
                                  ('server_transfer', ('helene.carry.v2', 'VPS', 'Stop')),
                                  ('relay_speech', ('Relay 1.6.0', 'Codex', 'STT', 'TTS', 'Mini App'))]:
                definition = definitions[goal]
                title = definition['title'] if language == 'ru' else definition['titles'][language]
                for marker in (*markers, 'unverified'):
                    self.assertIn(marker, title, (goal, language))
            ui = notice.read(DESK/'lang'/f'{language}.json')
            frame = notice.read(DESK.parent/'helene/core/frame_text'/f'{language}.json')
            # The release letter is a frozen digest of this minor line, even
            # for a one-patch upgrade. Never rewrite an earlier letter in place.
            series, patch_number = version.rsplit('.', 1)
            labels = [f'{series}.{n} · ' for n in range(int(patch_number) + 1)]
            for catalog, prefix in ((ui, 'update.changes.'), (frame, 'native.updates.changes.')):
                text = catalog[prefix+version]
                original = catalog[prefix+'4.0.0']
                first_patch = catalog[prefix+'4.0.1']
                launcher = catalog[prefix+'4.0.2']
                previous = catalog[prefix+'4.0.3']
                self.assertNotIn(RELEASE, previous, language)
                self.assertTrue(first_patch.startswith(original+'\n4.0.1 · '), language)
                for marker in ('Portable-', 'Helene 4.0.1', 'Telegram'):
                    self.assertIn(marker, first_patch[len(original):], language)
                self.assertTrue(launcher.startswith(first_patch+'\n4.0.2 · '), language)
                for marker in ('Portable-', 'Helene 4.0.2', *LAUNCHER[language]):
                    self.assertIn(marker, launcher[len(first_patch):], language)
                self.assertTrue(previous.startswith(launcher+'\n4.0.3 · '), language)
                for marker in ('Portable-', 'Helene 4.0.3', MEMORY_MENU[language], 'SQLite',
                               'Windows MCP', 'deskapp.log'):
                    self.assertIn(marker, previous[len(launcher):], language)
                if catalog is frame:
                    for marker in FEATURES:
                        self.assertIn(marker, previous[len(launcher):], language)
                self.assertTrue(text.startswith(previous+'\n'+RELEASE+' · '), language)
                new_section = text[len(previous):]
                for marker in ('Portable-', 'Helene '+RELEASE, WINDOWS_ONLY[language], '.lnk', 'helene.exe'):
                    self.assertIn(marker, new_section, language)
                for marker in SHORTCUTS[language]:
                    self.assertIn(marker.lower(), new_section.lower(), language)
                if catalog is frame:
                    self.assertIn('unverified', new_section, language)
                self.assertEqual([line.split(' · ')[0]+' · ' for line in text.splitlines()
                                  if ' · ' in line and line[0].isdigit()], labels)
                for marker in ('ZIP', '~/Helene', '.praxis-desktop', '3.10', 'Загрузках' if language == 'ru' else DOWNLOADS[language]):
                    self.assertIn(marker, text, language)
            for marker in ('{previous}', '{version}', '~/Helene/desktop', 'Life', 'SQLite', 'Stop', 'unverified'):
                self.assertIn(marker, frame['native.updates.changes.'+version], language)
            server_letter = frame['native.updates.server.'+version]
            previous_server = frame['native.updates.server.4.0.3']
            self.assertTrue(server_letter.startswith(previous_server+'\n'+RELEASE+' · '), language)
            for marker in (WINDOWS_ONLY[language], '.lnk', 'VPS'):
                self.assertIn(marker, server_letter[len(previous_server):], language)
            for marker in (*labels, 'Life', 'Activity 5', 'activity_sql', 'commitment', 'Forge', 'VPS',
                           'SQLite', 'Telegram', 'Windows MCP', 'deskapp.log', 'unverified'):
                self.assertIn(marker, server_letter, language)
            for old in (ui['update.changes.3.10.0'], frame['native.updates.changes.3.10.0']):
                for marker in ('3.10.0 · ', 'Life', 'SQLite', 'ZIP', 'VPS', 'Relay 1.6.0', 'Codex CLI', 'Mini App'):
                    self.assertIn(marker, old, language)
                self.assertNotIn(RELEASE, old, language)
            for old in (ui['update.changes.3.9.0'], frame['native.updates.changes.3.9.0']):
                for marker in ('3.9.0 · ', 'Life', 'Activity 5', 'SQL', 'Forge'):
                    self.assertIn(marker, old, language)
                self.assertNotIn(RELEASE, old, language)

    def test_paused_after_restart_then_real_model_request(self):
        self.run_phases('lost', 'paused', 'send')

    def test_lost_hot_state_then_fold_and_language_change_before_inspection(self):
        self.run_phases('lost_hot', 'repair_fold', 'send_folded')

    def test_manual_portable_switch_with_active_sqlite_delivers_series_to_model(self):
        for language, previous in zip(('ru', 'en', 'fr', 'zh'), ('4.0.0', '4.0.1', '4.0.2', '4.0.3')):
            with self.subTest(language=language, previous=previous):
                self.run_phases('send_sql', previous=previous, language=language)

    def test_completed_server_update_after_pause_is_its_own_system_turn(self):
        self.run_phases('server', previous='3.9.0', language='ru')

    def run_phases(self, *phases, previous='3.7.2', language='fr'):
        tree = self.tree
        if 'server' in phases:
            notice.write(tree/'memory/.control/update-plan.receipt.json', dict(
                schema='helene.update.v1', id='abcde1234567', state='done', from_version=previous,
                to_version=RELEASE, finished_epoch=time.time(), summary='SERVER_CHECKS_RETAINED'))
        elif 'send_sql' in phases:
            from localharness import desktop_layout
            tree = self.home/language/'data'
            tree.mkdir(parents=True)
            with patch.object(desktop_layout, 'home', return_value=tree.parent):
                for folder, version in ((self.old, previous), (self.new, RELEASE)):
                    programme(folder, version)
                    path = folder/'python-app.json'
                    notice.write(path, dict(notice.read(path), delivery='portable', desktop_profile=desktop_layout.FORMAT))
                    notice.observe(tree, folder, {})
        else:
            notice.observe(tree, self.old, {})
            switch(self.old, self.new, tree, 'completed')
            notice.observe(tree, self.new, {})
        notice.write(self.home/'helene.json', {'lang': 'zh' if language!='zh' else 'ru', 'agent':{'frame_language':language}})
        # Run the actual transport and model adapter in their own interpreter,
        # with the same isolated home, on both sides of a lost acknowledgement.
        env = dict(os.environ, PRAXIS_BASE=str(tree), HELENE_TREE=str(tree),
                   TEST_FRAME_LANGUAGE=language, TEST_PREVIOUS_VERSION=previous,
                   HELENE_CONFIG=str(self.home/'helene.json'), PYTHONUTF8='1', PYTHON_DOTENV_DISABLED='1',
                   PRAXIS_KEAT='off', PRAXIS_KEAT_CAPTURE='off', PRAXIS_FRAME_CONTINUATION='on')
        for phase in phases:
            p = subprocess.run([sys.executable,'-B',str(Path(__file__).resolve()),phase,json.dumps(sys.path)],
                               env=env, cwd=self.home, timeout=90, capture_output=True, encoding='utf8',errors='replace')
            self.assertEqual(p.returncode, 0, p.stdout[-1000:]+p.stderr[-3000:])
            self.assertIn('verified: '+phase, p.stdout)


def probe(phase):
    from contextlib import ExitStack
    from types import SimpleNamespace as NS
    sys.path[:0] = json.loads(sys.argv[2])
    sys.path.extend([str(DESK.parent/'helene/core'), str(DESK.parent/'praxis')])
    tree = Path(os.environ['PRAXIS_BASE'])
    language = os.environ['TEST_FRAME_LANGUAGE']
    previous = os.environ['TEST_PREVIOUS_VERSION']
    with ExitStack() as stack:
        enter = stack.enter_context
        for target in ('socket.create_connection', 'socket.socket.connect'):
            enter(patch(target, side_effect=AssertionError('offline inspection')))
        import runner, updates, transport, owner_stop, update_inspection
        import agent, llm, frame_language, memory_life
        if phase in ('send_sql', 'server'):
            import forks_service
            forks_service.maintain('enable')
            store = enter(forks_service.service())
            assert store is not None
        from deskd import readers
        from run_manager import RunManager
        desk = transport.Desk(tree, 'window', 'Owner', 'Hélène', memory_life=memory_life)
        enter(patch.multiple(runner, _tree=tree,_desk=desk,_agent=agent,_life=memory_life,_bot=None,
                             _continuity=None,_desks=None,_speaker='Owner',_self_review=None))
        enter(patch.object(updates,'on_server',return_value=phase == 'server'))
        enter(patch.object(owner_stop,'stopped',return_value=False))
        owner_stop.configure(tree)
        enter(patch.object(agent, '_runs', return_value=RunManager(tree)))
        enter(patch.object(agent, '_autocommit_self_edit'))
        enter(patch.object(agent, '_pre_shell_dirt', return_value=set()))
        enter(patch.object(agent, '_work_loop_continue', return_value=False))
        enter(patch.object(agent, '_persona_text', return_value='synthetic persona'))
        enter(patch.object(agent, 'build_state_block', return_value='synthetic state'))
        enter(patch.object(agent, 'build_state_evidence_block', return_value=''))
        enter(patch.object(agent, '_active_desires_block', return_value=''))
        enter(patch.object(runner, '_orient', return_value='synthetic runtime'))
        enter(patch.object(runner, '_set_busy'))
        enter(patch.object(runner, '_compact'))
        llm.CONFIG_PATH = tree/'llm.json'; llm.JOURNAL_DIR = tree/'journal'
        llm._CACHE.update(mtime=None, cfg=None)
        config = llm._from_env()
        config['frameworks']['anthropic']['api_key'] = 'synthetic-offline'
        config['roles']['voice'].update(framework='anthropic',model='offline-model')
        llm.save_config(config)
        calls = []
        owner_flags = []
        if phase in ('send_folded', 'server'):
            enter(patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off'))
            assert update_inspection.install(agent, tree)
        def create(**kwargs):
            owner_flags.append(runner._owner_words[0])
            calls.append(json.dumps(kwargs['messages'],ensure_ascii=False))
            if phase in ('send_folded', 'server') and len(calls) <= 2:
                assert any(tool.get('name') == 'update_inspection' for tool in kwargs['tools'])
                req = notice.read(update_inspection.path(tree))
                args = {'action':'status'} if len(calls) == 1 else dict(action='report', request_id=req['id'],
                    summary='Offline test', checks=[dict(id=g['id'], status='unverified', evidence='Synthetic test')
                                                    for g in req['goals']])
                return NS(stop_reason='tool_use', model='offline-model', usage=NS(input_tokens=10,output_tokens=2),
                          content=[NS(type='tool_use', name='update_inspection', id='inspect'+str(len(calls)), input=args)])
            return NS(stop_reason='end_turn', model='offline-model', content=[NS(type='text',text='offline reply')],
                      usage=NS(input_tokens=10,output_tokens=2))
        llm.use_test_client(NS(messages=NS(create=create)), 'anthropic')
        enter(patch.object(llm, 'configured', return_value=True))
        if phase == 'server':
            from deskd import control
            owner_stop.change_pause(tree, True)
            runner._update_report_due()
            assert not calls and control.update_report_mark(tree)['noted']
            archived = next(row['text'] for row in desk.rows() if row.get('sender_name') == 'Hélène')
            desk.archive('UNRELATED', outgoing=False, source_id='later')
            desk.life('UNRELATED', direction='in', actor='Owner', source_id='later')
            notice.write(Path(os.environ['HELENE_CONFIG']), {'lang':'ru','agent':{'frame_language':'en'}})
            assert frame_language.language() == 'en'
            owner_stop.change_pause(tree, False)
            wire = enter(patch.object(agent, 'voice_turn_envelope', wraps=agent.voice_turn_envelope))
            runner._update_report_due(); runner._update_report_due()
            import frame_layout
            delivered = json.loads(calls[0])[-1]['content']
            current = delivered.rsplit(frame_layout.reply_open(), 1)[-1].split('\n</current_user_message>', 1)[0]
            body = 'Hélène: ' + archived
            assert current == (frame_layout.quote(body) if frame_layout.form_new() else body), current[:1200]
            with frame_language.use(language):
                assert frame_language.text('native.updates.server.'+RELEASE) in archived
            assert 'SERVER_CHECKS_RETAINED' in current and 'UNRELATED' not in current
            assert not wire.call_args.kwargs['ctx'].owner and wire.call_args.kwargs['ctx'].owner_audience
            assert owner_flags == [False]*3 and not runner._owner_words[0]
            request = notice.read(update_inspection.path(tree))
            assert [g['id'] for g in request['goals']] == SERVER_GOALS and request['state'] == 'reported'
            assert all(f"- {g['id']}: {g['title']}" in archived for g in request['goals'])
            assert control.update_report_mark(tree)['done'] and 'Offline test' in calls[2]
            print('verified: '+phase)
            return
        if phase == 'lost_hot':
            owner_stop.change_pause(tree, True)
            desk.archive('previous dialogue', outgoing=False, source_id='previous')
            desk.life('previous dialogue', direction='in', actor='Owner', source_id='previous')
            with patch.object(memory_life, '_save_state', side_effect=OSError('lost hot write')):
                try: runner._update_report_due()
                except OSError: pass
                else: raise AssertionError('failed projection was acknowledged')
            assert not notice.reported(tree) and not calls
            event = next(r for r in desk.rows() if r.get('kind') == 'update')
            assert not any(r['source_id'] == event['source_id'] for r in memory_life.hot_records('window'))
            assert len(memory_life._lookup_events(dedupe_key=f"window:{event['source_id']}:in")) == 1
            notice.write(Path(os.environ['HELENE_CONFIG']), {'lang':'ru','agent':{'frame_language':'en'}})
            print('verified: '+phase)
            return
        elif phase == 'lost':
            owner_stop.change_pause(tree, True)
            archive = tree/'memory/groups/window.jsonl'
            archive.parent.mkdir(parents=True, exist_ok=True)
            archive.write_bytes(b'{"torn":')
            with patch.object(memory_life, 'record_message', side_effect=OSError('life unavailable')):
                try: runner._update_report_due()
                except OSError: pass
                else: raise AssertionError('lost life event must not be acknowledged')
                assert not notice.reported(tree)
                assert len(desk.rows()) == 1
            with patch.object(updates,'mark_reported',side_effect=InterruptedError('lost mark')):
                try: runner._update_report_due()
                except InterruptedError: pass
                else: raise AssertionError('expected interrupted mark')
        else:
            if phase in ('send', 'send_folded', 'send_sql'): owner_stop.change_pause(tree, False)
            if phase == 'send_folded':
                assert memory_life._load_state('window')['frontier']
                assert frame_language.language() == 'en'
                enter(patch.dict(os.environ, PRAXIS_LAST_N='1'))
                assert desk.lines(1)==['Owner: NEWER_UNRELATED_INPUT']
                wire = enter(patch.object(agent, 'voice_turn_envelope', wraps=agent.voice_turn_envelope))
            runner._update_report_due(); runner._update_report_due()
        visible = [r for r in readers.chat_tail('window') if r.get('kind') == 'update']
        assert len(visible)==1 and visible[0]['system'] and not visible[0]['outgoing'], visible
        row = visible[0]
        assert row['display_notice']['values'] == {'previous':previous,'version':RELEASE}
        assert row['sender_name'] == 'Hélène'
        with frame_language.use(language):
            exact = frame_language.text('native.updates.changes.'+RELEASE,previous=previous,version=RELEASE)
        assert exact in row['text'] and any(exact in line for line in desk.lines()), row
        assert 'UNTRUSTED_CHANNEL_DESCRIPTION' not in row['text']
        hot = [item['source_id'] for item in memory_life.hot_records('window') if exact in item['line']]
        assert hot == ([] if phase == 'send_folded' else [row['source_id']]), hot
        key = f"window:{row['source_id']}:in"
        if phase == 'send_sql':
            assert store.duplicate('window', key)['text'] == row['text']
        else:
            assert len(memory_life._lookup_events(dedupe_key=key)) == 1
        goals = notice.read(update_inspection.path(tree))['goals']
        assert [g['id'] for g in goals] == CURRENT_GOALS, goals
        manifest = notice.read(DESK/'resources/update-inspection.json')
        expected = {g['id']: update_inspection.title_in(g, language) for g in manifest['goals']}
        for goal in goals:
            assert goal['title'] == expected[goal['id']]
            assert f"- {goal['id']}: {goal['title']}" in row['text'].splitlines()
        if phase in ('send', 'send_folded', 'send_sql'):
            import frame_layout
            delivered = json.loads(calls[0])[-1]['content']
            current = delivered.rsplit(frame_layout.reply_open(), 1)[-1].split('\n</current_user_message>', 1)[0]
            body = 'Hélène: ' + row['text']
            assert current == (frame_layout.quote(body) if frame_layout.form_new() else body), current[:1200]
            # Recall may quote an episode. Check the entire current message,
            # with the renderer's gutter on each line of the original.
            assert delivered.count(current) == 1 and body.count(exact) == 1
            for marker in ('4.0.0 · ', '4.0.1 · ', '4.0.2 · ', '4.0.3 · ', '4.0.4 · ', MEMORY_MENU[language],
                           WINDOWS_ONLY[language], '.lnk', 'helene.exe',
                           'deskapp.log', 'Windows MCP', *FEATURES):
                assert marker in current, (language, marker)
            assert 'UNTRUSTED_CHANNEL_DESCRIPTION' not in calls[0]
        if phase == 'repair_fold':
            assert owner_stop.paused() and not calls and notice.reported(tree)['noted']
            desk.deliver('previous answer', source_id='answer')
            desk.archive('NEWER_UNRELATED_INPUT', outgoing=False, source_id='later')
            desk.life('NEWER_UNRELATED_INPUT', direction='in', actor='Owner', source_id='later')
            selection = memory_life.prepare_authored_fold('window', source_kind='hot')
            fold = memory_life.apply_authored_fold('window', selection['selection'], 'Earlier dialogue and installation.')
            assert fold['ok'] and memory_life._load_state('window')['frontier'], fold
            assert not any(r['source_id'] == row['source_id'] for r in memory_life.hot_records('window'))
        elif phase == 'send_folded':
            wire.assert_called_once()
            assert wire.call_args.args[2] == 'Hélène' and wire.call_args.kwargs['ctx'].origin_text == row['text']
            assert wire.call_args.args[1] == 'Hélène: ' + row['text']
            assert frame_language.text('owned.frame_layout.d6061c6c2a8a') not in delivered
            assert not wire.call_args.kwargs['ctx'].owner and wire.call_args.kwargs['ctx'].owner_audience
            assert owner_flags == [False]*3 and not runner._owner_words[0], (owner_flags, calls[-1][-800:])
            assert notice.reported(tree)['done'] and 'Offline test' in calls[2]
            report = notice.read(update_inspection.path(tree))
            assert report['state'] == 'reported'
            assert report['checks'] == [dict(id=key, status='unverified', evidence='Synthetic test')
                                        for key in CURRENT_GOALS]
            token = agent._TURN_CHANNEL.set(wire.call_args.kwargs['ctx'])
            try:
                assert 'Offline test' not in agent.TOOL_IMPL['update_inspection'](action='status')
            finally:
                agent._TURN_CHANNEL.reset(token)
            desk.archive('ORDINARY_OWNER_REQUEST', outgoing=False, source_id='ordinary')
            desk.life('ORDINARY_OWNER_REQUEST', direction='in', actor='Owner', source_id='ordinary')
            runner._turn_in_window('ordinary', speaker='Owner', origin_text='ORDINARY_OWNER_REQUEST')
            assert owner_flags == [False]*3 + [True] and not runner._owner_words[0]
            assert wire.call_args.args[2] == 'Owner' and wire.call_args.kwargs['history']
            ordinary = json.loads(calls[-1])[-1]['content'].rsplit(frame_layout.reply_open(), 1)[-1]
            assert 'ORDINARY_OWNER_REQUEST' in ordinary and exact not in ordinary, ordinary
        elif phase in ('send', 'send_sql'):
            assert owner_flags == [False], owner_flags
        else:
            assert not calls
        print('verified: '+phase)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] in ('lost', 'paused', 'send', 'lost_hot', 'repair_fold', 'send_folded', 'send_sql', 'server'): probe(sys.argv[1])
    else: unittest.main()
