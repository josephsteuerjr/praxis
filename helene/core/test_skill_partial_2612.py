"""Edition writes: omitted fields, localized receipts and next-turn instructions."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent
import capabilities
import frame_language
import llm
import resident_skills
import run_context
import skill_writer
import tool_language
import tool_report
import windows_mcp_tools


class PartialSkill(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.skills = self.base / 'soul/skills'
        self.skills.mkdir(parents=True)
        for key, value in [('BASE', self.base), ('SOUL_DIR', self.base / 'soul'), ('SKILLS_DIR', self.skills)]:
            self.enterContext(patch.object(agent, key, value))
        self.enterContext(patch.dict(os.environ, HELENE_SKILLS_KIT_ROOT='', PRAXIS_RESIDENT_SKILLS_MAX='0'))
        self.reindex = self.enterContext(patch.object(agent, '_reindex'))
        self.snapshot = self.enterContext(patch.object(agent.selfgit, 'snapshot_paths', return_value=None))
        self.enterContext(patch.object(agent.selfgit, 'tracked_paths', side_effect=set))
        self.paths = skill_writer._paths(self.skills, 'sample')
        self.write(content='FULL 語', purpose='Useful', trigger='Before acting',
                   domains=['work'], resident='SHORT 日本語')
        self.reindex.reset_mock()
        self.snapshot.reset_mock()

    def write(self, *, name='sample', outcome='ok', **fields):
        slot = tool_report.new()
        token = tool_report.attach(slot)
        try:
            result = agent.TOOL_IMPL['write_skill'](name=name, **fields)
            self.assertEqual(slot['outcome'], outcome, result)
            return result
        finally:
            tool_report.detach(token)

    def files(self):
        return {key: path.read_bytes() for key, path in self.paths.items() if path.exists()}

    def test_schema_and_partial_call_in_every_frame_keep_authored_bytes(self):
        self.paths['body'].write_bytes(b'# FULL\r\n  spaces  \r\n')
        self.paths['resident'].write_bytes(b'  SHORT\r\n')
        metadata = json.loads(self.paths['metadata'].read_bytes())
        metadata.update(extra='do not discard', purpose='  Useful  ')
        self.paths['metadata'].write_bytes(json.dumps(metadata).encode())
        material = self.paths['resident'].with_name('sample.txt')
        material.write_bytes(b'MATERIAL')
        before = self.files()
        raw = agent.WRITE_SKILL_TOOL
        self.assertEqual(tool_language.coverage([raw], names=['write_skill'])['stale'], [])
        for lang, domain in zip(frame_language.LANGUAGES, ['wake', 'group', 'chat', 'work'], strict=True):
            settings = {'lang': 'zh' if lang != 'zh' else 'ru', 'agent': {'frame_language': lang}}
            with patch.object(frame_language, 'settings', return_value=settings):
                tool, = tool_language.apply([raw])
                self.assertIn('domains=[]', tool['description'])
                self.assertEqual(tool['input_schema']['required'], ['name'])
                args = {'name': 'sample', 'domains': [domain]}
                windows_mcp_tools.validate(args, tool['input_schema'])
                strict = llm._openai_strict_schema(tool['input_schema'])
                windows_mcp_tools.validate({k: args.get(k) for k in strict['required']}, strict)
                result = self.write(**args)
                self.assertIn(frame_language.text('skills.write_resident', domains=domain), result)
                self.assertEqual([key for key, data in before.items() if self.paths[key].read_bytes() != data], ['metadata'])
                current = json.loads(self.paths['metadata'].read_bytes())
                self.assertEqual(current, dict(metadata, domains=[domain]))
                for situation in resident_skills.DOMAINS:
                    frame, _ = resident_skills.render(self.skills, domain=situation)
                    self.assertEqual('SHORT' in frame, situation == domain)
        self.assertEqual(material.read_bytes(), b'MATERIAL')
        self.reindex.assert_not_called()

    def test_trigger_only_keeps_crlf_and_the_next_bullet(self):
        index = self.paths['index']
        for original, expected in [('- [My skill](sample.md)', '- [My skill](sample.md) — NEW'),
                                   ('| [My skill](sample.md) | old |', '| [My skill](sample.md) | NEW |')]:
            tail = '\r\n- [Other](other.md) — untouched\r\n'
            index.write_bytes((original + tail).encode())
            self.write(trigger='NEW')
            self.assertEqual(index.read_bytes(), (expected + tail).encode())
            self.assertIn('NEW', capabilities.skill_navigation(index))

    def test_removal_rollback_and_recovery_before_merge(self):
        before = self.files()
        publish = skill_writer._publish
        def interrupt(path, version):
            if path == self.paths['resident']:
                raise KeyboardInterrupt
            publish(path, version)
        with patch.object(skill_writer, '_publish', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.write(resident='')
        self.snapshot.assert_not_called()
        with skill_writer.reading(self.base / 'memory/.state') as state:
            self.assertEqual(state.slug, 'sample')
        self.write(purpose='After recovery')
        self.assertEqual(json.loads(self.paths['metadata'].read_bytes())['domains'], ['work'])
        self.assertEqual(self.paths['resident'].read_bytes(), before['resident'])
        for disable in ({'resident': ''}, {'domains': []}):
            self.write(**disable)
            self.assertFalse(self.paths['resident'].exists())
            self.assertEqual(json.loads(self.paths['metadata'].read_bytes())['domains'], [])
            self.assertEqual(self.paths['body'].read_bytes(), before['body'])
            self.write(resident='Again', domains=['work'])

    def test_invalid_changes_and_unreadable_metadata_are_not_destructive(self):
        before = self.files()
        for fields in ({'content': ''}, {'domains': ['chat', 'always']}, {'domains': ['work', 'work']},
                       {'domains': [], 'resident': 'rule'}, {'trigger': 'bad|trigger'}, {'purpose': 'two\u2028lines'},
                       {'name': 'new', 'domains': ['work']}, {'name': 'new', 'content': 'no metadata'}):
            self.write(**fields, outcome='refused')
            self.assertEqual(self.files(), before)
        self.assertFalse((self.skills / 'new.md').exists())
        self.paths['metadata'].write_bytes(b'{')
        broken = self.files()
        self.write(domains=['always'], outcome='refused')
        self.assertEqual(self.files(), broken)
        self.snapshot.assert_not_called()

    def test_structured_decode_failure_is_local_and_legacy_can_be_disabled(self):
        self.paths['resident'].write_bytes(b'BAD INSTRUCTION\xff')
        old = self.skills / 'legacy'
        old.mkdir()
        (old / 'resident.md').write_bytes(b'LEGACY')
        old.with_suffix('.md').write_bytes(b'PROCEDURE')
        rendered, rows = resident_skills.render(self.skills, domain='work')
        self.assertIn('LEGACY', rendered)
        self.assertNotIn('BAD INSTRUCTION', rendered)
        self.assertEqual(next(r for r in rows if r['slug'] == 'sample')['refused'], 'UnicodeDecodeError')
        self.write(name='legacy', content='REVISED')
        self.assertFalse((old / 'skill.json').exists())
        self.write(name='legacy', domains=[])
        self.assertFalse((old / 'resident.md').exists())
        self.assertIn(b'REVISED', old.with_suffix('.md').read_bytes())
        self.write(resident='')
        self.assertFalse(self.paths['resident'].exists())

    def test_translated_kit_must_not_restore_always_after_domain_edit(self):
        kit = self.base / 'kit'
        for lang in ('soul', 'soul.en'):
            folder = kit / lang / 'skills/living-prose'
            folder.mkdir(parents=True)
            (folder / 'resident.md').write_bytes(('KIT_' + lang).encode())
        self.write(name='living-prose', content='Body', purpose='Purpose', trigger='Trigger',
                   resident='KIT_soul', domains=['always'])
        self.write(name='living-prose', domains=['wake'])
        with patch.dict(os.environ, HELENE_SKILLS_KIT_ROOT=str(kit)), frame_language.use('en'):
            self.assertNotIn('KIT_', agent._persona_text(ctx=agent.ChannelContext(is_dm=False)))
            wake = run_context.RunContext.create(kind='wake', goal='fixture', principal_id='praxis:self', scope='owner')
            with run_context.bind_run(wake):
                self.assertIn('KIT_soul.en', agent._persona_text())
                self.write(name='living-prose', resident='')
                self.assertNotIn('KIT_', agent._persona_text())
