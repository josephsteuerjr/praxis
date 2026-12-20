"""The compact skill catalog is complete, fresh and never follows a skill symlink."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import skill_catalog


class SkillCatalog(unittest.TestCase):
    def test_disk_wins_and_index_supplies_only_descriptions(self):
        with TemporaryDirectory() as tmp:
            skills = Path(tmp)
            (skills / 'alpha.md').write_text('# Alpha\n\nFULL ALPHA BODY', encoding='utf-8')
            (skills / 'beta.md').write_text('# Beta\n\nFULL BETA BODY', encoding='utf-8')
            (skills / 'unlisted.md').write_text('UNLISTED BODY', encoding='utf-8')
            (skills / 'INDEX.md').write_text(
                '| Skill | About |\n|---|---|\n| [Alpha](alpha.md) | when alpha applies |\n'
                '- [Beta](beta.md) — when beta applies\n'
                '- [Ghost](ghost.md) — missing source\n', encoding='utf-8')
            rows = {row['name']: row for row in skill_catalog.entries(skills)}
            self.assertEqual(rows['alpha']['line'], 'when alpha applies')
            self.assertEqual(rows['beta']['line'], 'when beta applies')
            self.assertEqual(rows['unlisted']['line'], skill_catalog.NO_PURPOSE)
            self.assertTrue(rows['ghost']['orphan'])
            first = skill_catalog.render(skills)
            self.assertEqual(first, skill_catalog.render(skills), 'deterministic catalog')
            self.assertIn('soul/skills/unlisted.md', first)
            self.assertIn('when alpha applies', first)
            self.assertIn('файла нет', first)
            self.assertNotIn('FULL ALPHA BODY', first)
            self.assertNotIn('UNLISTED BODY', first)

    def test_missing_index_does_not_hide_the_disk(self):
        with TemporaryDirectory() as tmp:
            (Path(tmp) / 'only.md').write_text('FULL ONLY BODY', encoding='utf-8')
            text = skill_catalog.render(Path(tmp))
            self.assertIn('soul/skills/only.md', text)
            self.assertIn(skill_catalog.NO_PURPOSE, text)
            self.assertIn('INDEX.md недоступен', text)
            self.assertNotIn('FULL ONLY BODY', text)

    def test_directory_read_failure_is_not_an_empty_catalog(self):
        with TemporaryDirectory() as tmp:
            skills = Path(tmp)
            (skills / 'INDEX.md').write_text(
                '| [known](known.md) | known purpose |', encoding='utf-8')
            original = Path.iterdir

            def fail_directory(path):
                if path == skills:
                    raise PermissionError('denied')
                return original(path)

            with patch.object(Path, 'iterdir', fail_directory):
                text = skill_catalog.render(skills)
                rows = skill_catalog.entries(skills)
            self.assertIn('каталог навыков не прочитан', text)
            self.assertIn('PermissionError', text)
            self.assertNotIn('файлов навыков не найдено', text)
            self.assertNotIn('файла нет', text)
            self.assertNotIn('список всё равно собран с диска', text)
            self.assertEqual(rows, [])

    def test_missing_directory_is_named_not_reported_as_empty(self):
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / 'missing'
            text = skill_catalog.render(missing)
            self.assertIn('каталог навыков не прочитан', text)
            self.assertIn('FileNotFoundError', text)
            self.assertNotIn('файлов навыков не найдено', text)
            self.assertNotIn('список всё равно собран с диска', text)

    def test_unreadable_index_does_not_claim_descriptions_are_available(self):
        with TemporaryDirectory() as tmp:
            skills = Path(tmp)
            index = skills / 'INDEX.md'
            index.write_text('| [only](only.md) | authored purpose |', encoding='utf-8')
            (skills / 'only.md').write_text('FULL ONLY BODY', encoding='utf-8')
            original = Path.read_text

            def fail_index(path, *args, **kwargs):
                if path == index:
                    raise PermissionError('denied')
                return original(path, *args, **kwargs)

            with patch.object(Path, 'read_text', fail_index):
                text = skill_catalog.render(skills)
            self.assertIn('INDEX.md не прочитан (PermissionError)', text)
            self.assertNotIn('INDEX.md даёт короткие', text)
            self.assertIn('soul/skills/only.md', text)
            self.assertIn(skill_catalog.NO_PURPOSE, text)
            self.assertNotIn('authored purpose', text)

    @unittest.skipIf(os.name == 'nt', 'symlink fixture is POSIX')
    def test_linked_skills_root_is_not_traversed(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / 'home'
            outside = Path(tmp) / 'outside'
            outside.mkdir()
            (outside / 'INDEX.md').write_text(
                '| [secret](secret.md) | OUTSIDE PURPOSE |', encoding='utf-8')
            (outside / 'secret.md').write_text('OUTSIDE BODY', encoding='utf-8')
            skills = base / 'soul' / 'skills'
            skills.parent.mkdir(parents=True)
            skills.symlink_to(outside, target_is_directory=True)
            text = skill_catalog.render(skills)
            self.assertEqual(skill_catalog.entries(skills), [])
            self.assertIn('связанный каталог навыков не читается', text)
            self.assertNotIn('OUTSIDE PURPOSE', text)
            self.assertNotIn('OUTSIDE BODY', text)

    @unittest.skipIf(os.name == 'nt', 'symlink fixture is POSIX')
    def test_symlink_is_named_but_never_read(self):
        with TemporaryDirectory() as tmp:
            skills = Path(tmp) / 'skills'
            skills.mkdir()
            outside = Path(tmp) / 'private.md'
            outside.write_text('PRIVATE SENTINEL', encoding='utf-8')
            (skills / 'linked.md').symlink_to(outside)
            linked = skills / 'linked.md'
            original = Path.is_file

            def refuse_target_stat(path):
                if path == linked:
                    raise AssertionError('followed skill symlink target')
                return original(path)

            with patch.object(Path, 'is_file', refuse_target_stat):
                rows = skill_catalog.entries(skills)
                text = skill_catalog.render(skills)
            self.assertEqual(rows[0]['name'], 'linked')
            self.assertIn('ссылка не читается', rows[0]['line'])
            self.assertNotIn('PRIVATE SENTINEL', text)


if __name__ == '__main__':
    unittest.main()
