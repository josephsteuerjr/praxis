"""The agent's own library stands in every turn: map, skill catalog, and a map that names real paths.

Owner's word of 3 December 2026: awareness of self on Hélène is to be as close to Praxis as
possible. No provider, no process control, no writes outside temporary folders.

The adversarial review of the same day added the guards: nothing about the library may fail a
turn (an older catalog, an unreadable folder, a builder that raises), the owner can switch it
off, a purpose is one bounded row, a linked INDEX is never read through, and the shadow frame
does not carry the catalog twice or a line that is no longer true.
"""
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest
import types
from unittest.mock import patch

import agent  # noqa: E402 — at import: the fence snapshots the environment per test
import ast
import capabilities
import inspect
import frame_language
import frame_shadow
import memory_life
import resident_skills
import runs_prune
import social_pulse
import frame_trace
import self_map
import skill_navigation
from edition_test_app import app_root

CORE = Path(__file__).resolve().parent
APP = app_root()
RESOURCES = APP / 'resources'
HARNESS = APP / 'localharness'
HAND = re.compile(r'[a-z][a-z0-9_]*')
#: Lower-case backticked words of the map that are not hands: config keys, task kinds, modes.
NOT_HANDS = {'main', 'status', 'explain', 'owner', 'listed', 'any', 'off', 'env', 'prepare', 'fold', 'wake',
             'window', 'message', 'note', 'voice', 'shell', 'interactive', 'agent', 'model', 'telegram',
             'relay', 'sandbox', 'agent_mode', 'service', 'tree', 'phone', 'null', 'fold_offers', 'owner_id'}
#: Hands the harness installs at start (not in the core's TOOL_IMPL): module -> hand.
PRODUCT_HANDS = {'broker.py': 'broker_request', 'fence.py': 'mount_request', 'kit_proposals.py': 'review_kit',
                 'window_preferences.py': 'window_appearance', 'updates.py': 'update_request',
                 'legacy_update_tool.py': 'source_update'}


def harness_text(name):
    path = HARNESS / name
    return path.read_text(encoding='utf-8') if path.is_file() else None


def boot_knobs():
    # The product's PORT_DEFAULTS as a dict, read from its source (the harness is not importable here).
    source = harness_text('boot.py')
    if source is None:
        return None
    for node in ast.parse(source).body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == 'PORT_DEFAULTS' for target in targets):
                return ast.literal_eval(node.value)
    return None
TOKEN = re.compile(r"`([A-Za-z_][\w./<>*-]*)`")
DATA_ROOTS = ('memory/', 'soul/', 'workspace/', 'agents/', 'data/', 'tree/', 'app/')
PROGRAMME = ('localharness/', 'deskd/', 'miniapp/', 'mobile/')
LAYOUT = ('static/', 'core/', 'pyhands/', 'results/')


def tokens(text):
    return sorted(set(TOKEN.findall(text)))


def where(name):
    """The file or folder a map path stands for, or None when it is not a code path of this source."""
    if '*' in name or '<' in name or name in ('name.py', 'nom.py', 'helene.json'):
        return None                                   # a family named by pattern, an example, the installation's config
    if not name.endswith('.py') and '/' not in name:
        return None                                   # a hand, a lever, a word, a file of the data tree
    if name.startswith(DATA_ROOTS):
        return None                                   # lives in the agent's data tree at runtime
    if name.startswith(PROGRAMME) or name == 'resources/HELENE-MAP.md':
        return APP / name
    if name.startswith('desk/'):
        # Source-only addresses (the installer and desktop tests) are not
        # runtime app paths. Check them against the checkout when available.
        if source := os.getenv('HELENE_TEST_SOURCE_ROOT'):
            return Path(source) / name
        if APP.name == 'desk':
            return APP / name.removeprefix('desk/')
        return None
    if name in ('deskapp.py', 'python_app.py', 'python_tray.py'):
        return APP / name                            # the programme's entry modules
    if name in ('static/', 'miniapp/', 'mobile/', 'results/'):
        return None                                   # built at packaging, or present at runtime
    if name in ('core/', 'pyhands/'):
        return CORE / name
    return CORE / name                                # a module or file of the code root


def soul_at(root) -> Path:
    """A small authored tree: a constitution, one skill, and an INDEX that describes it."""
    soul = Path(root) / 'soul'
    (soul / 'skills').mkdir(parents=True)
    (soul / 'skills' / 'INDEX.md').write_text('# Skills\n\n| [mine](mine.md) | AUTHORED purpose |\n',
                                               encoding='utf-8')
    (soul / 'skills' / 'mine.md').write_text('# mine\n', encoding='utf-8')
    (soul / 'SOUL.md').write_text('# Constitution\n\nAUTHORED soul.\n', encoding='utf-8')
    return soul


def library_record(trace):
    """(included, reason) of the library in a captured trace, or None when it was not reported."""
    return next(((rec.included, rec.reason) for rec in trace._by_zone.get('persona', ())
                 if rec.name == 'persona.self_library'), None)


class SelfMap(unittest.TestCase):
    def test_every_language_has_the_whole_map_without_template_fields(self):
        self.assertEqual(self_map.SECTIONS, ("selfmap.read", "selfmap.turn", "selfmap.frame", "selfmap.memory",
                                             "selfmap.harness", "selfmap.hands", "selfmap.change", "selfmap.checks"))
        lengths = {}
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                whole = self_map.body_map()
                self.assertTrue(whole.startswith(frame_language.text('selfmap.head')))
                for key in self_map.SECTIONS:
                    section = frame_language.text(key)
                    self.assertIn(section, whole, key)
                    self.assertTrue(section.startswith('## '), key)
                    self.assertGreater(len(section), 500, key)
                    self.assertIsNone(re.search(r'[{}]', section), key)
                self.assertEqual(whole.count('\n## '), 8)
                self.assertNotIn('(карта тела: раздел', whole)
                if language != 'ru':
                    self.assertFalse(re.search('[А-Яа-яЁё]', whole), language)
                lengths[language] = len(whole)
        # The four maps describe the same body: no translation is a stub of another.
        smallest, largest = min(lengths.values()), max(lengths.values())
        self.assertGreater(smallest * 3, largest, lengths)

    def test_every_code_path_the_map_names_exists(self):
        named, checked = [], 0
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                named += tokens(self_map.body_map())
        for name in sorted(set(named)):
            target = where(name)
            if target is None:
                continue
            self.assertTrue(target.exists(), f'the map names {name}, but {target} does not exist')
            checked += 1
        self.assertGreater(checked, 60)

    def test_the_four_maps_name_the_same_code(self):
        code = set()
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                code.add(tuple(name for name in tokens(self_map.body_map()) if where(name) is not None))
        self.assertEqual(len(code), 1)

    def test_the_map_names_its_own_switches_and_the_tape_levers_truthfully(self):
        # The review of 3 December 2026: the first map said PRAXIS_TAPE_CHARS was the room
        # tape's ceiling. It holds a stranger's private chat only; rooms have their own lever.
        with frame_language.use('ru'):
            whole = self_map.body_map()
        for lever in ('PRAXIS_SELF_LIBRARY', 'PRAXIS_ROOM_ORIENTATION', 'PRAXIS_GROUP_TAPE_CHARS',
                      'PRAXIS_DOSSIER_FRAME_CHARS', 'PRAXIS_FRAME_INDEX_BODY'):
            self.assertIn(lever, whole, lever)
        self.assertIn('PRAXIS_LAST_N', whole)
        self.assertNotIn('`PRAXIS_TAPE_CHARS` (', whole, 'no claim that it bounds the room tape')
        levers = lambda text: sorted(set(re.findall(r'PRAXIS_[A-Z_0-9]+', text)))
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                other = self_map.body_map()
            self.assertEqual(levers(other), levers(whole), language)   # the same levers in every language

    def test_render_appends_the_disk_complete_catalog(self):
        with tempfile.TemporaryDirectory() as temporary:
            skills = Path(temporary) / 'skills'
            skills.mkdir()
            (skills / 'INDEX.md').write_text(
                '# Skills\n\n| Address | Purpose |\n|---|---|\n| [one](one.md) | AUTHORED purpose |\n'
                '| [missing](missing.md) | listed only |\n', encoding='utf-8')
            (skills / 'one.md').write_text('# one\n', encoding='utf-8')
            (skills / 'two.md').write_text('# two\n', encoding='utf-8')
            for language in frame_language.LANGUAGES:
                with frame_language.use(language):
                    text = self_map.render(skills)
                    head = frame_language.text('selfmap.head')
                    self.assertTrue(text.startswith(head))
                    self.assertIn(frame_language.text('selfmap.checks'), text)
                    self.assertIn('soul/skills/one.md', text)
                    self.assertIn('soul/skills/two.md', text)
                    self.assertIn('AUTHORED purpose', text)
                    self.assertIn('soul/skills/missing.md', text)
                    self.assertIn(frame_language.text('skills.no_purpose'), text)
                    self.assertIn(frame_language.text('skills.orphan_row', title='missing',
                                                        path='soul/skills/missing.md'), text)
                    self.assertNotIn('# one\n', text)           # the catalog is a pointer, not a body
                    self.assertNotIn('# two\n', text)
                    # A skills folder that is not there leaves the map whole and says nothing false.
                    self.assertEqual(self_map.render(Path(temporary) / 'absent'), self_map.body_map())
            with patch.dict(os.environ, {self_map.LEVER: 'off'}):
                self.assertEqual(self_map.render(skills), '')
                self.assertEqual(self_map.render(Path(temporary) / 'absent'), '')

    def test_stock_skills_are_all_listed_in_every_language(self):
        stock = RESOURCES / 'soul' / 'skills'
        if not stock.is_dir():
            self.skipTest('stock skills are not part of this tree')
        expected = {p.stem for p in stock.glob('*.md') if p.name != 'INDEX.md'}
        self.assertGreater(len(expected), 50)
        with tempfile.TemporaryDirectory() as temporary:
            for language in frame_language.LANGUAGES:
                root = Path(temporary) / language
                shutil.copytree(stock, root)
                if language != 'ru':
                    shutil.copytree(RESOURCES / ('soul.' + language) / 'skills', root, dirs_exist_ok=True)
                with frame_language.use(language):
                    text = self_map.render(root)
                catalog = text.split(frame_language.text('skills.navigation'))[-1]
                for name in sorted(expected):
                    self.assertIn(f'soul/skills/{name}.md', catalog, (language, name))
                if language != 'ru':
                    self.assertFalse(re.search('[А-Яа-яЁё]', catalog), language)

    def test_persona_carries_the_library_for_any_audience(self):
        self.assertIn('persona.self_library', frame_trace.SYSTEM_ROSTER)
        with tempfile.TemporaryDirectory() as temporary:
            soul = Path(temporary) / 'soul'
            (soul / 'skills').mkdir(parents=True)
            (soul / 'skills' / 'INDEX.md').write_text('# Skills\n', encoding='utf-8')
            (soul / 'skills' / 'mine.md').write_text('# mine\n', encoding='utf-8')
            (soul / 'SOUL.md').write_text('# Constitution\n\nAUTHORED soul.\n', encoding='utf-8')
            with patch.object(agent, 'SOUL_DIR', soul), patch.object(agent, 'SKILLS_DIR', soul / 'skills'):
                for language in frame_language.LANGUAGES:
                    with frame_language.use(language):
                        persona = agent._persona_text()
                        self.assertIn('AUTHORED soul.', persona)
                        self.assertIn(frame_language.text('selfmap.head'), persona, language)
                        self.assertIn(frame_language.text('selfmap.checks'), persona, language)
                        self.assertIn('soul/skills/mine.md', persona)
                        owner = agent._build_prompt_parts(ctx=agent.ChannelContext(chat_id='1', is_dm=True,
                                                                                   owner=True, known=True))[0]
                        guest = agent._build_prompt_parts(ctx=agent.ChannelContext(chat_id='-1001', is_dm=False,
                                                                                   owner=False, known=False))[0]
                        self.assertEqual(owner, persona)
                        self.assertEqual(guest, persona)

    def test_the_owner_can_switch_the_library_off_and_the_trace_names_the_reason(self):
        previous = frame_trace.set_mode('on')
        self.addCleanup(frame_trace.set_mode, previous)
        with tempfile.TemporaryDirectory() as temporary:
            soul = soul_at(temporary)
            with patch.object(agent, 'SOUL_DIR', soul), patch.object(agent, 'SKILLS_DIR', soul / 'skills'), \
                    frame_language.use('ru'):
                with patch.dict(os.environ, {self_map.LEVER: 'off'}):
                    with frame_trace.capture() as trace:
                        persona = agent._persona_text()
                    self.assertIn('AUTHORED soul.', persona, 'the constitution stays')
                    self.assertNotIn(frame_language.text('selfmap.head'), persona)
                    self.assertNotIn('soul/skills/mine.md', persona)
                    self.assertEqual(library_record(trace), (False, 'lever'))
                with frame_trace.capture() as trace:
                    persona = agent._persona_text()
                self.assertEqual(library_record(trace), (True, ''))
                self.assertIn('soul/skills/mine.md', persona)
                for value in ('0', 'false', 'no', 'OFF'):
                    with patch.dict(os.environ, {self_map.LEVER: value}):
                        self.assertFalse(self_map.enabled(), value)
                for value in ('', 'on', 'anything else'):
                    with patch.dict(os.environ, {self_map.LEVER: value}):
                        self.assertTrue(self_map.enabled(), value)

    def test_an_older_catalog_without_the_map_keeps_the_turn_and_says_nothing_false(self):
        real = frame_language.text

        def without(*missing):
            def text(key, **values):
                if key in missing:
                    raise KeyError(key)
                return real(key, **values)
            return text

        with tempfile.TemporaryDirectory() as temporary:
            soul = soul_at(temporary)
            with patch.object(agent, 'SOUL_DIR', soul), patch.object(agent, 'SKILLS_DIR', soul / 'skills'), \
                    frame_language.use('ru'):
                with patch.object(frame_language, 'text', without('selfmap.head')), \
                        self.assertLogs(self_map.log, level='WARNING') as named:
                    persona = agent._persona_text()          # a turn is never failed by the map
                self.assertIn('AUTHORED soul.', persona)
                self.assertNotIn(frame_language.text('selfmap.checks'), persona)
                self.assertIn('AUTHORED purpose', persona, 'the catalog does not depend on the map')
                self.assertTrue(any('selfmap.head' in row.getMessage() for row in named.records))
                change, memory = real('selfmap.change'), real('selfmap.memory')
                with patch.object(frame_language, 'text', without('selfmap.memory')):
                    persona = agent._persona_text()
                self.assertNotIn(memory, persona)
                self.assertIn(change, persona, 'the map goes on past the section this catalog lacks')
                with patch.object(skill_navigation, 'owner_map', side_effect=RuntimeError('fixture')), \
                        self.assertLogs(self_map.log, level='WARNING'):
                    persona = agent._persona_text()
                self.assertIn(frame_language.text('selfmap.head'), persona)
                self.assertNotIn('soul/skills/mine.md', persona, 'a catalog that cannot be built is left out')
                real_is_dir = Path.is_dir

                def denied(path):
                    if path == soul / 'skills':
                        raise PermissionError(13, 'denied')
                    return real_is_dir(path)

                with patch.object(Path, 'is_dir', denied), self.assertLogs(self_map.log, level='WARNING'):
                    self.assertEqual(self_map.catalog(soul / 'skills'), '')
                self.assertEqual(self_map.catalog(soul / 'skills' / 'absent'), '', 'no folder: nothing to say')

    def test_nothing_to_show_and_a_builder_that_raises_are_reported_not_raised(self):
        previous = frame_trace.set_mode('on')
        self.addCleanup(frame_trace.set_mode, previous)
        real = frame_language.text

        def older(key, **values):
            if key.startswith('selfmap.'):
                raise KeyError(key)
            return real(key, **values)

        with tempfile.TemporaryDirectory() as temporary:
            soul = soul_at(temporary)
            with patch.object(agent, 'SOUL_DIR', soul), frame_language.use('ru'):
                with patch.object(agent, 'SKILLS_DIR', soul / 'absent'), \
                        patch.object(frame_language, 'text', older), frame_trace.capture() as trace:
                    persona = agent._persona_text()
                self.assertIn('AUTHORED soul.', persona)
                self.assertEqual(library_record(trace), (False, 'empty'), 'no map, no catalog: named as empty')
                with patch.object(agent, 'SKILLS_DIR', soul / 'skills'), \
                        patch.object(self_map, 'render', side_effect=RuntimeError('fixture')), \
                        self.assertLogs(agent.log, level='WARNING') as named, frame_trace.capture() as trace:
                    persona = agent._persona_text()
                self.assertIn('AUTHORED soul.', persona, 'the turn goes on without the library')
                self.assertEqual(library_record(trace), (False, 'error'))
                self.assertTrue(any('своя библиотека не собралась' in row.getMessage() for row in named.records))

    def test_a_purpose_is_one_row_and_travels_whole(self):
        # The owner's word of 3 December 2026: «потолки не резать». A ceiling of 300 characters stood
        # here for a few hours (the adversarial review asked for one) and is gone by his decision;
        # context modes may come later, a silent cut does not.
        self.assertFalse(hasattr(capabilities, 'PURPOSE_MAX_CHARS'), 'no ceiling on an authored purpose')
        long_purpose = ('purpose word ' * 1000).strip()          # 12 999 characters, one table row
        with tempfile.TemporaryDirectory() as temporary:
            skills = Path(temporary) / 'skills'
            skills.mkdir()
            for name in ('one', 'two', 'three'):
                (skills / (name + '.md')).write_text(f'# {name}\n', encoding='utf-8')
            (skills / 'INDEX.md').write_text(
                '# Skills\n\n| Address | Purpose |\n|---|---|\n'
                + '| [one](one.md) | ' + long_purpose + ' |\n'
                + '| [two](two.md) | |\n'
                + '| [three](three.md) | the purpose of three |\n'
                + '| [one](one.md) | a later duplicate row |\n', encoding='utf-8')
            with frame_language.use('ru'):
                rows = capabilities.navigation_rows(skills / 'INDEX.md')
            self.assertEqual(len(rows), 3)
            by_skill = {row.split(' · ')[0].removeprefix('- '): row for row in rows}
            self.assertEqual(sorted(by_skill), ['one', 'three', 'two'])
            one, two, three = by_skill['one'], by_skill['two'], by_skill['three']
            self.assertEqual(one, '- one · soul/skills/one.md — ' + long_purpose, one[-40:])
            self.assertTrue(two.endswith('soul/skills/two.md — ' + frame_language.text('skills.no_purpose')), two)
            self.assertTrue(three.endswith('— the purpose of three'), three)
            for row in rows:
                self.assertNotIn('\n', row, 'a purpose is one row')

    def test_a_linked_index_is_never_read_through(self):
        with tempfile.TemporaryDirectory() as temporary:
            skills = Path(temporary) / 'skills'
            skills.mkdir()
            outside = Path(temporary) / 'outside.md'
            outside.write_text('# Skills\n\n| [mine](mine.md) | REPLACED purpose from outside |\n',
                               encoding='utf-8')
            (skills / 'mine.md').write_text('# mine\n', encoding='utf-8')
            try:
                os.symlink(outside, skills / 'INDEX.md')
            except (OSError, NotImplementedError, AttributeError) as exc:
                self.skipTest(f'a link cannot be made here: {type(exc).__name__}')
            self.assertTrue((skills / 'INDEX.md').is_symlink())
            with frame_language.use('ru'):
                text = skill_navigation.owner_map(skills / 'INDEX.md')
                self.assertIn(frame_language.text('skills.index_symlinked'), text)
                self.assertNotIn('REPLACED purpose', text, 'an external table does not replace authored purposes')
                self.assertIn('soul/skills/mine.md', text, 'the skills on disk are still named')
                self.assertIn(frame_language.text('skills.purpose_not_read'), text)
                listed = text.split("\n")[1:]
                self.assertEqual(len(listed), 1, text)
                self.assertFalse(any('soul/skills/INDEX.md' in row for row in listed),
                                 'the link itself is not a skill')
            # A real file is read as before.
            (skills / 'INDEX.md').unlink()
            shutil.copy(outside, skills / 'INDEX.md')
            with frame_language.use('ru'):
                self.assertIn('REPLACED purpose', skill_navigation.owner_map(skills / 'INDEX.md'))
            (skills / 'INDEX.md').write_text('# Skills\n\n| [mine](mine.md) | AUTHORED purpose |\n',
                                             encoding='utf-8')
            with frame_language.use('ru'):
                rows = capabilities.navigation_rows(skills / 'INDEX.md')
                self.assertEqual(len(rows), 1)
                self.assertTrue(rows[0].endswith('— AUTHORED purpose'))
                self.assertTrue(capabilities.navigation_rows(skills / 'INDEX.md', unread='not read')[0]
                                .endswith('— not read'))

    def test_shadow_frame_carries_the_catalog_once_and_no_line_that_is_no_longer_true(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / 'memory').mkdir()
            (base / 'memory' / 'INDEX.md').write_text('# Index\n\nAUTHORED index body\n', encoding='utf-8')
            (base / 'memory' / 'people').mkdir()
            soul_at(base)
            other = types.SimpleNamespace(chat_id='177')
            with patch.object(frame_shadow, 'BASE', base), frame_language.use('ru'):
                with patch.dict(os.environ, {self_map.LEVER: 'on'}):
                    constitution = frame_shadow._zone_k(soul='# Constitution\n', voice='')
                    owner = frame_shadow._block_memory_index('owner')
                    guest = frame_shadow._block_memory_index('other', other)
                    self.assertIn('AUTHORED purpose', constitution, 'the library stands in the shadow persona')
                    self.assertNotIn('AUTHORED purpose', owner, 'and is not repeated in the memory block')
                    self.assertIn('AUTHORED index body', owner)
                    self.assertNotIn('имена вне owner-потока не приводятся', guest,
                                     'while the catalog stands for every audience, this line would be false')
                    self.assertNotIn('AUTHORED purpose', guest)
                with patch.dict(os.environ, {self_map.LEVER: 'off'}):
                    constitution = frame_shadow._zone_k(soul='# Constitution\n', voice='')
                    owner = frame_shadow._block_memory_index('owner')
                    guest = frame_shadow._block_memory_index('other', other)
                    self.assertNotIn('AUTHORED purpose', constitution)
                    self.assertIn('AUTHORED purpose', owner, 'the library off: the old locator returns to the owner')
                    self.assertIn('имена вне owner-потока не приводятся', guest)
                    self.assertNotIn('AUTHORED purpose', guest)
                with patch.object(self_map, 'render', side_effect=RuntimeError('fixture')):
                    self.assertTrue(frame_shadow._zone_k(soul='# Constitution\n', voice='')
                                    .startswith('# Constitution\n'))

    def test_memory_map_body_does_not_depend_on_the_audience(self):
        import inspect
        self.assertNotIn('owner_audience', inspect.signature(agent._memory_navigation_hint).parameters)
        with tempfile.TemporaryDirectory() as temporary:
            index = Path(temporary) / 'INDEX.md'
            index.write_text('# Index\n\nAUTHORED navigation\n', encoding='utf-8')
            with patch.object(agent, 'INDEX_MD', index), patch.dict(os.environ, {'PRAXIS_FRAME_INDEX_BODY': 'on'}):
                self.assertIn('AUTHORED navigation', agent._memory_navigation_hint())
            with patch.object(agent, 'INDEX_MD', index), patch.dict(os.environ, {'PRAXIS_FRAME_INDEX_BODY': 'off'}):
                self.assertNotIn('AUTHORED navigation', agent._memory_navigation_hint())
            with patch.object(agent, 'INDEX_MD', index), patch.dict(os.environ, {'PRAXIS_FRAME_INDEX_BODY': 'on'}):
                big = Path(temporary) / 'big.md'
                big.write_text('x' * 7000, encoding='utf-8')
                with patch.object(agent, 'INDEX_MD', big):
                    self.assertNotIn('x' * 7000, agent._memory_navigation_hint())
            # The lever carries the body as evidence, never as system authority, for any audience.
            with patch.object(agent, 'INDEX_MD', index), patch.dict(os.environ, {'PRAXIS_FRAME_INDEX_BODY': 'on'}):
                for ctx in (agent.ChannelContext(chat_id='1', is_dm=True, owner=True, known=True),
                            agent.ChannelContext(chat_id='-1001', is_dm=False, owner=False, known=False)):
                    persona, system, evidence = agent._build_prompt_parts(ctx=ctx)
                    self.assertIn('AUTHORED navigation', evidence)
                    self.assertNotIn('AUTHORED navigation', persona + system)
            with patch.object(agent, 'INDEX_MD', index), patch.dict(os.environ, {'PRAXIS_FRAME_INDEX_BODY': 'off'}):
                persona, system, evidence = agent._build_prompt_parts(ctx=agent.ChannelContext(
                    chat_id='1', is_dm=True, owner=True, known=True))
                self.assertNotIn('AUTHORED navigation', persona + system + evidence,
                                 'the core default is unchanged: the body stays out of every zone')

    def test_the_map_does_not_repeat_the_constitution(self):
        # The owner's word of 3 December 2026: slim the map exactly so that it does not duplicate the
        # constitution, and keep it detailed. No 40-character stretch of the stock constitution may
        # appear in the map of the same language.
        norm = lambda value: re.sub(r'\s+', ' ', value)
        size = 40
        for language in frame_language.LANGUAGES:
            constitution = RESOURCES / ('SOUL.md' if language == 'ru' else f'SOUL.{language}.md')
            if not constitution.is_file():
                self.skipTest('the stock constitution is not part of this tree')
            text = norm(constitution.read_text(encoding='utf-8'))
            with frame_language.use(language):
                whole = norm(self_map.body_map())
            repeats = {text[n:n + size].strip() for n in range(len(text) - size + 1)
                       if text[n:n + size] in whole}
            self.assertEqual(sorted(repeats), [], language)

    def test_every_hand_the_map_names_is_a_real_hand(self):
        named = set()
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                named |= set(tokens(self_map.body_map()))
        hands = {name for name in named if HAND.fullmatch(name)} - NOT_HANDS
        self.assertGreater(len(hands), 60, len(hands))
        # A lower-case word of the map is a hand, or a function of the agent that builds the frame.
        missing = sorted(name for name in hands
                         if name not in agent.TOOL_IMPL and not callable(getattr(agent, name, None)))
        known = set()
        for module, hand in PRODUCT_HANDS.items():
            source = harness_text(module)
            if source is not None and ('"' + hand + '"' in source or "'" + hand + "'" in source):
                known.add(hand)
        self.assertEqual(sorted(known), sorted(PRODUCT_HANDS.values()))
        self.assertEqual([name for name in missing if name not in known], [])

    def test_the_numbers_in_the_map_are_the_defaults_of_the_code(self):
        # The map states defaults. Each stated number is read here from the code that owns it: when
        # a default moves, this test turns red and the map is corrected in four languages.
        knobs = boot_knobs()
        if knobs is None:
            self.skipTest('the harness is not part of this tree')
        runner, owner_context, broker, reflection = (harness_text(name) for name in
                                                     ('runner.py', 'owner_context.py', 'broker.py', 'reflection.py'))
        agent_source = Path(agent.__file__).read_text(encoding='utf-8')
        runs_source = Path(runs_prune.__file__).read_text(encoding='utf-8')
        facts = [
            ('23 product levers', len(knobs) == 23),
            ('80', knobs['PRAXIS_LAST_N'] == '80'),
            ('5500', memory_life.TAPE_CHARS == 5500),
            ('a room tape without a character ceiling', memory_life.GROUP_TAPE_CHARS == 0),
            ('250', memory_life.HOT_HI == 250), ('300', memory_life.HOT_HARD_HI == 300),
            ('40000', memory_life.HOT_TOKEN_CAP == 40000),
            ('400', memory_life.GROUP_HOT_HI == 400), ('500', memory_life.GROUP_HOT_HARD_HI == 500),
            ('64000', memory_life.GROUP_HOT_TOKEN_CAP == 64000),
            ('600', 'DEFAULT_MESSAGES = 600' in owner_context),
            ('128000', 'DEFAULT_CHARS = 128_000' in owner_context),
            ('the token cap of the owner profile', '_number(raw.get("tokens"), 40_000' in owner_context),
            ('48000', inspect.signature(agent.tool_memory_compact).parameters['budget_chars'].default == 48000),
            ('96000', agent.MEMORY_COMPACT_TOOL['input_schema']['properties']['budget_chars']['maximum'] == 96000),
            ('6000', 'PRAXIS_FRAME_INDEX_MAX", "6000"' in agent_source),
            # The resident parts ship in full: no ceiling unless a number is set (the core since 22.11).
            ('no ceiling for the resident parts', resident_skills.DEFAULT_MAX_CHARS == 0),
            ('45', 'resume_at > 45' in runner),
            ('30', '_ALARM_EVERY_SEC = 30.0' in runner),
            ('once a second', '_POLL_SEC = 1.0' in runner),
            ('20', 'PRAXIS_SLEEP_IDLE_MIN", "20"' in runner),
            ('4-6', "PRAXIS_SLEEP_WINDOW', '4-6'" in reflection),
            ('once an hour', social_pulse.interval_hours() == 1.0),
            ('7', 'PRAXIS_RUNS_RAW_DAYS", "7"' in runs_source),
            ('60', 'PRAXIS_RUNS_ARTIFACTS_DAYS", "60"' in runs_source),
            ('ten minutes', 'ASK_STALE_SEC = 10 * 60' in broker),
        ]
        self.assertEqual([label for label, holds in facts if not holds], [])
        self.assertEqual(knobs['PRAXIS_DOSSIER_FRAME_CHARS'], '0')
        self.assertEqual(knobs['PRAXIS_CONTEXT_BUDGET'], '0')
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                whole = self_map.body_map()
            for number in (str(len(knobs)), '80', '5 500', '6000', '40 000', '64 000', '128 000', '48 000', '96 000', '45', '20'):
                self.assertIn(number, whole, (language, number))


if __name__ == '__main__':
    unittest.main()
