# -*- coding: utf-8 -*-
"""Техническое сообщение агенту после обновления (03.12.2026).

Слово владельца: «при обновлении агенту должно быть предоставлено техническое сообщение».
Механизм в издании есть с 1.7.0: `package_notice` видит смену версии, раннер кладёт в окно
системную записку и ходит по ней, а `update_inspection` просит осмотреть цели выпуска из
`desk/resources/update-inspection.json`. С 1.7.0 манифест не обновлялся: каждый выпуск вплоть
до 3.0.0 агент встречал одной общей строкой «проверь работоспособность» вместо рассказа о выпуске.

Здесь держится три вещи:

  * манифест говорит о той версии, которая едет в пакете: подняли версию и забыли сообщение —
    тест красный до тех пор, пока сообщение не написано;
  * каждая цель — на языке контекста агента (русский оригинал, рядом en/fr/zh); старый манифест
    без переводов, язык без перевода и сохранённая просьба прежнего выпуска остаются честными;
  * каждый рычаг, рука и число, названные в сообщении, есть в коде: сообщение, которое
    советует несуществующий рычаг, хуже молчания.

Запуск:  python tests/t_update_inspection_0312.py
"""
import ast
import json
import os
import re
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK), str(DESK / 'localharness'), str(DESK.parent / 'helene' / 'core')]
import frame_language as fl
import runner
import update_inspection
import updates

MANIFEST = DESK / 'resources/update-inspection.json'
OTHER = fl.LANGUAGES[1:]


def manifest():
    return json.loads(MANIFEST.read_text(encoding='utf-8'))


def code(folder):
    """Non-test Python of one folder, as one text."""
    return '\n'.join(path.read_text(encoding='utf-8') for path in sorted(folder.glob('*.py'))
                     if not path.name.startswith('test_'))


def port_knobs():
    """The levers the product sets at boot, with their values."""
    for node in ast.parse((DESK / 'localharness/boot.py').read_text(encoding='utf-8')).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == 'PORT_DEFAULTS':
            return {key.value: ast.literal_eval(value) for key, value in zip(node.value.keys, node.value.values)}
    raise AssertionError('PORT_DEFAULTS not found')


def memory_compact():
    """The fold hand as the edition declares it: its defaults and its schema."""
    facts = {}
    for node in ast.parse((DESK.parent / 'helene/core/agent.py').read_text(encoding='utf-8')).body:
        if isinstance(node, ast.FunctionDef) and node.name == 'tool_memory_compact':
            names = [arg.arg for arg in node.args.args][-len(node.args.defaults):]
            facts['defaults'] = dict(zip(names, [ast.literal_eval(d) for d in node.args.defaults]))
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'MEMORY_COMPACT_TOOL' for t in node.targets):
            for key, value in zip(node.value.keys, node.value.values):
                if key.value == 'input_schema':
                    facts['schema'] = ast.literal_eval(value.args[0])
    return facts


def in_frame(goal, frame):
    return goal['title'] if frame == 'ru' else goal['titles'][frame]


class TechnicalMessage(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / 'helene.json'
        self.enterContext(patch.dict(os.environ, HELENE_CONFIG=str(self.config)))
        self.agent = SimpleNamespace(FRAME_TEXT_BOUNDARIES_API=1, frame_language=fl)
        self.choose('ru', 'ru')

    def choose(self, ui, frame):
        self.config.write_text(json.dumps({'lang': ui, 'agent': {'frame_language': frame}}), encoding='utf8')

    def found(self, pattern, text, what):
        """A pattern is in the code. A miss names the pattern, never the megabytes of source."""
        self.assertIsNotNone(re.search(pattern, text, re.M), f'{what}: в коде нет образца {pattern!r}')

    def test_the_manifest_speaks_for_the_version_being_shipped(self):
        data = manifest()
        shipped = json.loads((DESK / 'app/package.json').read_bytes())['version']
        self.assertEqual(data['version'], shipped, 'версия поднята, а сообщение агенту о ней не написано')
        goals = data['goals']
        self.assertTrue(goals and update_inspection.valid_goals(goals))
        # A dangling id silently loses a check; if none match, older manifests
        # fall back to the entire historical list. Reject either at release time.
        current = data['current_goals']
        self.assertIsInstance(current, list)
        self.assertTrue(current)
        self.assertEqual(len(current), len(set(current)))
        self.assertFalse(set(current) - {goal['id'] for goal in goals}, current)
        server = data['server_goals']
        self.assertTrue(server)
        self.assertEqual(len(server), len(set(server)))
        self.assertFalse(set(server) - {goal['id'] for goal in goals}, server)
        self.assertIsInstance(data.get('platform_notes', {}), dict)
        for goal in goals:
            self.assertNotIn('\n', goal['title'], goal['id'])
            for language in OTHER:
                title = (goal.get('titles') or {}).get(language)
                self.assertTrue(isinstance(title, str) and title.strip() and '\n' not in title, (goal['id'], language))
        notes = data.get('platform_notes', {})
        self.assertIsInstance(notes, dict)
        for platform, table in notes.items():
            self.assertIsInstance(table, dict, platform)
            for goal_id, note in table.items():
                self.assertTrue(any(goal['id'] == goal_id for goal in goals), (platform, goal_id))
                self.assertIsInstance(note, dict, (platform, goal_id))
                for language in fl.LANGUAGES:
                    self.assertTrue(isinstance(note.get(language), str) and note[language].strip(), (platform, goal_id, language))

    def test_linux_is_told_how_the_update_is_installed_in_the_language_of_the_frame(self):
        data = manifest()
        runtime = next(goal for goal in data['goals'] if goal['id'] == 'runtime')
        notes = data['platform_notes']['linux']['runtime']
        self.assertIn('DEB/RPM', notes['ru'])
        for ui in fl.LANGUAGES:
            for frame in fl.LANGUAGES:
                self.choose(ui, frame)
                with tempfile.TemporaryDirectory() as tmp:
                    for index, (platform, note) in enumerate((('linux', notes), ('linux-x86_64', notes), ('fedora-x86_64', notes),
                                                              ('windows', ''), ('windows-x86_64', ''), ('macos-arm64', ''), (None, ''))):
                        receipt = {'id': f'note-{index}-{ui}-{frame}', 'to_version': data['version'], 'platform': platform}
                        title = update_inspection.ensure(tmp, receipt)['goals'][0]['title']
                        self.assertEqual(title, in_frame(runtime, frame) + ('; ' + note[frame] if note else ''), (platform, frame))
        # The window refuses to install an update on Linux itself: the note says the same thing.
        shell = (DESK / 'electron/src/commands.ts').read_text(encoding='utf-8')
        self.assertRegex(shell, r'process\.platform === "linux"[\s\S]{0,300}?update_install[\s\S]{0,200}?\.deb/\.rpm')

    def test_the_notice_names_the_platform_of_the_build_passport(self):
        from localharness import package_notice
        current = manifest()['version']
        for built, expected in (('linux-x86_64', 'linux-x86_64'), ('fedora-x86_64', 'fedora-x86_64'),
                                ('macos-arm64', 'macos-arm64'), ('windows-x86_64', 'windows-x86_64'), (None, 'windows')):
            with tempfile.TemporaryDirectory() as tmp:
                program, tree = Path(tmp) / 'program', Path(tmp) / 'tree'
                program.mkdir()
                package_notice.write(program / 'python-app.json', {'format': 'helene-python-app.v1', 'version': current})
                if built:
                    package_notice.write(program / 'helene-build.json', {'format': 'helene-python-version.v1', 'platform': built, 'version': current})
                package_notice.observe(tree, program, {'installed': {'version': '0.0.1'}})
                receipt = package_notice.pending(tree)
                self.assertEqual((receipt['from_version'], receipt['to_version'], receipt['platform']), ('0.0.1', current, expected))

    def test_a_bare_russian_platform_note_of_an_older_manifest_stays_russian(self):
        path = self.root / 'old-notes.json'
        path.write_text(json.dumps({'version': '9.9.8', 'platform_notes': {'linux': {'plain': 'старая записка'}},
                                    'goals': [{'id': 'plain', 'title': 'Цель', 'titles': {'en': 'Goal'}}]}, ensure_ascii=False), encoding='utf8')
        for frame, platform, expected in (('ru', 'linux-x86_64', 'Цель; старая записка'), ('en', 'linux', 'Goal'), ('ru', 'windows', 'Цель')):
            self.choose('ru', frame)
            with tempfile.TemporaryDirectory() as tmp:
                receipt = {'id': f'bare-{frame}-{platform}', 'to_version': '9.9.8', 'platform': platform}
                self.assertEqual(update_inspection.ensure(tmp, receipt, goals_path=path)['goals'][0]['title'], expected)

    def test_the_request_names_each_goal_in_the_language_of_the_frame(self):
        goals = manifest()['goals']
        version = manifest()['version']
        for ui in fl.LANGUAGES:
            for frame in fl.LANGUAGES:
                self.choose(ui, frame)
                with tempfile.TemporaryDirectory() as tmp:
                    receipt = {'id': f'request-{ui}-{frame}', 'kind': 'package', 'state': 'installed',
                               'to_version': version, 'from_version': '0.0.0', 'platform': 'windows'}
                    request = update_inspection.ensure(tmp, receipt)
                    self.assertTrue(update_inspection.valid_request(request))
                    self.assertEqual(update_inspection.read(update_inspection.path(tmp)), request)
                    for goal, row in zip(goals, request['goals']):
                        self.assertEqual(set(row), {'id', 'title'}, 'переводы не едут в сохранённую просьбу')
                        self.assertEqual(row['title'], in_frame(goal, frame))
                    # The same receipt returns the request it wrote: nothing is translated twice.
                    self.assertEqual(update_inspection.ensure(tmp, receipt), request)

    def test_a_manifest_without_translations_keeps_the_russian_title(self):
        path = self.root / 'old.json'
        path.write_text(json.dumps({'version': '9.9.9', 'goals': [
            {'id': 'plain', 'title': 'Цель без переводов'},
            {'id': 'partly', 'title': 'Цель с пустым переводом', 'titles': {'en': '  ', 'fr': 'But partielle'}}]},
            ensure_ascii=False), encoding='utf8')
        for frame in fl.LANGUAGES:
            self.choose('ru', frame)
            with tempfile.TemporaryDirectory() as tmp:
                rows = update_inspection.ensure(tmp, {'id': 'old', 'to_version': '9.9.9'}, goals_path=path)['goals']
                self.assertEqual(rows, [
                    {'id': 'plain', 'title': 'Цель без переводов'},
                    {'id': 'partly', 'title': 'But partielle' if frame == 'fr' else 'Цель с пустым переводом'}])

    def test_a_request_saved_by_an_older_release_is_returned_as_it_was(self):
        older = {'id': 'older', 'state': 'pending', 'version': '3.1.0', 'from_version': '3.0.0', 'goals': [
            {'id': 'goal', 'title': 'Цель, записанная прежним выпуском'}], 'summary': '', 'checks': []}
        with tempfile.TemporaryDirectory() as tmp:
            update_inspection.write(update_inspection.path(tmp), older)
            self.choose('en', 'en')
            self.assertEqual(update_inspection.ensure(tmp, {'id': 'older', 'to_version': '3.1.0', 'from_version': '3.0.0'}), older)

    def test_server_overview_and_inspection_are_specific_to_a_successful_server_update(self):
        data = manifest()
        for language in fl.LANGUAGES:
            self.choose('ru' if language != 'ru' else 'zh', language)
            letter = fl.text('native.updates.server.' + data['version'])
            for previous in ('2.7.0', '3.9.0', '4.0.2', '4.0.3'):
                receipt = dict(id='server', state='done', from_version=previous,
                               to_version=data['version'], platform='linux-x86_64')
                with tempfile.TemporaryDirectory() as tmp:
                    request = update_inspection.ensure(tmp, receipt)
                self.assertEqual([g['id'] for g in request['goals']], data['server_goals'])
                self.assertNotIn('DEB/RPM', request['goals'][0]['title'])
                self.assertIn(letter, updates.report_note(receipt, agent=self.agent))
                for change in (dict(state='failed'), dict(state='rolled_back'), dict(state='trial'),
                               dict(desktop=True), dict(to_version='0.0.0')):
                    self.assertNotIn(letter, updates.report_note(dict(receipt, **change), agent=self.agent))

    def test_the_note_in_the_window_carries_the_goals_in_the_language_of_the_frame(self):
        data = manifest()
        goals = data['goals']
        current = [goal for goal in goals if goal['id'] in data['current_goals']]
        for previous in ('0.0.0', '3.4.0', '3.7.1', '3.8.0', '3.10.0', '4.0.0', '4.0.1', '4.0.2', '4.0.3'):
            with self.subTest(previous=previous):
                self.check_note(previous, data['version'], goals if previous == '0.0.0' else current)

    def check_note(self, previous, version, goals):
        receipt = {'id': 'abcd1234', 'kind': 'package', 'state': 'installed',
                   'to_version': version, 'from_version': previous, 'platform': 'windows'}
        for frame in fl.LANGUAGES:
            self.choose('ru' if frame != 'ru' else 'zh', frame)
            desk, turn, mark = Mock(), Mock(return_value='spoken'), Mock()
            with tempfile.TemporaryDirectory() as tmp:
                with patch.multiple(runner, _tree=Path(tmp), _desk=desk, _agent=self.agent, _speaker='owner',
                                    _self_review=None, _turn_in_window=turn), \
                     patch.object(updates, 'pending_report', return_value=receipt), \
                     patch.object(updates, 'report_mark', return_value={}), \
                     patch.object(updates, 'mark_reported', mark), \
                     patch('localharness.source_update.pending', return_value=False), \
                     patch.dict(sys.modules, {'llm': SimpleNamespace(configured=lambda: True)}):
                    runner._update_report_due()
                saved = update_inspection.read(update_inspection.path(tmp))
            desk.archive.assert_called_once(); desk.life.assert_called_once(); turn.assert_called_once()
            note = desk.archive.call_args.args[0]
            self.assertEqual(turn.call_args.kwargs['origin_text'], note)
            self.assertEqual([row['id'] for row in saved['goals']], [goal['id'] for goal in goals])
            for goal in goals:
                self.assertIn(f"- {goal['id']}: {in_frame(goal, frame)}", note.splitlines(), (frame, goal['id']))
            for other in OTHER:
                if other != frame:
                    self.assertNotIn(goals[1]['titles'][other], note)
            self.assertEqual([row['title'] for row in saved['goals']], [in_frame(goal, frame) for goal in goals])
            self.assertTrue(mark.call_args.kwargs['noted']); self.assertFalse(mark.call_args.kwargs['done'])

    def test_every_lever_hand_and_number_the_message_names_is_real(self):
        data = manifest()
        text = '\n'.join([goal['title'] for goal in data['goals']]
                         + [title for goal in data['goals'] for title in (goal.get('titles') or {}).values()])
        core, harness = code(DESK.parent / 'helene/core'), code(DESK / 'localharness')
        agent = (DESK.parent / 'helene/core/agent.py').read_text(encoding='utf-8')
        knobs = port_knobs()
        title = {goal['id']: goal['title'] for goal in data['goals']}
        found = self.found

        # A lever the message names is read by the code; the two tape levers are no longer set by the product.
        levers = sorted(set(re.findall(r'PRAXIS_[A-Z0-9_]+', text)))
        self.assertTrue(levers)
        for lever in levers:
            found('["\']' + re.escape(lever) + '["\']', core + harness, lever)
        for lever in ('PRAXIS_GROUP_TAPE_CHARS', 'PRAXIS_TAPE_CHARS'):
            self.assertNotIn(lever, knobs)
            self.assertIn(lever, title['room_tape'])
        self.assertEqual((knobs.get('PRAXIS_FRAME_INDEX_BODY'), knobs.get('PRAXIS_DOSSIER_FRAME_CHARS')), ('on', '0'))
        found(r'environ\.get\("PRAXIS_FRAME_INDEX_BODY", "off"\)', agent, 'кадр: прежнее значение рычага')
        found(r'^DOSSIER_FRAME_CHARS = 6000$', agent, 'кадр: прежний предел досье')
        self.assertIn('`PRAXIS_FRAME_INDEX_BODY: "off"`', title['frame_scope'])
        self.assertIn('`PRAXIS_DOSSIER_FRAME_CHARS: "6000"`', title['frame_scope'])
        found(r'^LEVER = "PRAXIS_ROOM_ORIENTATION"$', harness, 'ориентир в комнате')
        found(r'^LEVER = "PRAXIS_SELF_LIBRARY"$', core, 'карта тела и каталог навыков')
        for switch in ('PRAXIS_SELF_LIBRARY', 'PRAXIS_ROOM_ORIENTATION'):
            found(r'environ\.get\(LEVER, "on"\)', core + harness, switch)
        for switch in ('PRAXIS_SELF_LIBRARY', 'PRAXIS_ROOM_ORIENTATION'):
            self.assertIn(f'`{switch}: "off"`', text)

        # The library: eight sections; the orientation: five neighbouring topics and a real hand.
        self.assertEqual(len(re.findall(r'"selfmap\.[a-z]+",', core)), 8)
        found(r'^PREVIEW_TOPICS = 5\b', harness, 'ориентир: число соседних тем')
        self.assertIn('восемь разделов', title['self_library']); self.assertIn('до пяти соседних тем', title['room_orientation'])
        found(r"'read_other_chat':\s*tool_", agent, 'рука read_other_chat')
        self.assertIn('`read_other_chat`', title['room_orientation'])

        # The fold hand: its arguments, their default and their bounds are the ones the message states.
        fold = memory_compact()
        schema = fold['schema']
        self.assertEqual((schema['source_kind']['enum'], schema['budget_chars']['minimum'], schema['budget_chars']['maximum']),
                         (['auto', 'hot'], 1, 96000))
        self.assertEqual((fold['defaults']['source_kind'], fold['defaults']['budget_chars']), ('auto', 48000))
        for named in ('`memory_compact`', '`source_kind`', '`budget_chars`', '96000', '48000'):
            self.assertIn(named, title['memory_fold'], named)

        # The tape: 5500 is the core's own default of a private chat without the owner.
        found(r'getenv\("PRAXIS_TAPE_CHARS", "5500"\)', core, 'лента: 5500')
        self.assertIn('5500', title['room_tape'])

        # Stock skills in four languages; the scroll fix has its own stand.
        for kit in ('soul', 'soul.en', 'soul.fr', 'soul.zh'):
            self.assertTrue((DESK / 'resources' / kit / 'skills/INDEX.md').is_file(), kit)
        self.assertTrue((DESK / 'app/test/scroller-quiet-remeasure.test.mjs').is_file() and (DESK / 'ui-kit/feed/scroller.ts').is_file())

    def test_glm54_image_support_in_both_twins(self):
        goal = next(g for g in manifest()['goals'] if g['id'] == 'vision_glm54')
        for frame in fl.LANGUAGES:
            self.assertIn('glm-5.4', in_frame(goal, frame), frame)
        # Importing `llm` twice would exercise the same cached module.
        for twin in ('helene/core/llm.py', 'praxis/llm.py'):
            with self.subTest(twin=twin):
                accepts_images = runpy.run_path(str(DESK.parent / twin))['accepts_images']
                self.assertIs(accepts_images(model='glm-5.4'), True)
                self.assertIs(accepts_images(model='glm-5.3'), False)
                self.assertIs(accepts_images(model='glm-5.4-text-only'), False)


if __name__ == '__main__':
    unittest.main()
