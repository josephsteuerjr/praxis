"""Edition authoring: real synthetic files, offline, no global Git mutations."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent
import capabilities
import frame_language
import frame_measure
import frame_serve
import frame_shadow
import skill_writer


class SkillEdition(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.soul = self.base / 'soul'
        self.skills = self.soul / 'skills'
        self.skills.mkdir(parents=True)
        (self.soul / 'SOUL.md').write_bytes(b'SOUL')
        (self.soul / 'VOICE.md').write_bytes(b'VOICE')
        self.enterContext(patch.dict(os.environ, HELENE_SKILLS_KIT_ROOT='', PRAXIS_SELF_LIBRARY='on',
                                     PRAXIS_RESIDENT_SKILLS_MAX='0', PRAXIS_OWNER_ID='101',
                                     PRAXIS_FRAME_V6='serve', PRAXIS_FRAME_V6_STREAMS='dm-101'))
        self.enterContext(patch.multiple(agent, BASE=self.base, SOUL_DIR=self.soul, SKILLS_DIR=self.skills))
        self.enterContext(patch.object(frame_shadow, 'BASE', self.base))
        self.enterContext(patch.object(agent, '_reindex'))
        self.enterContext(patch.object(agent.selfgit, 'tracked_paths', side_effect=set))
        self.save = self.enterContext(patch.object(agent.selfgit, 'snapshot_paths', return_value=None))
        self.write = agent.TOOL_IMPL['write_skill']

    def test_localized_policy_and_deletion_evidence_are_independent_of_ui(self):
        purpose, trigger = 'Literal {name} 中文', 'Французский $&'
        for code in frame_language.LANGUAGES:
            settings = {'lang': 'ru' if code != 'ru' else 'en', 'agent': {'frame_language': code}}
            with self.subTest(code=code), patch.object(frame_language, 'settings', return_value=settings):
                self.write(name=code, content='BODY', purpose=purpose, trigger=trigger,
                           domains=['chat', 'wake'], resident='RULE')
                index = self.skills / 'INDEX.md'
                self.assertIn(frame_language.text('skills.navigation_rule', purpose=purpose,
                              trigger=trigger, domains='chat, wake'), capabilities.skill_navigation(index))
                raw = self.write(name=code, domains=[]).rsplit('\n', 1)[-1]
                files = {row['path']: row for row in json.loads(raw)['files']}
                path = f'soul/skills/{code}/resident.md'
                self.assertIsNone(files[path]['after_sha256'])
                self.assertEqual(files[path]['before_sha256'], hashlib.sha256(b'RULE\n').hexdigest())
                self.assertEqual(set(self.save.call_args.args[0]), set(files))
                self.assertIn(frame_language.text('skills.navigation_rule', purpose=purpose, trigger=trigger,
                              domains=frame_language.text('skills.residency_off')), capabilities.skill_navigation(index))
                with patch.object(skill_writer, '_publish', side_effect=PermissionError):
                    result = self.write(name=code, content='NEW')
                self.assertEqual(result, frame_language.text('skills.write_failed', error_type='PermissionError'))

    def test_only_an_actual_legacy_rule_can_recover_a_missing_body_without_metadata(self):
        folder = self.skills / 'sample'
        folder.mkdir()
        for data in (b'', b'   \n'):
            (folder / 'resident.md').write_bytes(data)
            self.write(name='sample', content='BODY')
            self.assertFalse((self.skills / 'sample.md').exists())
        (folder / 'resident.md').write_bytes(b'RULE')
        (folder / 'skill.json').write_bytes(b'{')
        self.write(name='sample', content='BODY')
        self.assertFalse((self.skills / 'sample.md').exists())
        self.assertEqual((folder / 'skill.json').read_bytes(), b'{')
        self.save.assert_not_called()

    def test_owner_locator_follows_turn_not_fresh_memory_with_library_off(self):
        self.enterContext(patch.dict(os.environ, PRAXIS_SELF_LIBRARY='off'))
        ctx = agent.ChannelContext(chat_id=101, owner=True)
        memory = self.base / 'memory' / 'INDEX.md'
        self.write(name='sample', content='BODY', purpose='EARLY PURPOSE', trigger='Read',
                   domains=['chat'], resident='EARLY RULE')
        memory.write_bytes(b'EARLY MEMORY')

        def select():
            served, receipt = frame_serve.select(system=live, messages=[], tools=[])
            self.assertEqual(receipt['status'], 'served')
            return served

        with frame_shadow.capture_k() as capture:
            live = agent._persona_text(ctx)
        with frame_serve.bind(system=live, ctx=ctx, dynamic='transport', frozen_k=capture[0]):
            first = select()
            self.write(name='sample', domains=['wake'], purpose='LATE PURPOSE')
            memory.write_bytes(b'LATE MEMORY')
            second = select()
        self.assertIn('EARLY MEMORY', first)
        self.assertIn('LATE MEMORY', second)
        for served in (first, second):
            self.assertIn('EARLY RULE', served)
            self.assertIn('EARLY PURPOSE', served)
            self.assertNotIn('LATE PURPOSE', served)
        with frame_shadow.capture_k() as capture:
            live = agent._persona_text(ctx)
        with frame_serve.bind(system=live, ctx=ctx, dynamic='transport', frozen_k=capture[0]):
            later = select()
        self.assertNotIn('EARLY RULE', later)
        self.assertIn('LATE PURPOSE', later)

    def test_capture_does_not_reconstruct_a_changed_skill_or_hide_a_changed_voice(self):
        ctx = agent.ChannelContext(chat_id=101, owner=True)
        self.write(name='sample', content='BODY', purpose='Purpose', trigger='Read',
                   domains=['chat'], resident='EARLY RULE')
        with frame_shadow.capture_k() as capture:
            live = agent._persona_text(ctx)
        self.write(name='sample', resident='LATE RULE')
        with frame_serve.bind(system=live, ctx=ctx, dynamic='transport', frozen_k=capture[0]):
            with patch.object(frame_shadow, '_zone_e_current', return_value='fresh'):
                served, receipt = frame_serve.select(system=live, messages=[], tools=[])
            self.assertEqual(receipt['status'], 'served')
            self.assertIn('EARLY RULE', served)
            self.assertNotIn('LATE RULE', served)
            assemble = frame_measure.assemble
            def drift(**kwargs):
                (self.soul / 'VOICE.md').write_bytes(b'VOI')
                return assemble(**kwargs)
            with patch.object(frame_measure, 'assemble', side_effect=drift), \
                    patch.object(frame_shadow, '_zone_e_current', return_value='fresh'):
                fallback, receipt = frame_serve.select(system=live, messages=[], tools=[])
            self.assertEqual(receipt['status'], 'fallback')
            self.assertIs(fallback, live)
            with patch.object(frame_measure, 'assemble') as build:
                fallback, receipt = frame_serve.select(system=live, messages=[], tools=[])
            build.assert_not_called()
            self.assertIs(fallback, live)
