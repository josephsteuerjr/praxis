"""Правдивость предмета саморевью; без LLM, процессов и живой памяти."""
import _sandbox  # noqa: F401
import contextlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import immune
import selfdev


def git_result(code=0, text=""):
    return subprocess.CompletedProcess([], code, stdout=text, stderr="")


class ReviewIntegrity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name)
        for name, value in (("STATE_DIR", state), ("QUEUE_PATH", state / "queue.json")):
            p = patch.object(immune, name, value)
            p.start()
            self.addCleanup(p.stop)
        immune.enqueue("abc", "проверка")

    def test_failed_git_reads_remain_queued_then_retry_once(self):
        for calls in ([git_result(128)], [git_result(text="Praxis\n"), git_result(128)]):
            with self.subTest(calls=len(calls)), patch.object(immune, "_git", side_effect=calls), \
                    patch.object(immune, "review") as reviewer, patch.object(immune, "_journal") as journal:
                self.assertEqual(immune.process_queue(), 0)
                reviewer.assert_not_called()
                journal.assert_not_called()
                self.assertEqual(immune._load_json(immune.QUEUE_PATH, [])[0]["sha"], "abc")
        with patch.object(immune, "_git", side_effect=[git_result(text="Praxis\n"), git_result()]), \
                patch.object(immune, "_journal") as journal:
            self.assertEqual(immune.process_queue(), 1)
            self.assertEqual(immune.process_queue(), 0)
            self.assertIn("пустой дифф", journal.call_args.args[0])

    def test_foreign_commit_still_skipped(self):
        with patch.object(immune, "_git", return_value=git_result(text="Другой\n")), \
                patch.object(immune, "review") as reviewer:
            self.assertEqual(immune.process_queue(), 0)
            self.assertEqual(immune._load_json(immune.QUEUE_PATH, []), [])
            reviewer.assert_not_called()

    def test_limits_precede_evaluator_and_boundary_is_complete(self):
        with patch.object(immune.llm, "configured", return_value=True), \
                patch.object(immune.llm, "chat", return_value=SimpleNamespace(text="ok")) as call, \
                patch.object(immune, "second_opinion_enabled", return_value=False):
            for text in ("x" * (immune.MAX_DIFF_CHARS + 1), "x\n" * (immune.MAX_DIFF + 1)):
                self.assertEqual(immune.review(text)[0], "warn")
            call.assert_not_called()
            text = "x" * (immune.MAX_DIFF_CHARS - 4) + "TAIL"
            self.assertEqual(immune.review(text)[0], "ok")
            self.assertIn(text, call.call_args.kwargs["messages"][0]["content"])

    def test_full_diff_and_card_are_distinct(self):
        text = "x" * 13000 + "TAIL"
        with patch.object(selfdev, "get", return_value={"branch": "proposal"}), \
                patch.object(selfdev, "_main_branch", return_value="main"), \
                patch.object(selfdev, "worktree_path", return_value=Path(self.tmp.name) / "absent"), \
                patch.object(selfdev, "_git", return_value=git_result(text=text)):
            self.assertEqual(selfdev.diff_text("p", cap=None), text)
            self.assertTrue(selfdev.diff_text("p").endswith("(обрезано)"))
            self.assertNotIn("TAIL", selfdev.diff_text("p"))

    def test_unavailable_full_diff_is_not_empty_success(self):
        with patch.object(selfdev, "get", return_value={"branch": "proposal"}), \
                patch.object(selfdev, "_main_branch", return_value="main"), \
                patch.object(selfdev, "worktree_path", return_value=Path(self.tmp.name) / "absent"), \
                patch.object(selfdev, "_git", return_value=git_result(128)):
            with self.assertRaises(RuntimeError):
                selfdev.diff_text("p", cap=None)

    def test_apply_passes_full_diff_to_reviewer(self):
        self._apply_full_diff()

    def test_existing_worktree_git_failures_are_visible(self):
        for failure in range(3):
            results = [git_result(), git_result(text="base"), git_result(text="diff")]
            results[failure] = git_result(128)
            with self.subTest(command=failure), \
                    patch.object(selfdev, "get", return_value={"branch": "proposal"}), \
                    patch.object(selfdev, "_main_branch", return_value="main"), \
                    patch.object(selfdev, "worktree_path", return_value=Path(self.tmp.name)), \
                    patch.object(selfdev, "_git", side_effect=results):
                with self.assertRaises(RuntimeError):
                    selfdev.diff_text("p", cap=None)

    def _apply_full_diff(self):
        text = "x" * 13000 + "TAIL"
        destination = ("refs/heads/main", "main-sha")
        proposal = {"id": "p", "status": "proposed", "branch": "proposal", "title": "проверка",
                    "target_ref": destination[0], "target_old": destination[1],
                    "review": "Полное собственное ревью проверенного изменения, включая его конец.",
                    "reviewer_raw": "VERDICT: APPROVED", "fingerprint": selfdev._fingerprint(text),
                    "tests": {"status": "passed", "ok": True, "exit": 0, "count": 1,
                              "skips": 0, "incomplete": False, "discovery_errors": 0,
                              "whole_case_skips": 0, "executed_cases": 1}}
        subject = {"commit": "proposal-sha", "tree_sha": "tree-sha", "proposal_tree_sha": "proposal-tree",
                   "inputs_sha256": "inputs", "target_ref": destination[0], "target_old": destination[1]}
        # The staged proposal is the seam here; the exact git diff it produces is what is checked.
        stage = SimpleNamespace(
            observed=subject,
            diff=Mock(return_value=git_result(text=text)),
            merge_tree=Mock(return_value="tree-sha"),
            is_ancestor=Mock(return_value=128),  # not decidable: no merge commit is prepared
        )

        @contextlib.contextmanager
        def staged(*_):
            yield stage

        # Deliberately stop before integration.
        with patch.object(selfdev, "get", return_value=proposal), \
                patch.object(selfdev, "_read_test_verification", return_value=proposal["tests"]), \
                patch.object(selfdev, "_merge_stage", staged), \
                patch.object(selfdev, "_integration_head", return_value=destination), \
                patch.object(selfdev, "_integration_clean", return_value=True), \
                patch.object(selfdev, "reviewer_gate", return_value={
                    "status": "ok", "verdict": "approved", "reviewer_tree": "proposal-tree"}), \
                patch.object(immune, "review", return_value=("warn", "проверка")) as review, \
                patch.object(selfdev, "_update"), patch.object(selfdev, "_journal"):
            result = selfdev.apply("p", by="auto")
        self.assertFalse(result["ok"])
        self.assertIn("не удалось подготовить точный merge commit", result["msg"])
        stage.merge_tree.assert_called_once_with("main-sha", "proposal-sha")
        stage.diff.assert_called_once_with("--binary", "main-sha..tree-sha")
        review.assert_called_once()
        self.assertEqual(review.call_args.args[0], text)


if __name__ == "__main__":
    unittest.main()
