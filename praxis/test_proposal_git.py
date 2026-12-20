"""Proposal writes must not collect main-checkout changes, even on a refusal."""
import contextlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import agent
import editor
import forge
import forge_roots
import hands
import selfdev
import selfgit
import workshop


class ProposalGit(unittest.TestCase):
    def git(self, *args, root=None):
        return subprocess.check_output(
            ["git", "-C", str(root or self.home), "-c", "core.hooksPath=/dev/null", *args],
            text=True, timeout=15, stderr=subprocess.PIPE).strip()

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.pid = "12abcd34"
        self.wt = self.home / ".proposals" / self.pid
        self.git("init", "--template=", "-q")
        self.git("config", "core.hooksPath", "/dev/null")
        self.git("config", "core.autocrlf", "false")
        (self.home / ".gitignore").write_text(".proposals/\nmemory/\n")
        (self.home / "soul").mkdir()
        for name in ("code.py", "other.py", "staged.txt", "soul/note.md"):
            (self.home / name).write_bytes(b"before\n")
        self.git("add", ".")
        self.git("-c", "user.name=test", "-c", "user.email=test@local.invalid",
                 "commit", "-qm", "base")
        self.initial = self.git("rev-parse", "HEAD")
        self.git("worktree", "add", "-qb", "proposal/" + self.pid, str(self.wt), "HEAD")
        for obj in (agent, selfgit, workshop, forge):
            stack.enter_context(patch.object(obj, "BASE", self.home))
        stack.enter_context(patch.object(selfdev, "REPO", self.home))
        state = self.home / "memory" / ".forge"
        stack.enter_context(patch.object(forge, "STATE_DIR", state))
        stack.enter_context(patch.object(forge, "TASKS_DIR", state / "tasks"))
        self.journal = stack.enter_context(patch.object(agent, "tool_journal"))
        self.enqueue = stack.enter_context(patch.object(agent.immune, "enqueue"))
        (self.home / "staged.txt").write_bytes(b"staged\n")
        self.git("add", "--", "staged.txt")
        (self.home / "staged.txt").write_bytes(b"unstaged\n")

    def replace(self, **kw):
        args = dict(action="replace", path="code.py", old="before", new="after", proposal_id=self.pid)
        return json.loads(agent.tool_edit(**{**args, **kw}).removeprefix("edit: "))

    def assert_staged_untouched(self):
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "staged.txt")
        self.assertEqual(self.git("show", ":staged.txt"), "staged")
        self.assertEqual((self.home / "staged.txt").read_bytes(), b"unstaged\n")

    def test_concurrent_main_write_cannot_be_attributed_to_proposal(self):
        original = editor.edit

        def concurrent(**kwargs):
            (self.home / "other.py").write_bytes(b"another writer\n")
            return original(**kwargs)

        with patch.object(editor, "edit", side_effect=concurrent):
            result = self.replace()
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["preview"]["scope"], "this_replacement_only")
        self.assertEqual((self.wt / "code.py").read_bytes(), b"after\n")
        self.assertEqual((self.home / "code.py").read_bytes(), b"before\n")
        self.assertEqual(self.git("diff", "--name-only", root=self.wt), "code.py")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "base")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.initial)
        self.assertEqual(self.git("show", ":other.py"), "before")
        self.assertEqual((self.home / "other.py").read_bytes(), b"another writer\n")
        self.assert_staged_untouched()
        self.journal.assert_not_called()
        self.enqueue.assert_not_called()
        self.assertIn("code.py", hands.receipts_path(self.home).read_text())

    def test_refused_edit_cannot_collect_concurrent_untracked_file(self):
        original = editor.edit

        def concurrent(**kwargs):
            (self.home / "untracked.txt").write_bytes(b"another writer\n")
            return original(**kwargs)

        with patch.object(editor, "edit", side_effect=concurrent):
            result = self.replace(expected_sha256="b" * 64)
        self.assertEqual(result["status"], "refused")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "base")
        self.assertEqual(self.git("ls-files", "untracked.txt"), "")
        self.assertEqual(self.git("diff", "--name-only", root=self.wt), "")
        self.assert_staged_untouched()
        self.enqueue.assert_not_called()

    def test_all_proposal_writes_leave_both_indexes_untouched(self):
        def indexes():
            return [(repo / self.git("rev-parse", "--git-path", "index", root=repo)).read_bytes()
                    for repo in (self.home, self.wt)]
        initial = indexes()
        with patch.object(selfgit, "changed_paths", side_effect=AssertionError) as changed, \
                patch.object(agent, "_autocommit_self_edit") as auto, \
                self.assertLogs("praxis-agent", level="INFO") as logs:
            result = self.replace(path=str(self.wt / "code.py"))
            self.assertEqual(result["status"], "confirmed")
            files = [dict(path="code.py", expected_sha256=result["after_sha256"],
                          edits=[dict(old="after", new="batched")])]
            batch = agent.tool_edit(action="batch", files=files, proposal_id=self.pid)
            self.assertEqual(json.loads(batch.removeprefix("edit: "))["status"], "confirmed")
            reply = agent.tool_edit(action="write", path="new.py", content="new", proposal_id=self.pid)
            self.assertEqual(json.loads(reply.removeprefix("edit: "))["status"], "confirmed")
            agent.tool_fs_write("legacy.py", "legacy", proposal_id=self.pid)
            auto.assert_not_called()
            changed.assert_not_called()
        self.assertEqual(indexes(), initial)
        self.assertEqual((self.wt / "code.py").read_bytes(), b"batched\n")
        self.assertEqual((self.wt / "legacy.py").read_text(), "legacy")
        self.assertEqual((self.wt / "new.py").read_text(), "new")
        self.assert_staged_untouched()
        timings = [line for line in logs.output if "home_edit_timing" in line]
        self.assertEqual(len(timings), 3)
        for line in timings:
            self.assertIn("main_git=False pre_git_ms=0.000", line)
            self.assertIn("post_git_ms=0.000", line)
            self.assertNotIn(self.pid, line)

    def test_home_autocommit_still_tracks_its_change_and_preserves_prior_dirt(self):
        with patch.object(selfgit, "changed_paths", wraps=selfgit.changed_paths) as changed:
            result = self.replace(path="soul/note.md", proposal_id="")
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(changed.call_count, 2)
        self.assertEqual(self.git("diff", self.initial, "HEAD", "--name-only"), "soul/note.md")
        self.assertEqual(self.git("show", "HEAD:soul/note.md"), "after")
        self.assert_staged_untouched()
        self.enqueue.assert_called_once()
        self.assertEqual(self.enqueue.call_args.args[0], self.git("rev-parse", "--short", "HEAD"))

    def test_proposal_path_must_stay_under_the_physical_proposal_directory(self):
        for pid in ("..", ".", " ", str(self.home), "../soul", self.pid + "/.."):
            with self.subTest(pid=pid):
                self.assertEqual(self.replace(proposal_id=pid)["status"], "refused")
        self.assertEqual(self.replace(path=str(self.home / "code.py"))["status"], "refused")
        alias = self.wt.parent / "12345678"
        alias.symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.replace(proposal_id=alias.name)["status"], "refused")
        self.assertEqual((self.home / "code.py").read_bytes(), b"before\n")

    def test_worktree_redirect_during_admission_refuses_without_writing(self):
        def redirect(*args, **kwargs):
            self.wt.rename(self.wt.with_name("saved"))
            self.wt.symlink_to(self.home, target_is_directory=True)
            return ""

        with patch.object(forge_roots, "foreign_writer_reason", side_effect=redirect):
            self.assertEqual(self.replace()["status"], "refused")
        self.assertEqual((self.home / "code.py").read_bytes(), b"before\n")
        self.assertEqual((self.wt.with_name("saved") / "code.py").read_bytes(), b"before\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.initial)
