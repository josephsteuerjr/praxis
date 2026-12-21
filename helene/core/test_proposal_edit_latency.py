"""Proposal preview and local Forge admission. All file effects use temporary fixtures."""
import contextlib
import hashlib
import json
from pathlib import Path
import subprocess
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import agent
import editor
import forge
import forge_roots as roots
import hands
import selfdev
import workshop


class Edits(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.wt = self.home / ".proposals" / "1234abcd"
        self.wt.mkdir(parents=True)
        self.file = self.wt / "example.py"
        self.file.write_bytes(b"head\nx = 1\nend\n")
        for obj, key, value in (
            (workshop, "BASE", self.home), (forge, "BASE", self.home),
            (forge, "STATE_DIR", self.home / "memory/.forge"),
            (forge, "TASKS_DIR", self.home / "memory/.forge/tasks"),
            (selfdev, "REPO", self.home), (agent, "BASE", self.home),
            (agent, "_pre_shell_dirt", lambda: None),
        ):
            stack.enter_context(patch.object(obj, key, value))

    def edit(self, **kw):
        args = dict(path=self.file.name, old="1", new="2", proposal_id=self.wt.name, action="replace")
        result = agent.tool_edit(**{**args, **kw})
        return json.loads(result.removeprefix("edit: "))

    def card(self, name, root, scope="self"):
        directory = forge.TASKS_DIR / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "task.json").write_text(json.dumps(dict(id=name, root=str(root), scope=scope)))
        return directory

    def many(self):
        for i in range(32):
            self.card(f"code-{i}", self.home / "other" / str(i))

    def test_confirmed_hunk_and_subsequent_edit_are_local(self):
        before = hashlib.sha256(self.file.read_bytes()).hexdigest()
        with patch.object(selfdev, "diff_text", side_effect=AssertionError):
            a = self.edit(expected_sha256=before)
            b = self.edit(old="end", new="last", expected_sha256=a["after_sha256"])
        self.assertEqual(a["status"], "confirmed")
        self.assertEqual(a["before_sha256"], before)
        self.assertEqual(a["preview"], {"path": "example.py", "scope": "this_replacement_only",
                                        "hunk": "@@ -2,1 +2,1 @@\n-x = 1\n+x = 2\n"})
        self.assertEqual(b["preview"]["hunk"], "@@ -3,1 +3,1 @@\n-end\n+last\n")
        self.assertEqual(b["after_sha256"], hashlib.sha256(self.file.read_bytes()).hexdigest())
        self.assertIn("preview", editor.schema()["properties"]["proposal_id"]["description"])
        self.assertNotIn("proposal_id", editor.schema(True)["properties"])
        self.assertNotIn("x = 2", hands.receipts_path(self.home).read_text())

    def test_crlf_unicode_eof_and_deleting_whole_line(self):
        self.file.write_bytes("α\r\nβ\r\nγ".encode())
        a = self.edit(old="β\r\n", new="δ\r\nθ\r\n")
        self.assertEqual(a["preview"]["hunk"], "@@ -2,1 +2,2 @@\n-β\r\n+δ\r\n+θ\r\n")
        b = self.edit(old="θ\r\n", new="")
        self.assertEqual(b["preview"]["hunk"], "@@ -3,1 +2,0 @@\n-θ\r\n")
        c = self.edit(old="γ", new="Ω")
        self.assertEqual(c["preview"]["hunk"].count("\\ No newline at end of file"), 2)
        self.assertEqual(self.file.read_bytes(), "α\r\nδ\r\nΩ".encode())

    def test_failure_after_publish_keeps_success(self):
        with patch.object(workshop, "_replacement_preview", side_effect=RuntimeError), \
                patch.object(hands, "publish", wraps=hands.publish) as put:
            answer = self.edit()
        self.assertEqual(answer["status"], "confirmed")
        self.assertNotIn("preview", answer)
        self.assertEqual(put.call_count, 1)
        self.assertIn(b"= 2", self.file.read_bytes())

    def test_no_hunk_on_conflict_uncertainty_or_nonproposal(self):
        with patch.object(workshop, "_replacement_preview") as display:
            self.assertEqual(self.edit(expected_sha256="b" * 64)["status"], "refused")
            with patch.object(hands, "publish", return_value=hands.outcome("in_doubt", "?")):
                self.assertEqual(self.edit()["status"], "in_doubt")
            path = self.home / "workspace"
            path.mkdir()
            (path / "local").write_bytes(b"1")
            local = self.edit(proposal_id="", path="workspace/local")
            self.assertEqual(local["status"], "confirmed")
            display.assert_not_called()
        self.assertEqual(self.file.read_bytes(), b"head\nx = 1\nend\n")

    def test_bounded_and_no_partial_multi_preview(self):
        for raw in (b"1\x00", b"a" * 5000 + b"1", b"a\n" * 550000 + b"1", b"1\n1"):
            self.file.write_bytes(raw)
            result = self.edit(all=True)
            self.assertEqual(result["status"], "confirmed")
            self.assertNotIn("preview", result)
        self.assertEqual(result["replacements"], 2)

    def test_direct_and_helper_agree_on_physical_roots(self):
        alias = self.home / "alias"
        alias.symlink_to(self.wt, target_is_directory=True)
        for k, path in (("parent", self.wt.parent), ("nested", self.wt / "sub"),
                        ("same", self.wt), ("alias", alias), ("sibling", self.wt.parent / "sibling")):
            self.card(k, path)
        self.card("host", self.wt, "host")
        self.card("windows", self.wt, "windows")
        first = roots._scan_local(forge.TASKS_DIR, self.wt, adaptive=False)
        self.assertEqual(set(first[1]), {"parent", "same", "nested", "alias"})
        self.assertEqual(roots._isolated_scan(forge.TASKS_DIR, self.wt), first)

    @unittest.skipUnless(sys.platform == "linux", "Adaptive helper runs on Linux")
    def test_partial_scan_discarded_lock_held_custody_checked_in_parent(self):
        self.many()
        # Force the helper even if the two OS clocks differ by a few microseconds.
        directory = self.card("code-blocker", self.wt)
        job = directory / "processes" / "proc-busy"
        job.mkdir(parents=True)
        (job / "request.json").write_text(json.dumps(
            dict(id=job.name, command_custody="foreground-group-v1")))
        real = roots._isolated_scan

        def check_locked(directory, target):
            with self.assertRaises(TimeoutError):
                with roots.transaction(target, forge.STATE_DIR, 0.1):
                    self.fail("lost physical root")
            return real(directory, target)

        with patch.object(roots, "_should_isolate", return_value=True), \
                patch.object(roots, "_isolated_scan", side_effect=check_locked) as scan:
            blocked = self.edit()
            self.assertEqual(blocked["status"], "refused")
            self.assertIn(job.name, blocked["message"])
            self.assertIn(b"= 1", self.file.read_bytes())
            with patch.object(forge, "_units", return_value=[]) as units:
                self.assertEqual(self.edit()["status"], "confirmed")
                self.assertTrue(units.called)
            self.assertEqual(scan.call_count, 2)

    def test_terminal_writer_without_release_stays_fenced(self):
        self.card("code-writer", self.wt)
        def units(task, kind):
            return [dict(id="agent-w", role="worker", status="done")] if kind == "agents" else []
        with patch.object(forge, "_units", side_effect=units), \
                patch.object(forge, "_root_released", return_value=False), \
                patch.object(forge, "_writer_ended", return_value=False):
            self.assertIn("agent-w", self.edit()["message"])
            with patch.object(forge, "_root_released", return_value=True):
                self.assertEqual(self.edit()["status"], "confirmed")

    @unittest.skipUnless(sys.platform == "linux", "Adaptive helper runs on Linux")
    def test_child_failure_never_admits_or_retries(self):
        self.many()
        for value in (subprocess.TimeoutExpired("scan", 0.1), subprocess.CalledProcessError(1, "scan"),
                      OSError("down"), b"[1,", b"[0, [\"fake\"]]", b"[1,[\"../other\"]]"):
            with patch.object(roots, "_should_isolate", return_value=True), \
                    patch.object(roots.subprocess, "run") as process, patch.object(hands, "publish") as put:
                if isinstance(value, bytes):
                    process.return_value.stdout = value
                else:
                    process.side_effect = value
                answer = self.edit()
                self.assertEqual(answer["status"], "refused")
                put.assert_not_called()
                self.assertEqual(process.call_count, 1)
        self.assertEqual(self.edit()["status"], "confirmed")

    def test_scheduling_gaps_alone_do_not_restart_a_productive_walk(self):
        self.assertFalse(roots._should_isolate(0.52, 0.39))
        self.assertFalse(roots._should_isolate(0.075, 0.001))
        self.assertFalse(roots._should_isolate(0.4, 0.2))
        self.assertTrue(roots._should_isolate(0.13, 0.012))
        self.assertTrue(roots._should_isolate(1.0, 0.3))

    def test_idle_scan_and_timing_do_not_disclose_path(self):
        self.many()
        with patch.object(roots, "_SCAN_WAIT_SEC", 300), \
                patch.object(roots, "_isolated_scan", wraps=roots._isolated_scan) as helper, \
                self.assertLogs("praxis-forge-roots", level="INFO") as logs:
            self.assertEqual(self.edit()["status"], "confirmed")
        self.assertEqual(helper.call_count, int(os.name == "nt"))
        text = str(logs.output)
        self.assertIn("cards=32", text)
        self.assertNotIn(str(self.home), text)
        self.assertNotIn(self.file.name, text)

    def test_metadata_parse_failure_refuses_without_mutation(self):
        broken = self.card("broken", self.wt)
        for raw in (b"{", b"\xff", b"[]", b'{"root":"a\\u0000b"}', b'{"root":"here","scope":[]}'):
            (broken / "task.json").write_bytes(raw)
            self.assertEqual(self.edit()["status"], "refused")
            with self.assertRaises(OSError):
                roots._isolated_scan(forge.TASKS_DIR, self.wt)
        self.assertEqual(self.file.read_bytes(), b"head\nx = 1\nend\n")

    @unittest.skipUnless(sys.platform == "linux", "Adaptive helper runs on Linux")
    def test_interruption_unwinds_root_and_writes_nothing(self):
        self.many()
        with patch.object(roots, "_should_isolate", return_value=True), \
                patch.object(roots.subprocess, "run", side_effect=KeyboardInterrupt), \
                patch.object(hands, "publish") as put:
            with self.assertRaises(KeyboardInterrupt):
                self.edit()
            put.assert_not_called()
        self.assertEqual(self.file.read_bytes(), b"head\nx = 1\nend\n")
        with roots.transaction(self.wt, forge.STATE_DIR, 0.1):
            pass
        self.assertEqual(self.edit()["status"], "confirmed")

    def test_lost_lock_after_publish_cannot_show_confirmed_preview(self):
        @contextlib.contextmanager
        def broken():
            yield None
            raise OSError("release failed")
        with patch.object(workshop, "mutation_lock", broken):
            result = self.edit()
        self.assertEqual(result["status"], "in_doubt")
        self.assertNotIn("preview", result)
        self.assertEqual(self.file.read_bytes(), b"head\nx = 2\nend\n")

    def test_redirected_single_and_batch_are_refused(self):
        alias = self.wt / "alias.py"
        other = self.wt / "different" / "same.py"
        other.parent.mkdir()
        original = self.file.read_bytes()
        other.write_bytes(original)

        def redirect(*args, **kw):
            alias.unlink()
            alias.symlink_to(other)
            return ""

        files = [dict(path=alias.name, expected_sha256=hashlib.sha256(original).hexdigest(),
                      edits=[dict(old="1", new="2")])]
        operations = (
            lambda: self.edit(path=alias.name),
            lambda: workshop.fs_write_result(alias.name, "something else entirely", self.wt.name, True),
            lambda: workshop.fs_edit_result(proposal_id=self.wt.name, files=files),
        )
        for operation in operations:
            alias.unlink(missing_ok=True)
            alias.symlink_to(self.file)
            with patch.object(roots, "foreign_writer_reason", side_effect=redirect):
                result = operation()
            # Edition rejects symlinks at the earlier path check.
            self.assertRegex(str(result), r"target changed|символическая ссылка|symbolic link")
            self.assertEqual(result["status"], "refused")
            self.assertEqual(self.file.read_bytes(), original)
            self.assertEqual(other.read_bytes(), original)
