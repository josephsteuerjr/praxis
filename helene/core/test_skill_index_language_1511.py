"""Run the real filesystem writer without importing a live agent or providers."""
import ast
import hashlib
import json
import os
import subprocess
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import frame_language
import resident_skills


def writers(directory):
    source=Path(__file__).with_name('agent.py').read_text(encoding='utf-8')
    functions=[node for node in ast.parse(source).body if isinstance(node,ast.FunctionDef)
               and node.name in ('tool_write_skill','_ensure_skill_index_line')]
    calls=[]
    namespace={'SKILLS_DIR':directory, 'BASE':directory/'.fixture','frame_language':frame_language,
        'resident_skills':resident_skills,'json':__import__('json'),
        '_read':lambda path:path.read_text(encoding='utf-8') if path.exists() else '',
        '_slug':lambda value:'sample',
        '_reindex':lambda path:calls.append(('index',path)),
        'subprocess':subprocess,
        'selfgit':SimpleNamespace(snapshot_paths=lambda paths,reason:'fixture-sha',tracked_paths=set),
        'immune':SimpleNamespace(enqueue=lambda *args:None),
        'lessons':SimpleNamespace(accept=lambda note,slug:calls.append(('origin',note,slug))),
        'log':SimpleNamespace(info=lambda *args:None,debug=lambda *args,**kwargs:None)}
    exec(compile(ast.Module(body=functions,type_ignores=[]),'agent-skill-writers','exec'),namespace)
    return namespace,calls


class SkillIndexLanguage(unittest.TestCase):
    def test_real_skill_write_has_localized_receipt_and_literal_authored_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            for language in frame_language.LANGUAGES:
                directory=Path(temporary)/language;directory.mkdir()
                namespace,calls=writers(directory)
                name='AUTHORED Русский 日本語 <&>';body='# AUTHORED\nFrançais 中文 $&'
                note='note-日本語'
                with frame_language.use(language):
                    result=namespace['tool_write_skill'](
                        name,body,'useful result','when testing — open first',
                        ['work','wake'],'SHORT RULE',note)
                    origin=frame_language.text('skills.write_origin',note_id=note)
                    residency=frame_language.text('skills.write_resident',domains='work, wake')
                    expected=frame_language.text('skills.write_result',name=name,slug='sample',
                                                 origin=origin,residency=residency)
                    heading=frame_language.text('skills.written_heading')
                caption,raw=result.rsplit('\n',1)
                self.assertEqual(caption,expected)
                receipt=json.loads(raw)
                self.assertEqual(receipt['domains'],['work','wake'])
                self.assertEqual(receipt['snapshot'],'fixture-sha')
                self.assertEqual({row['path'] for row in receipt['files']},
                    {'soul/skills/'+path for path in ('sample.md','sample/skill.json','sample/resident.md','INDEX.md')})
                for row in receipt['files']:
                    path=directory/row['path'].removeprefix('soul/skills/')
                    self.assertIsNone(row['before_sha256'])
                    self.assertEqual(row['after_sha256'],hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertEqual((directory/'sample.md').read_text(encoding='utf-8'),body+'\n')
                index=(directory/'INDEX.md').read_text(encoding='utf-8')
                self.assertIn(heading,index)
                self.assertIn(f'- [{name}](sample.md) — when testing — open first',index)
                meta=resident_skills.metadata(directory/'sample')
                self.assertEqual(meta['purpose'],'useful result')
                self.assertEqual(meta['domains'],['work','wake'])
                self.assertEqual((directory/'sample/resident.md').read_text(encoding='utf-8'),
                                 'SHORT RULE\n')
                self.assertIn(('origin',note,'sample'),calls)
                before=(directory/'INDEX.md').read_bytes()
                namespace['_ensure_skill_index_line']('sample',name)
                self.assertEqual((directory/'INDEX.md').read_bytes(),before)

    def test_existing_authored_and_legacy_headings_are_preserved_across_locale_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary);namespace,_=writers(directory)
            headings=[frame_language.catalog(code)['skills.written_heading'] for code in frame_language.LANGUAGES]
            headings.append('## Записаны Praxis')
            for previous in headings:
                original='# AUTHORED 日本語\n\n'+previous+'\n- [Existing](existing.md)\n'
                (directory/'INDEX.md').write_text(original,encoding='utf-8')
                with frame_language.use('fr'):
                    namespace['_ensure_skill_index_line']('sample','AUTHORED')
                result=(directory/'INDEX.md').read_text(encoding='utf-8')
                self.assertEqual(result,original+'- [AUTHORED](sample.md)\n')

    def test_invalid_residency_or_missing_fields_change_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary);namespace,_=writers(directory)
            before={p.name:p.read_bytes() for p in directory.rglob('*') if p.is_file()}
            result=namespace['tool_write_skill'](
                'sample','# Body','purpose','trigger',[],'RESIDENT WITHOUT DOMAIN','')
            self.assertIn('resident_domains',result)
            after={p.name:p.read_bytes() for p in directory.rglob('*') if p.is_file()}
            self.assertEqual(before,after)
            result=namespace['tool_write_skill'](
                'sample','# Body','purpose','bad | trigger',['work'],'','')
            self.assertIn('trigger',result)
            self.assertEqual(before,{p.name:p.read_bytes() for p in directory.rglob('*') if p.is_file()})

    @unittest.skipIf(os.name == 'nt', 'symlink fixture is POSIX')
    def test_writer_refuses_a_linked_skill_folder_or_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary);outside=directory/'outside';outside.mkdir()
            linked=directory/'sample';linked.symlink_to(outside,target_is_directory=True)
            namespace,_=writers(directory)
            result=namespace['tool_write_skill'](
                'sample','# Body','purpose','trigger',['work'],'RULE','')
            self.assertIn('symlink',result)
            self.assertEqual(list(outside.iterdir()),[])

    def test_rewrite_revises_trigger_and_deliberately_removes_residency(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary);namespace,_=writers(directory)
            arguments=['sample','# New body','new purpose','old trigger',['always'],'OLD RULE','']
            namespace['tool_write_skill'](*arguments)
            namespace['tool_write_skill'](
                'sample','# New body','new purpose','new trigger',[],'','')
            self.assertFalse((directory/'sample/resident.md').exists())
            meta=resident_skills.metadata(directory/'sample')
            self.assertEqual(meta['domains'],[])
            self.assertEqual(meta['trigger'],'new trigger')
            index=(directory/'INDEX.md').read_text(encoding='utf-8')
            self.assertIn('new trigger',index)
            self.assertNotIn('old trigger',index)
            self.assertEqual(index.count('](sample.md)'),1)


class SkillJournal(unittest.TestCase):
    def setUp(self):
        import skill_writer
        self.writer = skill_writer
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.ns, self.calls = writers(self.directory)
        self.state = self.ns["BASE"] / 'memory/.state'
        self.journal = self.state / 'skill-write.pending.json'
        self.save('original')
        self.published = self.snapshot()

    def save(self, text):
        return self.ns["tool_write_skill"]("skill", "# " + text, "purpose " + text,
            "trigger " + text, ["always"], "resident " + text)

    def snapshot(self):
        return {key: path.read_bytes() for key, path in
                self.writer._paths(self.directory, 'sample').items()}

    def test_partial_publish_rolls_back_before_retry(self):
        from unittest.mock import patch
        publish = self.writer._publish
        def fail_index(path, value):
            if path.name == "INDEX.md":
                raise OSError("fixture disk full")
            return publish(path, value)
        with patch.object(self.writer, '_publish', side_effect=fail_index):
            result = self.save("changed")
            self.assertEqual(result,frame_language.text('skills.write_failed',error_type='OSError'))
        self.assertEqual(self.published, self.snapshot())
        self.assertFalse(self.journal.exists())
        self.save("retry")
        self.assertTrue(all(b"retry" in value for value in self.snapshot().values()))

    def test_crash_between_two_files_is_recovered(self):
        from unittest.mock import patch
        publish = self.writer._publish
        def interrupt(path, value):
            if path.name == "INDEX.md":
                raise KeyboardInterrupt
            return publish(path, value)
        with patch.object(self.writer, '_publish', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.save("partial")
        with self.writer.reading(self.state) as reading:
            self.assertEqual(reading.slug, "sample")
            self.assertNotIn("partial", resident_skills.render(
                self.directory, exclude=reading.slug)[0])
        self.save("recovered")
        self.assertFalse(self.journal.exists())
        self.assertTrue(all(b"recovered" in value for value in self.snapshot().values()))

    def test_conflicting_external_edit_survives(self):
        from unittest.mock import patch
        self.ns["_noted"] = lambda status, message:status
        publish = self.writer._publish
        def conflict(path, value):
            if path.name == "INDEX.md":
                (self.directory/'sample.md').write_bytes(b"foreign")
                raise OSError("fixture conflict")
            return publish(path, value)
        with patch.object(self.writer, '_publish', side_effect=conflict):
            self.assertEqual(self.save("new"), "in_doubt")
        self.assertEqual(self.save("retry"), "in_doubt")
        self.assertEqual(self.snapshot()["body"], b"foreign")
        self.assertTrue(self.journal.exists())


if __name__=='__main__':unittest.main()
