# -*- coding: utf-8 -*-
"""Список её маркдаунов для окна (`/api/md-tree`): что в него входит, что нет и куда он не ходит.

Обход читает её заметки по корням групп. Служебные папки — скрытые и чужой код — не её
заметки: прежде половину «самых свежих» файлов Workspace занимали копии TASK.md из рабочих
копий Forge, а сам обход шёл по трёмстам тысячам файлов ради девяти тысяч заметок.
"""
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from deskd import readers


class MdTreeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="md-tree-")
        self.base = pathlib.Path(self._tmp.name)
        self.stamp = 1_760_000_000

    def tearDown(self):
        self._tmp.cleanup()

    def put(self, relative, text="заметка\n", mtime=None):
        """Файл во временном дереве; без явной свежести — на секунду новее предыдущего."""
        path = self.base / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.stamp += 1
        os.utime(path, (mtime if mtime is not None else self.stamp,) * 2)
        return path

    def tree(self):
        with mock.patch.object(readers, "tree", lambda: self.base):
            return readers.md_tree()

    @staticmethod
    def paths(group):
        return [row["path"] for row in group["files"]]

    def test_lists_her_notes_by_group_newest_first(self):
        for day in (1, 2, 3):
            self.put(f"memory/journal/2026-01-0{day}.md", "x" * day)
        self.put("workspace/plan.md", "план")
        self.put("soul/rails.md", "рельсы")
        groups = {group["group"]: group for group in self.tree()}
        self.assertEqual({"Дневник", "Workspace", "Soul"}, set(groups))
        journal = groups["Дневник"]
        self.assertEqual(("memory/journal", 3), (journal["root"], journal["total"]))
        self.assertEqual(["memory/journal/2026-01-03.md", "memory/journal/2026-01-02.md", "memory/journal/2026-01-01.md"], self.paths(journal))
        newest = journal["files"][0]
        self.assertEqual(("2026-01-03.md", 3), (newest["name"], newest["size"]))
        self.assertGreater(newest["mtime"], journal["files"][1]["mtime"])
        self.assertEqual(["workspace/plan.md"], self.paths(groups["Workspace"]))
        self.assertEqual(["soul/rails.md"], self.paths(groups["Soul"]))

    def test_group_without_a_folder_is_skipped_and_the_cap_keeps_the_true_total(self):
        self.put("memory/desires/CURRENT.md", "хочу")
        for index in range(205):
            self.put(f"memory/journal/n{index:03}.md", str(index))
        groups = {group["group"]: group for group in self.tree()}
        self.assertEqual({"Желания", "Дневник"}, set(groups))
        journal = groups["Дневник"]
        self.assertEqual((205, 200), (journal["total"], len(journal["files"])))
        self.assertEqual("memory/journal/n204.md", journal["files"][0]["path"])
        self.assertEqual("memory/journal/n005.md", journal["files"][-1]["path"])

    def test_service_folders_and_foreign_code_are_not_her_notes(self):
        self.put("workspace/.forge-worktrees/code-cb8f4e63/memory/work/tasks/t/TASK.md")
        self.put("workspace/.proposals/p.md")
        self.put("workspace/.git/README.md")
        self.put("workspace/memory/.state/s.md")
        self.put("workspace/projects/p/node_modules/pkg/README.md")
        self.put("workspace/xtts/.venv/lib/python3.12/site-packages/pkg/README.md")
        self.put("workspace/tools/venv/Lib/site-packages/pkg/README.md")
        self.put("workspace/tools/__pycache__/x.md")
        self.put("workspace/notes/real.md", "настоящая")
        self.put("workspace/projects/p/README.md", "её проект")
        self.assertEqual(["workspace/projects/p/README.md", "workspace/notes/real.md"], self.paths(self.tree()[0]))

    def test_runs_and_state_of_work_are_out_but_the_task_stays(self):
        self.put("memory/work/tasks/t1/TASK.md", "---\nstatus: done\n---\n")
        self.put("memory/work/tasks/t1/runs/2026-01-01.md", "журнал")
        self.put("memory/work/tasks/t1/.state/lock.md", "состояние")
        self.assertEqual(["memory/work/tasks/t1/TASK.md"], self.paths(self.tree()[0]))

    def test_an_oversized_tree_stops_at_the_cap(self):
        for index in range(6):
            self.put(f"memory/journal/n{index}.md", str(index))
        with mock.patch.object(readers, "_MD_SCAN_CAP", 4):
            group = self.tree()[0]
        self.assertEqual((4, 4), (group["total"], len(group["files"])))

    def test_symlinks_do_not_lead_out_of_her_tree_and_repeat_nothing(self):
        self.put("soul/real.md", "настоящая")
        self.put("soul/skills/INDEX.md", "индекс")
        self.put("outside.md", "не её")          # вне корня группы `soul`
        self.put("elsewhere/other.md", "тоже не её")
        try:
            os.symlink(self.base / "outside.md", self.base / "soul/out-file.md")
            os.symlink(self.base / "soul/real.md", self.base / "soul/link-to-real.md")
            os.symlink(self.base / "elsewhere", self.base / "soul/out-dir")
            os.symlink(self.base / "soul/skills", self.base / "soul/again")
        except (OSError, NotImplementedError):
            self.skipTest("симлинки здесь не разрешены")
        self.assertEqual({"soul/real.md", "soul/skills/INDEX.md"}, set(self.paths(self.tree()[0])))


if __name__ == "__main__":
    unittest.main()
