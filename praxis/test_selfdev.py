"""Контур предложений: worktree-ветка, зоны, тесты, мёрж/отказ, запрос перезапуска.
PASS 16.4: submit требует ЕЁ ревью диффа; кап идентичных отклонённых диффов."""
import contextlib
import hashlib
import json
import os
import signal
import re
import shutil
import stat

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import process_liveness
import selfdev
import forge_review

# Живое ревью для тестов (длиннее REVIEW_MIN_CHARS — иначе честный отказ «отписка»).
RV = "прочитала дифф: меняется ровно заявленное, откатов не трогаю, тесты изменение держат"


_REQUIRES_ROOT_GATE = unittest.skipUnless(
    sys.platform.startswith("linux") and os.geteuid() == 0,
    "real proposal supervisor requires Linux/root to launch a separate candidate UID",
)


@contextlib.contextmanager
def _mock_supervisor():
    """Exercise real snapshot/receipt plumbing without a privileged supervisor."""
    with contextlib.ExitStack() as stack:
        if sys.platform.startswith("linux") and os.geteuid() != 0:
            # Only tests with a stub launch can build the snapshot as their own user.
            stack.enter_context(mock.patch.object(selfdev, "_candidate_identity",
                                                  return_value=(os.geteuid(), os.getegid())))
            stage = selfdev._stage_candidate_snapshot

            @contextlib.contextmanager
            def unprivileged_stage(directory, wt, observed):
                with stage(directory, wt, observed) as staged:
                    try:
                        yield staged
                    finally:
                        # The real supervisor is root and can unlink files in the
                        # sealed 0555 harness. No candidate runs in this fixture.
                        # Restore owner write for cleanup even on a publication
                        # fault, before the real staging context handles it.
                        harness = staged[0] / "harness"
                        if harness.is_dir():
                            harness.chmod(stat.S_IMODE(harness.stat().st_mode) | stat.S_IWUSR)

            stack.enter_context(mock.patch.object(selfdev, "_stage_candidate_snapshot", unprivileged_stage))
        yield stack.enter_context(mock.patch.object(selfdev, "_spawn_test_supervisor"))


def _sh(cwd, *args):
    return subprocess.run(list(args), cwd=str(cwd), capture_output=True, text=True, timeout=30)


def _track(repo: Path, *files) -> str:
    """Write (path, bytes[, mode]) into a fixture repository and commit them."""
    for item in files:
        path = repo / item[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item[1])
        if len(item) > 2:
            path.chmod(item[2])
    assert _sh(repo, "git", "add", "-A").returncode == 0
    assert _sh(repo, "git", "commit", "-qm", "fixture files").returncode == 0
    return _sh(repo, "git", "rev-parse", "HEAD").stdout.strip()


def _set_gitlink(repo: Path, path: str, oid: str) -> None:
    """Set an external commit reference without initializing a submodule."""
    result = _sh(repo, "git", "update-index", "--add", "--cacheinfo", f"160000,{oid},{path}")
    assert result.returncode == 0, result.stderr


def _listing(root: Path, tree: str) -> dict:
    """path → (mode, blob) of every entry of ``tree``, read in the controlled repository ``root``."""
    entries = {}
    for entry in selfdev._snapshot_git(root, "ls-tree", "-rz", "--full-tree", tree).split(b"\0"):
        if entry:
            mode, kind, oid = entry.partition(b"\t")[0].split()
            entries[entry.partition(b"\t")[2]] = (mode, oid)
    return entries


def _blob_id(data: bytes, object_format: str = "sha1") -> bytes:
    """The id Git gives to ``data`` stored as a blob."""
    return hashlib.new(object_format, b"blob %d\0" % len(data) + data).hexdigest().encode("ascii")


def _green() -> dict:
    """A settled unittest report of one passed case."""
    return {**dict.fromkeys(selfdev._SUITE_COUNT_FIELDS, 0),
            "ok": True, "count": 1, "executed_cases": 1, "stopped_early": False}


def _legacy_review_gate(reviewer="", *_, **__):
    text = str(reviewer or "").strip()
    if text.lower().startswith("skip"):
        return {"status": "missing", "note": "пропуск не заменяет независимое ревью"}
    if not text or len(text) < 10:
        return {"status": "missing", "note": "гномье ревью не передано"}
    verdict = selfdev._reviewer_verdict(text)
    return {"status": "ok", "verdict": verdict, "note": text,
            "review_task_id": "code-legacy-fixture", "review_id": "review-0123456789abcdef",
            "reviewer_tree": (__.get("stage").observed["proposal_tree_sha"]
                              if __.get("stage") is not None else "")}


@contextlib.contextmanager
def _frozen_review(test, pid, paths=None):
    """Use the real coordinator, proposal projection and snapshot; stub critic execution."""
    import forge

    test._review_patch.stop()
    task_id = "code-0123abcd"
    wt = str(selfdev.worktree_path(pid).resolve())
    state_dir = Path(test.enterContext(tempfile.TemporaryDirectory(prefix="frozen_review_")))
    with mock.patch.multiple(forge, STATE_DIR=state_dir, TASKS_DIR=state_dir / "tasks"):
        forge._save_task(dict(id=task_id, root=wt, worktree_root=wt, branch="proposal/" + pid,
                              cleanup="selfdev", isolation="proposal-worktree", status="active",
                              goal="update", proposal_id=pid, max_active_workers=None))
        prepared = forge_review.prepare(task_id, paths=paths)
        review_id = prepared["id"]
        directory, record = forge_review._record(task_id, review_id)
        record.update(review_task_id="code-76543210", units=[{"id": "agent-12345678"}])
        status = {**prepared, **record, "verdict": "clear",
                  "critics": [{"unit_id": "agent-12345678", "execution": "done", "verdict": "clear",
                               "result_sha256": hashlib.sha256(b"clear report").hexdigest()}]}
        with mock.patch.object(forge_review, "status", side_effect=lambda *_: dict(status)), \
                mock.patch.object(forge_review, "_record", return_value=(directory, record)):
            yield {"review_task_id": task_id, "review_id": review_id,
                   "tree_sha": prepared["proposal"]["proposal_tree_sha"],
                   "status": status, "record": record, "directory": directory}


def _mk_repo() -> Path:
    d = Path(tempfile.mkdtemp(prefix="selfdev_repo_"))
    _sh(d, "git", "init", "-q", "-b", "master")
    _sh(d, "git", "config", "user.name", "t")
    _sh(d, "git", "config", "user.email", "t@t")
    (d / ".gitignore").write_text(".env\n.proposals/\nignored/\n__pycache__/\n", encoding="utf-8")   # как в живом репо: .env не трекается
    (d / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (d / "soul").mkdir()
    (d / "soul" / "note.md").write_text("# n\n", encoding="utf-8")
    (d / "test_smoke.py").write_text(
        "import unittest\nimport core\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_v(self):\n"
        "        self.assertIn(core.VALUE, (1, 2))\n", encoding="utf-8")
    # The fixture's primary HEAD is a deployed revision; the tests use the
    # production Git snapshot path, not a candidate script or mocked supervisor.
    for name in selfdev._TEST_HARNESS_FILES:
        shutil.copy2(Path(__file__).resolve().parent / name, d / name)
    _sh(d, "git", "add", "-A")
    _sh(d, "git", "commit", "-q", "-m", "init")
    return d


class SelfdevFlow(unittest.TestCase):
    def setUp(self):
        self.repo = _mk_repo()
        self._old_repo = selfdev.REPO
        selfdev.REPO = self.repo
        # леджер/контроль в песочнице PRAXIS_BASE (см. _sandbox) — чистим между тестами
        selfdev.LEDGER.unlink(missing_ok=True)
        selfdev.POLICY_FILE.unlink(missing_ok=True)
        selfdev.clear_restart_request()
        # Most legacy flow cases exercise review/merge, not the process boundary.
        # Model a previously completed run; submit must never start one.
        self._real_run_tests = selfdev.run_tests
        self._gate_patch = mock.patch.object(selfdev, "run_tests", side_effect=AssertionError("unexpected launch"))
        self._gate_patch.start()
        self._submitted_patch = mock.patch.object(selfdev, "_submitted_tests", side_effect=SelfdevFlow._completed_gate)
        self._submitted_patch.start()
        self.addCleanup(self._submitted_patch.stop)
        # These tests exercise review and merge rather than the process receipt.
        # Model a published result at the reader boundary; preserve the real
        # reader for tests of terminal publication and timeout classification.
        read = selfdev._read_test_verification
        self._published_patch = mock.patch.object(selfdev, "_read_test_verification",
            side_effect=lambda pid, vid, *, published_only=False: (
                SelfdevFlow._completed_gate(pid) if published_only
                else read(pid, vid)))
        self._published_patch.start()
        self.addCleanup(self._published_patch.stop)
        # Legacy cases exercise merge mechanics, not Forge receipt validation.
        # ReceiptGate below stops this patch and uses real frozen bytes/tree binding.
        self._review_patch = mock.patch.object(selfdev, "reviewer_gate",
                                               side_effect=_legacy_review_gate)
        self._review_patch.start()
        self.addCleanup(self._review_patch.stop)

    @staticmethod
    def _completed_gate(pid):
        observed = selfdev._test_tree(pid)
        core = (selfdev.worktree_path(pid) / "core.py").read_text(encoding="utf-8")
        failed = "VALUE = 99" in core
        return {"ok": not failed, "status": "failed" if failed else "passed",
                "proposal_id": pid, "verification_id": selfdev._verification_id(pid, observed),
                **observed, "incomplete": False, "exit": int(failed), "count": 1, "skips": 0,
                "whole_case_skips": 0, "executed_cases": 1, "discovery_errors": 0,
                "blocking": failed,
                "summary": "1 тест, ЕСТЬ ПАДЕНИЯ" if failed else "1 тест, зелёные"}

    def _complete_supervisor_fixture(self, directory, raw_status, code, summary=None):
        """Build the privileged artifacts a real settled supervisor would own."""
        request = selfdev._read_receipt(directory / "request.json")
        attempt = request["attempt"]

        def dead_identity():
            proc = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(.05)"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            started = process_liveness.process_started_at(proc.pid)
            self.assertTrue(started)
            self.assertEqual(proc.wait(timeout=3), 0)
            return proc.pid, started

        supervisor_pid, supervisor_started = dead_identity()
        child_pid, child_started = dead_identity()
        custody = directory / attempt / "custody"
        custody.mkdir(parents=True, exist_ok=True)
        nonce = "fixture-" + attempt
        selfdev._write_receipt(directory / "launch.json", {
            "supervisor_pid": supervisor_pid, "supervisor_started_at": supervisor_started,
            "attempt": attempt, "detached": True,
        })
        selfdev._write_receipt(directory / "state.json", {
            "status": raw_status, "child_running": False, "attempt": attempt,
            "command_cwd": request["root"],
            "supervisor_pid": supervisor_pid, "supervisor_started_at": supervisor_started,
            "child_pid": child_pid, "child_started_at": child_started,
            "custody": {"kind": "linux-subreaper-v1", "pid": child_pid,
                        "directory": str(custody), "nonce": nonce},
        })
        settled_code = code if raw_status in {"done", "failed"} else -9
        selfdev._write_receipt(custody / "settled.json", {
            "nonce": nonce, "settled": True, "exit_code": settled_code,
            "subreaper_pid": child_pid,
        })
        if isinstance(summary, dict) and selfdev._suite_evidence(summary):
            executed = [f"unittest:fixture.{n}" for n in range(summary["executed_cases"])]
            skipped = [f"unittest:skipped.{n}" for n in range(summary["whole_case_skips"])]
            summary = dict(schema="praxis-battery.v1", summary=summary, collected=executed + skipped,
                           executed=executed, whole_skips=skipped, fixture_blocked=[], problems=[],
                           skipped=["skip"] * summary["skips"], collection_errors=["error"] * summary["discovery_errors"],
                           failures=["failed"] * (summary["failures"] + summary["errors"] + summary["unexpected_successes"]))
        selfdev._write_receipt(custody / "execution.json", {
            "nonce": nonce, "exit_code": settled_code, "summary": summary,
            "error": "" if isinstance(summary, dict) else "missing fixture summary",
        })
        selfdev._write_receipt(directory / "result.json", {
            "status": raw_status, "code": code, "attempt": attempt,
            "finished": "2026-12-02T00:00:00+00:00", "duration_s": .01,
            "log": str(directory / "command.log"),
        })

    def tearDown(self):
        if getattr(self, "_gate_patch", None) is not None:
            self._gate_patch.stop()
        selfdev.REPO = self._old_repo

    def _begin_and_edit(self, rel: str, content: str, reason="хочу лучше"):
        r = selfdev.begin(reason)
        self.assertTrue(r["ok"], r)
        (Path(r["path"]) / rel).write_text(content, encoding="utf-8")
        return r["id"]

    def test_zones(self):
        self.assertEqual(selfdev.zone_for(["soul/note.md"]), "auto")
        self.assertEqual(selfdev.zone_for(["core.py"]), "review")
        self.assertEqual(selfdev.zone_for(["soul/note.md", "core.py"]), "review")
        self.assertEqual(selfdev.zone_for(["bootguard.py"]), "protected")
        self.assertEqual(selfdev.zone_for(["docker-compose.deploy.yml"]), "protected")
        self.assertEqual(selfdev.zone_for([".env"]), "review")
        self.assertEqual(selfdev.zone_for([]), "review")

    def test_begin_creates_worktree_branch(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self.assertTrue((self.repo / ".proposals" / pid).exists())
        branches = _sh(self.repo, "git", "branch", "--list", f"proposal/{pid}").stdout
        self.assertIn(pid, branches)
        self.assertEqual(selfdev.get(pid)["status"], "building")

    def test_submit_review_zone_merges_her_reviewed_decision(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        msg = selfdev.submit(pid, "поднять VALUE", "для дела", review=RV, reviewer=GN)
        self.assertIn("смёржила сама", msg)
        t = selfdev.get(pid)
        self.assertEqual(t["status"], "merged")
        self.assertEqual(t["zone"], "review")
        self.assertTrue(t["tests"]["ok"], t["tests"])
        self.assertEqual(t["files"], ["core.py"])
        self.assertIn("VALUE = 2", (self.repo / "core.py").read_text())

    def test_submit_merges_and_requests_restart(self):
        # 26.09: VALUE=99 роняет smoke-гейт — иммунитет блокирует автомёрж.
        pid = self._begin_and_edit("core.py", "VALUE = 99\n")
        msg = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        self.assertIn("НЕ смёржено", msg)
        self.assertEqual(selfdev.get(pid)["status"], "proposed")
        # осознанный override_reason открывает мёрж; рестарт просится как раньше
        msg = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN,
                             override_reason="smoke в песочнице не относится к диффу")
        self.assertIn("смёржила сама", msg)
        self.assertIn("VALUE = 99", (self.repo / "core.py").read_text(encoding="utf-8"))
        self.assertEqual(selfdev.get(pid)["status"], "merged")
        self.assertIn("merged", selfdev.restart_requested())
        self.assertFalse((self.repo / ".proposals" / pid).exists())  # прибрано

    def test_auto_zone_merges_itself(self):
        pid = self._begin_and_edit("soul/note.md", "# n\nновая строка\n")
        msg = selfdev.submit(pid, "дописать заметку", review=RV, reviewer=GN)
        self.assertIn("смёржила сама", msg)
        self.assertEqual(selfdev.get(pid)["status"], "merged")
        self.assertIn("новая строка", (self.repo / "soul" / "note.md").read_text(encoding="utf-8"))

    def test_red_tests_block_automerge_immune(self):
        # 26.09: красный гейт блокирует автомёрж (слово Егора). Без override_reason
        # предложение остаётся proposed, красные тесты видны, master не тронут.
        pid = self._begin_and_edit("core.py", "VALUE = 99\n")  # smoke-тест упадёт
        msg = selfdev.submit(pid, "сломать всё", review=RV, reviewer=GN)
        t = selfdev.get(pid)
        self.assertEqual(t["status"], "proposed")
        self.assertFalse(t["tests"]["ok"])
        self.assertIn("ПАДЕНИЯ", t["tests"]["summary"])
        self.assertIn("НЕ смёржено", msg)
        self.assertIn("иммунитет", msg.lower())
        # master живой код не получил VALUE = 99
        self.assertNotIn("99", (self.repo / "core.py").read_text(encoding="utf-8"))

    def test_red_tests_merge_with_conscious_override(self):
        # override_reason — осознанный обход: мёрж проходит, красное остаётся provenance.
        pid = self._begin_and_edit("core.py", "VALUE = 99\n")
        msg = selfdev.submit(pid, "сломать всё", review=RV, reviewer=GN,
                             override_reason="красный smoke не относится к диффу: старый known-fail")
        t = selfdev.get(pid)
        self.assertEqual(t["status"], "merged")
        self.assertIn("смёржила сама", msg)
        self.assertIn("VALUE = 99", (self.repo / "core.py").read_text(encoding="utf-8"))

    def test_protected_zone_is_risk_evidence_not_a_veto(self):
        pid = self._begin_and_edit("bootguard.py", "x = 1\n")
        msg = selfdev.submit(pid, "трогаю рельсы", review=RV, reviewer=GN)
        t = selfdev.get(pid)
        self.assertEqual(t["zone"], "protected")
        self.assertEqual(t["status"], "merged")
        self.assertIn("смёржила сама", msg)

    def test_timeout_holds_the_merge_until_a_run_finishes(self):
        # 24.09: таймаут вливал правку непроверенной (06f33b25). Правка, вешающая тест,
        # даёт ровно такой исход, поэтому мёрж ждёт прогона, который уложится.
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        timeout_result = {
            "ok": False,
            "status": "timed_out",
            "blocking": True,
            "summary": "тесты не уложились в 1200s — проверки нет",
        }
        with mock.patch.object(selfdev, "_submitted_tests", return_value=timeout_result):
            msg = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        item = selfdev.get(pid)
        self.assertEqual(item["status"], "proposed")
        self.assertEqual(item["tests"]["status"], "timed_out")
        self.assertIn("таймаут: завершённого результата нет", selfdev.list_text())
        self.assertIn("НЕ смёржено", msg)
        self.assertIn("Повторный submit", msg)
        self.assertNotIn("гейт прогонится заново", msg)
        self.assertNotIn("VALUE = 2", (self.repo / "core.py").read_text(encoding="utf-8"))

        # После явной проверки исправленного варианта submit видит новый результат.
        (selfdev.worktree_path(pid) / "core.py").write_text("VALUE = 2  # fixed\n", encoding="utf-8")
        msg = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        selfdev.run_tests.assert_not_called()
        item = selfdev.get(pid)
        self.assertEqual(item["status"], "merged")
        self.assertIn("успешно по отчёту unittest", msg)
        self.assertIn("VALUE = 2", (self.repo / "core.py").read_text(encoding="utf-8"))

    def test_run_tests_classifies_timeout_separately(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as spawn:
            spawn.return_value.pid = 4242
            started = self._real_run_tests(pid)
        directory = selfdev.VERIFICATION_DIR / started["verification_id"]
        self._complete_supervisor_fixture(directory, "timed_out", -1)
        request = selfdev._read_receipt(directory / "request.json")
        (directory / request["attempt"] / "custody" / "execution.json").unlink()
        result = self._real_run_tests(pid)
        self.assertIs(result["process_settlement_verified"], True)
        self.assertIsNone(result["suite_report_source"])
        self.assertEqual(self._real_run_tests(pid)["status"], "timed_out")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "timed_out")
        self.assertTrue(result["blocking"])
        self.assertTrue(result["incomplete"])
        self.assertIn("проверки нет", result["summary"])

    def test_failed_status_still_blocks_without_override(self):
        self.assertTrue(selfdev.tests_block_merge({"ok": False, "status": "failed"}))
        self.assertTrue(selfdev.tests_block_merge({"ok": False, "status": "error"}))
        self.assertTrue(selfdev.tests_block_merge({"ok": False, "status": "mystery"}))
        self.assertTrue(selfdev.tests_block_merge({"ok": False, "status": "timed_out"}))
        # Existing ledger rows had no status: preserve their old fail-closed meaning.
        self.assertTrue(selfdev.tests_block_merge({"ok": False, "summary": "old red"}))

    def test_red_checks_can_be_explicitly_overridden_with_provenance(self):
        pid = self._begin_and_edit("core.py", "VALUE = 99\n")
        reason = "smoke фиксирует старый диапазон; новая семантика намеренно расширяет его"
        msg = selfdev.submit(pid, "осознанно расширить VALUE", review=RV, reviewer=GN,
                             override_reason=reason)
        self.assertIn("объяснение", msg)
        item = selfdev.get(pid)
        self.assertEqual(item["status"], "merged")
        self.assertEqual(item["override_reason"], reason)
        self.assertIn("VALUE = 99", (self.repo / "core.py").read_text(encoding="utf-8"))

    def test_reject_writes_journal_signal(self):
        pid = self._begin_and_edit("core.py", "VALUE = 99\n")
        res = selfdev.reject(pid, "не время", by="egor")
        self.assertTrue(res["ok"])
        t = selfdev.get(pid)
        self.assertEqual(t["status"], "rejected")
        self.assertEqual(t["reason"], "не время")
        day = sorted(selfdev.JOURNAL_DIR.glob("*.md"))[-1].read_text(encoding="utf-8")
        self.assertIn("отклонил", day)
        self.assertIn("не время", day)
        self.assertFalse((self.repo / ".proposals" / pid).exists())

    def test_empty_proposal_not_submittable(self):
        r = selfdev.begin("пусто")
        msg = selfdev.submit(r["id"], "ничего", review=RV)
        self.assertIn("нет изменений", msg)

    def test_diff_text_shows_change(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        d = selfdev.diff_text(pid)
        self.assertIn("+VALUE = 2", d)

    def test_notifications_flow(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        ids = [t["id"] for t in selfdev.unnotified()]
        self.assertIn(pid, ids)
        selfdev.mark_notified(pid)
        self.assertNotIn(pid, [t["id"] for t in selfdev.unnotified()])

    def test_already_integrated_proposal_does_not_restart_or_emit_a_merge(self):
        proposal = {"id": "already", "title": "Already integrated", "branch": "old-candidate"}
        intent = {"by": "egor", "override_reason": "", "commit": "existing",
                  "old": "existing", "source": "ancestor", "ref": "refs/heads/main"}
        with (mock.patch.object(selfdev, "_git", return_value=mock.Mock(stdout="")),
              mock.patch.object(selfdev, "_update", return_value=proposal) as update,
              mock.patch.object(selfdev, "_journal"),
              mock.patch.object(selfdev, "_publish_merge_restart") as restart,
              mock.patch.object(selfdev, "_emit_merge_notice") as notice):
            result = selfdev._finish_merge(proposal, intent)
        self.assertTrue(result["ok"])
        self.assertFalse(result["restart_requested"])
        self.assertFalse(update.call_args.kwargs["merge_restart_pending"])
        self.assertIsNone(update.call_args.kwargs["merge_notice_restart"])
        restart.assert_not_called()
        notice.assert_not_called()

    def test_owner_merge_notice_is_retried_after_a_failed_append(self):
        from core import events

        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        with (mock.patch.object(selfdev, 'should_automerge', return_value=False),
              mock.patch.object(events, 'emit', side_effect=[None, {'id': 'notice'}]) as emit):
            selfdev.submit(pid, 'поднять VALUE', review=RV, reviewer=GN)
            result = selfdev.apply(pid)
            self.assertTrue(result['ok'], result)
            self.assertTrue(selfdev.get(pid)['merge_notice_restart'])
            selfdev.reconcile()
            selfdev.reconcile()

        notices = [call for call in emit.call_args_list if call.args[0] == 'deployment_notice']
        self.assertEqual(len(notices), 2)
        self.assertEqual(notices[0].kwargs['dedup_key'], notices[1].kwargs['dedup_key'])
        self.assertIsNone(selfdev.get(pid)['merge_notice_restart'])

    def test_owner_merge_does_not_claim_an_older_restart_request(self):
        from core import events

        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        self.assertTrue(selfdev.request_restart('older request'))
        with (mock.patch.object(selfdev, 'should_automerge', return_value=False),
              mock.patch.object(events, 'emit', return_value={'id': 'notice'}) as emit):
            selfdev.submit(pid, 'поднять VALUE', review=RV, reviewer=GN)
            result = selfdev.apply(pid)
            self.assertTrue(result['ok'], result)
            self.assertFalse(result['restart_requested'])
            self.assertIn('older request', selfdev.restart_requested())
            self.assertTrue(selfdev.get(pid)['merge_restart_pending'])
            emit.assert_not_called()
            selfdev.clear_restart_request()
            selfdev.reconcile()
            restart = selfdev.restart_requested()
            self.assertIn(f'proposal {pid} merged', restart)
            self.assertTrue(emit.call_args.args[2]['restart_request'])
            self.assertTrue(selfdev.clear_restart_request(restart))
            selfdev.reconcile()
            self.assertFalse(selfdev.restart_requested())
            self.assertEqual(emit.call_count, 1)

    def test_policy_file_extends_auto(self):
        selfdev.POLICY_FILE.parent.mkdir(parents=True, exist_ok=True)
        selfdev.POLICY_FILE.write_text(json.dumps({"auto": ["soul/*", "test_*.py"]}), encoding="utf-8")
        self.assertEqual(selfdev.zone_for(["test_smoke.py"]), "auto")
        self.assertEqual(selfdev.zone_for(["bootguard.py"]), "protected")  # пол не переопределить

    def test_restart_request_roundtrip(self):
        selfdev.request_restart("проверка")
        self.assertIn("проверка", selfdev.restart_requested())
        selfdev.clear_restart_request()
        self.assertEqual(selfdev.restart_requested(), "")


class ReviewIsHers(unittest.TestCase):
    """PASS 16.4: «код она ревьюит сама» — submit без её ревью не уходит."""

    # та же песочница, что у SelfdevFlow (методы — обычные функции, переиспользуем)
    setUp = SelfdevFlow.setUp
    tearDown = SelfdevFlow.tearDown
    _begin_and_edit = SelfdevFlow._begin_and_edit

    def test_submit_without_review_refused(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        msg = selfdev.submit(pid, "поднять VALUE")
        self.assertIn('proposal(action="diff"', msg, "отказ обязан подсказать посмотреть дифф")
        self.assertEqual(selfdev.get(pid)["status"], "building", "предложение осталось открытым")
        self.assertIn("VALUE = 1", (self.repo / "core.py").read_text())

    def test_token_review_refused(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        msg = selfdev.submit(pid, "поднять VALUE", review="ок, норм")
        self.assertIn("отписка", msg)
        self.assertEqual(selfdev.get(pid)["status"], "building")

    def test_review_copying_title_refused(self):
        title = "поднять VALUE до двойки ради smoke-теста и проверки контура"
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        msg = selfdev.submit(pid, title, review=title)
        self.assertIn("title", msg)
        self.assertEqual(selfdev.get(pid)["status"], "building")

    def test_review_and_checked_reach_ledger_and_journal(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        selfdev.submit(pid, "поднять VALUE", review=RV, checked="тесты + прогнала smoke руками",
                       reviewer=GN)
        t = selfdev.get(pid)
        self.assertEqual(t["review"], RV)
        self.assertIn("smoke", t["checked"])
        self.assertTrue(t.get("fingerprint"), "отпечаток диффа обязан сохраниться")
        day = sorted(selfdev.JOURNAL_DIR.glob("*.md"))[-1].read_text(encoding="utf-8")
        self.assertIn("моё ревью", day)
        self.assertIn("проверено:", day)

    def test_diff_visible_before_submit(self):
        """Она читает дифф ДО submit — незакоммиченные правки видны (по ним пишется ревью)."""
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        d = selfdev.diff_text(pid)
        self.assertIn("+VALUE = 2", d)
        # и новый файл тоже виден (add -A внутри diff_text); содержимое ASCII —
        # чтобы локальный прогон на Windows-локали не спотыкался о декодировку git
        pid2 = self._begin_and_edit("soul/idea.md", "# idea-mark\n")
        self.assertIn("idea-mark", selfdev.diff_text(pid2))

    def test_identical_rejected_diff_capped_at_three(self):
        """Three manually rejected byte-identical diffs require an explicit repeat reason."""
        rejected = []
        for _ in range(3):
            pid = self._begin_and_edit("core.py", "VALUE = 99\n")
            # The cap is about repeated rejected proposals, not a hidden owner approval path.
            # Seed those historical ledger decisions directly; submit itself now merges.
            diff = selfdev.diff_text(pid)
            rejected.append(selfdev._fingerprint(diff))
            selfdev._update(pid, status="rejected", reason="не время",
                            fingerprint=rejected[-1], title="поднять VALUE")
            selfdev._cleanup(pid, drop_branch=True)
        pid4 = self._begin_and_edit("core.py", "VALUE = 99\n")
        msg = selfdev.submit(pid4, "поднять VALUE", review=RV, reviewer=GN)
        self.assertIn("подход", msg, "4-я подача того же диффа должна упереться в кап")
        self.assertEqual(selfdev.get(pid4)["status"], "building")
        # изменившийся дифф обнуляет счёт — мёржится как новое собственное решение
        pid5 = self._begin_and_edit("core.py", "VALUE = 2  # другой путь\n")
        msg5 = selfdev.submit(pid5, "поднять VALUE иначе", review=RV, reviewer=GN)
        self.assertEqual(selfdev.get(pid5)["status"], "merged", msg5)


class GnomeGate(SelfdevFlow):
    """28.09 (#43744/#43746): гномье ревью — гейт мёржа наравне с тестами, в самой рельсе."""

    def test_missing_reviewer_refused_before_gate(self):
        # Пустой reviewer — отказ до тестов, предложение не burned.
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        msg = selfdev.submit(pid, "поднять VALUE", review=RV)
        self.assertIn("гномье ревью", msg)
        self.assertEqual(selfdev.get(pid)["status"], "building")
        selfdev._submitted_tests.assert_not_called()
        self.assertIn("VALUE = 1", (self.repo / "core.py").read_text(encoding="utf-8"))

    def test_skip_without_reason_refused(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        msg = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer="skip:")
        self.assertIn("пропуск не заменяет независимое ревью", msg)
        self.assertEqual(selfdev.get(pid)["status"], "building")

    def test_skip_with_reason_cannot_submit_even_with_override(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        msg = selfdev.submit(pid, "поднять VALUE", review=RV, override_reason="намеренно",
                             reviewer="skip: тривиальная правка, гном не нужен по пакетной приёмке")
        self.assertIn("пропуск не заменяет независимое ревью", msg)
        self.assertEqual(selfdev.get(pid)["status"], "building")
        selfdev._submitted_tests.assert_not_called()
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_blocked_verdict_cannot_be_overridden_without_a_receipt(self):
        self._review_patch.stop()
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        for override in ("", "находка гнома относится к другому файлу, не к этому диффу"):
            msg = selfdev.submit(pid, "поднять VALUE", review=RV,
                                 reviewer="VERDICT: BLOCKED — гном нашёл дыру в проверке ветвления",
                                 override_reason=override)
            self.assertIn("квитанц", msg)
            self.assertEqual(selfdev.get(pid)["status"], "building")
            self.assertNotIn("VALUE = 2", (self.repo / "core.py").read_text(encoding="utf-8"))

    def test_token_reviewer_verdict_refused(self):
        self._review_patch.stop()
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        msg = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer="ок")
        self.assertIn("квитанц", msg)
        self.assertEqual(selfdev.get(pid)["status"], "building")

    def test_verdict_extraction_variants(self):
        for text, expect in [
            ("VERDICT: APPROVED — чисто", "approved"),
            ("Вердикт: BLOCKED по трём пунктам", "blocked"),
            ("## Вердикт: **BLOCKED**", "blocked"),
            ("смотрел, всё чисто, замечаний нет", None),
            ("VERDICT: CLEAR", "approved"),
        ]:
            self.assertEqual(selfdev._reviewer_verdict(text), expect, text)
        self._review_patch.stop()
        for text in ("", "VERDICT: APPROVED — чисто", "смотрел, всё чисто, замечаний нет",
                     "skip: причина длиннее сорока символов, осознанная"):
            self.assertEqual(selfdev.reviewer_gate(text)["status"], "missing", text)


class ReceiptGate(SelfdevFlow):
    def test_finish_recovers_exact_published_checkout_before_proposal_sweep(self):
        import forge
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        with _frozen_review(self, pid) as review, \
                mock.patch.object(forge, '_finish_survey', return_value={}):
            tid = review['review_task_id']
            args = dict(action='finish', task_id=tid, title='НЕ смёржено', review=RV,
                        reviewer=GN, review_id=review['review_id'], skip_tests=True)
            execution = dict(run_id='run-restart', call_id='hand-inner-1', tool='coding_session', args=args)
            with mock.patch.object(selfdev, '_finish_merge', side_effect=OSError('crash after checkout')):
                with self.assertRaisesRegex(OSError, 'after checkout'):
                    forge.finish(_execution=execution, **{k: v for k, v in args.items() if k != 'action'})
            intent = selfdev.get(pid)['merge_intent']
            self.assertTrue(forge.get(tid)['finish_pending'])
            with mock.patch.object(selfdev, 'apply', side_effect=AssertionError('merge replay')), \
                    mock.patch.object(selfdev, 'submit', side_effect=AssertionError('submit replay')), \
                    mock.patch.object(selfdev, 'reviewer_gate', side_effect=AssertionError('new review decision')), \
                    mock.patch.object(selfdev, '_cleanup', side_effect=AssertionError('WAL cleanup')), \
                    mock.patch.object(selfdev, '_publish_merge_restart', side_effect=AssertionError('WAL restart')):
                self.assertIsNone(forge.operation_receipt(**dict(execution, call_id='outer')))
                self.assertEqual(selfdev.get(pid)['status'], 'proposed')
                with selfdev._file_lock(selfdev.LEDGER.parent / '.state' / 'proposals.lock'):
                    self.assertIsNone(forge.operation_receipt(**execution))
                    self.assertEqual(selfdev.get(pid)['merge_intent'], intent)
                verdict, proof = forge.operation_receipt(**execution)
                self.assertEqual(verdict, 'completed')
                self.assertEqual((proof['state'], proof['merge_sha']), ('merged', intent['commit']))
                self.assertEqual(proof['review_id'], review['review_id'])
                self.assertEqual(proof['test_status'], 'skipped')
                self.assertTrue(selfdev.worktree_path(pid).exists())
                self.assertFalse(selfdev.restart_requested())
                self.assertTrue(selfdev.get(pid)['merge_restart_pending'])
                self.assertEqual(forge.get(tid)['status'], 'done')
                self.assertEqual(forge.operation_receipt(**execution)[1], proof)
                self.assertEqual(forge.reconcile_submitted_tasks(), 0)
            selfdev.reconcile()
            restart = selfdev.restart_requested()
            self.assertIn(f'proposal {pid} merged', restart)
            self.assertTrue(selfdev.clear_restart_request(restart))
            selfdev.reconcile()
            self.assertFalse(selfdev.restart_requested())
            selfdev._submitted_tests.assert_not_called()

    def test_submit_receipt_survives_interrupted_cleanup(self):
        import forge
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        with _frozen_review(self, pid) as review:
            args = dict(id=pid, action='submit', title='update', review=RV, reviewer=GN,
                        review_task_id=review['review_task_id'], review_id=review['review_id'], skip_tests=True)
            execution = dict(run_id='submit', call_id='cleanup', tool='proposal', args=args)
            with mock.patch.object(selfdev, '_cleanup', side_effect=OSError('cleanup interrupted')):
                with self.assertRaisesRegex(OSError, 'cleanup interrupted'):
                    selfdev.submit(pid, _execution=execution,
                                   **{k: v for k, v in args.items() if k not in ('action', 'id')})
            row = selfdev.get(pid)
            self.assertEqual(row['status'], 'merged')
            self.assertIsNone(row['merge_intent'])
            self.assertEqual(forge.operation_receipt(**execution)[1]['merge_sha'], row['merge_commit'])
            self.assertTrue(selfdev.worktree_path(pid).exists())
            self.assertFalse(selfdev.restart_requested())

    def test_direct_submit_replay_retains_running_gate_and_refuses_other_input(self):
        import forge
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        with _frozen_review(self, pid) as review:
            args = dict(action='submit', id=pid, title='поднять VALUE', review=RV, reviewer=GN,
                        review_task_id=review['review_task_id'], review_id=review['review_id'])
            execution = dict(run_id='run-1', call_id='call-1', tool='proposal', args=args)
            def running(subject):
                observed = selfdev._test_tree(subject)
                return dict(status='running', verification_id='verification-test', **observed)
            with mock.patch.object(selfdev, '_submitted_tests', side_effect=running) as tests:
                first = self._submit(pid, review, _execution=execution)
                repeated = self._submit(pid, review, _execution=execution)
                tests.assert_called_once()
            self.assertEqual(json.loads(first), json.loads(repeated))
            self.assertEqual(forge.operation_receipt(**execution)[1]['state'], 'running')
            changed = dict(execution, args=dict(args, skip_tests=True))
            self.assertIsNone(forge.operation_receipt(**changed))
            with self.assertRaises(ValueError):
                self._submit(pid, review, skip_tests=True, _execution=changed)
            self.assertEqual(selfdev.get(pid)['status'], 'proposed')

    def test_submit_blocked_before_test_has_an_exact_failure_not_a_merge(self):
        import forge
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        args = dict(id=pid, action='submit', title='смёржено', review='')
        execution = dict(run_id='run-1', call_id='call-1', tool='proposal', args=args)
        first = selfdev.submit(pid, args['title'], _execution=execution)
        self.assertEqual(first.receipt['state'], 'blocked')
        self.assertEqual(forge.operation_receipt(**execution)[0], 'failed')
        self.assertIsNone(forge.operation_receipt(**dict(execution, run_id='run-2')))
        selfdev._submitted_tests.assert_not_called()

    def _submit(self, pid, receipt, **extra):
        return selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN,
                              review_task_id=receipt["review_task_id"],
                              review_id=receipt["review_id"], **extra)

    def test_unfinished_report_and_override_do_not_replace_receipt_on_submit(self):
        self._review_patch.stop()
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        for reviewer in ("отчёт ещё пишется, вердикт не вынесен", GN):
            msg = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=reviewer,
                                 override_reason="обойти незавершённое ревью")
            self.assertIn("квитанц", msg)
            self.assertEqual(selfdev.get(pid)["status"], "building")
        selfdev._submitted_tests.assert_not_called()

    def test_nonclear_incomplete_or_stale_receipt_never_authorizes_submit(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid) as receipt:
            for changes in ({"verdict": "findings"}, {"verdict": "insufficient"},
                            {"current_eligibility": "stale", "stale_sources": ["candidate"]},
                            {"critics": [{"unit_id": "agent-reviewer", "execution": "running",
                                          "verdict": "insufficient", "result_sha256": ""}]}):
                receipt["status"].update(changes)
                msg = self._submit(pid, receipt, override_reason="не обходить CLEAR")
                self.assertIn("ревью", msg.lower())
                self.assertEqual(selfdev.get(pid)["status"], "building")
                receipt["status"].update(verdict="clear", current_eligibility="current",
                                         stale_sources=[], critics=[{
                                             "unit_id": "agent-reviewer", "execution": "done",
                                             "verdict": "clear",
                                             "result_sha256": hashlib.sha256(b"clear").hexdigest()}])
            receipt["record"]["review_task_id"] = receipt["review_task_id"]
            msg = self._submit(pid, receipt, override_reason="не обходить независимость")
            self.assertIn("отдельной reviewer-задаче", msg)
            self.assertEqual(selfdev.get(pid)["status"], "building")
        selfdev._submitted_tests.assert_not_called()

    def test_frozen_review_of_another_tree_is_refused(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid) as receipt:
            (selfdev.worktree_path(pid) / "core.py").write_text("VALUE = 3\n", encoding="utf-8")
            msg = self._submit(pid, receipt)
            self.assertIn("tree", msg.lower())
            self.assertEqual(selfdev.get(pid)["status"], "building")
        selfdev._submitted_tests.assert_not_called()

    def test_skip_tests_binds_real_clear_receipt_to_exact_literal_tree(self):
        _track(self.repo, ("memory/runtime.md", b"not review source\n"))
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / ".gitattributes").write_text("crlf.txt text\n", encoding="utf-8")
        (wt / "crlf.txt").write_bytes(b"first\r\nsecond\r\n")
        (wt / "script.py").write_text("print('ok')\n", encoding="utf-8")
        (wt / "script.py").chmod(0o755)
        with _frozen_review(self, pid) as receipt, \
                mock.patch.object(selfdev, "should_automerge", return_value=False):
            subject = forge_review.validate_snapshot(receipt['directory'], receipt['record']['subject_sha256'])
            self.assertNotIn('memory/runtime.md', subject['manifests']['candidate'])
            msg = self._submit(pid, receipt, skip_tests=True)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", msg)
            selfdev._submitted_tests.assert_not_called()
        row = selfdev.get(pid)
        self.assertEqual(row["review_task_id"], receipt["review_task_id"])
        self.assertEqual(row["review_id"], receipt["review_id"])
        self.assertEqual(row["reviewer_tree"], receipt["tree_sha"])
        commit = row["reviewed_commit"]
        blob = subprocess.run(["git", "-C", str(self.repo), "cat-file", "blob", f"{commit}:crlf.txt"],
                              capture_output=True, check=True, timeout=30).stdout
        self.assertEqual(blob, b"first\r\nsecond\r\n")
        self.assertEqual(_sh(self.repo, "git", "ls-tree", commit, "script.py").stdout.split()[0],
                         "100755")

    def test_proposal_paths_assertion_covering_exact_diff_authorizes_submit(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid, ["core.py"]) as receipt, \
                mock.patch.object(selfdev, "should_automerge", return_value=False):
            msg = self._submit(pid, receipt, skip_tests=True)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", msg)
            selfdev._submitted_tests.assert_not_called()

    def test_proposal_paths_assertion_must_not_omit_a_changed_file(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / "test_smoke.py").write_text("# changed too\n", encoding="utf-8")
        with self.assertRaisesRegex(forge_review.PreflightRefusal, "complete target_old"), \
                _frozen_review(self, pid, ["core.py"]):
            self.fail("partial review reached the critic")
        self.assertEqual(selfdev.get(pid)["status"], "building")
        selfdev._submitted_tests.assert_not_called()

    def test_proposal_paths_assertion_must_not_add_an_unchanged_file(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with self.assertRaisesRegex(forge_review.PreflightRefusal, "complete target_old"), \
                _frozen_review(self, pid, ["core.py", "test_smoke.py"]):
            self.fail("review with an extra path reached the critic")
        self.assertEqual(selfdev.get(pid)["status"], "building")
        selfdev._submitted_tests.assert_not_called()

    def test_proposal_paths_assertion_of_other_bytes_is_refused(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid, ["core.py"]) as receipt:
            (selfdev.worktree_path(pid) / "core.py").write_text("VALUE = 3\n", encoding="utf-8")
            msg = self._submit(pid, receipt, skip_tests=True)
            self.assertIn("tree", msg.lower())
            self.assertEqual(selfdev.get(pid)["status"], "building")
        selfdev._submitted_tests.assert_not_called()

    def test_proposal_paths_assertion_binds_a_real_deletion(self):
        started = selfdev.begin("удалить core в fixture")
        self.assertTrue(started["ok"], started)
        pid = started["id"]
        (selfdev.worktree_path(pid) / "core.py").unlink()
        with _frozen_review(self, pid, ["core.py"]) as receipt, \
                mock.patch.object(selfdev, "should_automerge", return_value=False):
            msg = self._submit(pid, receipt, skip_tests=True)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", msg)
            selfdev._submitted_tests.assert_not_called()

    def test_changed_gitlink_requires_more_than_a_source_snapshot(self):
        _set_gitlink(self.repo, "vendor/dep", "1" * 40)
        self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "gitlink").returncode, 0)
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        _set_gitlink(selfdev.worktree_path(pid), "vendor/dep", "2" * 40)
        with self.assertRaisesRegex(forge_review.PreflightRefusal, "regular files"), _frozen_review(self, pid):
            self.fail("changed gitlink reached the critic")
        self.assertEqual(selfdev.get(pid)["status"], "building")

    def test_changed_gitlink_publishes_exact_commit_and_preserves_live_workcopy(self):
        # Exercise the Git publisher in isolation with SelfdevFlow's stub gate.
        # Real proposal reviews refuse changed gitlinks before freeze (above).
        old_oid, new_oid = "1" * 40, "2" * 40
        _set_gitlink(self.repo, "vendor/dep", old_oid)
        self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "gitlink").returncode, 0)
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        _set_gitlink(selfdev.worktree_path(pid), "vendor/dep", new_oid)
        with mock.patch.object(selfdev, "should_automerge", return_value=False):
            message = selfdev.submit(pid, "gitlink", review=RV, reviewer=GN, skip_tests=True)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", message)
            reviewed = selfdev.get(pid)["reviewed_commit"]
            row = _sh(self.repo, "git", "ls-tree", reviewed, "vendor/dep").stdout.split()
            self.assertEqual(row[:3], ["160000", "commit", new_oid])

            # An index/tree mismatch at the old destination fails closed.
            _set_gitlink(self.repo, "vendor/dep", "3" * 40)
            self.assertFalse(selfdev.apply(pid)["ok"])
            _set_gitlink(self.repo, "vendor/dep", old_oid)

            # Publication changes only the reference; an existing work copy is opaque.
            payload = self.repo / "vendor/dep/private-input"
            payload.parent.mkdir(parents=True)
            payload.write_bytes(b"leave this runtime directory untouched")
            parent = selfdev.get(pid)["target_old"]
            old_tree = _sh(self.repo, "git", "rev-parse", f"{parent}^{{tree}}").stdout.strip()
            selfdev._checkout_witness(old_tree, {b"vendor/dep"})
            result = selfdev.apply(pid)
            self.assertTrue(result["ok"], result)
            self.assertEqual(payload.read_bytes(), b"leave this runtime directory untouched")
            merged = selfdev.get(pid)["merge_commit"]
            row = _sh(self.repo, "git", "ls-tree", merged, "vendor/dep").stdout.split()
            self.assertEqual(row[:3], ["160000", "commit", new_oid])

    def _assert_checkout_gitlink_fails_before_read(self, kind):
        _set_gitlink(self.repo, "vendor/dep", "1" * 40)
        self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "gitlink").returncode, 0)
        tree = _sh(self.repo, "git", "rev-parse", "HEAD^{tree}").stdout.strip()
        path = self.repo / "vendor/dep"
        path.parent.mkdir(parents=True, exist_ok=True)
        if kind == "file":
            path.write_bytes(b"must not be read")
            guard = mock.patch.object(selfdev, "_file_blob_id",
                                      side_effect=AssertionError("gitlink work copy was read"))
        else:
            path.symlink_to("payload")
            guard = mock.patch.object(selfdev.os, "readlink",
                                      side_effect=AssertionError("gitlink work copy was read"))
        with guard, self.assertRaisesRegex(RuntimeError, "тип gitlink"):
            selfdev._checkout_witness(tree, {b"vendor/dep"})

    def test_checkout_file_at_gitlink_path_fails_before_read(self):
        self._assert_checkout_gitlink_fails_before_read("file")

    @unittest.skipUnless(os.name == "posix", "POSIX symlink semantics")
    def test_checkout_symlink_at_gitlink_path_fails_before_read(self):
        self._assert_checkout_gitlink_fails_before_read("symlink")

    def test_skip_tests_apply_rechecks_valid_clear_receipt(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid) as receipt, \
                mock.patch.object(selfdev, "should_automerge", return_value=False):
            msg = self._submit(pid, receipt, skip_tests=True)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", msg)
            selfdev._submitted_tests.assert_not_called()
            result = selfdev.apply(pid, override_reason="override не заменяет ревью")
            self.assertTrue(result["ok"], result)
            self.assertGreaterEqual(forge_review.status.call_count, 3)
        self.assertEqual(selfdev.get(pid)["status"], "merged")

    def test_apply_binds_the_original_review_subject_digest(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid) as receipt, \
                mock.patch.object(selfdev, "should_automerge", return_value=False):
            msg = self._submit(pid, receipt, skip_tests=True)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", msg)
            self.assertEqual(selfdev.get(pid)["reviewer_subject_sha256"], receipt["record"]["subject_sha256"])
            selfdev._update(pid, reviewer_subject_sha256="0" * 64)
            self.assertFalse(selfdev.apply(pid)["ok"])
            self.assertFalse(selfdev.get(pid).get("merge_intent"))
            self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_apply_of_a_pending_legacy_snapshot_requires_a_new_proposal_review(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid) as receipt, \
                mock.patch.object(selfdev, "should_automerge", return_value=False):
            msg = self._submit(pid, receipt, skip_tests=True)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", msg)
            # Reconstruct a retained submission with the exact same draft, task,
            # selected file and after-image, but no target or before-image proof.
            subject = {"schema": 1, "task_id": receipt["review_task_id"], "id": receipt["review_id"],
                       "scope": "selected paths", "manifests": {"candidate": forge_review.inventory(
                           selfdev.worktree_path(pid), ["core.py"])}}
            raw = forge_review.encoded(subject)
            digest = forge_review.digest(raw)
            (receipt["directory"] / "subject.json").write_bytes(raw)
            for record in (receipt["record"], receipt["status"]):
                record.update(selected_paths=["core.py"], subject_sha256=digest)
            receipt["status"].update(scope=subject["scope"])
            receipt["status"].pop("proposal")
            selfdev._update(pid, reviewer_subject_sha256=digest)
            self.assertEqual(forge_review.validate_snapshot(receipt["directory"], digest), subject)
            self.assertFalse(selfdev.apply(pid, override_reason="not a substitute")["ok"])
            self.assertFalse(selfdev.get(pid).get("merge_intent"))
            self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_apply_checks_receipt_again_immediately_before_merge_intent(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid) as receipt, \
                mock.patch.object(selfdev, "should_automerge", return_value=False):
            msg = self._submit(pid, receipt, skip_tests=True)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", msg)
            calls = 0
            def late_findings(*_):
                nonlocal calls
                calls += 1
                return {**receipt["status"], "verdict": "clear" if calls < 3 else "findings"}
            forge_review.status.side_effect = late_findings
            result = selfdev.apply(pid)
            self.assertFalse(result["ok"], result)
            self.assertEqual(calls, 3)
            self.assertFalse(selfdev.get(pid).get("merge_intent"))
            self.assertNotIn("VALUE = 2", (self.repo / "core.py").read_text(encoding="utf-8"))

    def test_apply_rechecks_receipt_and_missing_ids_even_with_override_and_skip(self):
        for changes in ({"verdict": "findings"},
                        {"current_eligibility": "stale", "stale_sources": ["candidate"]}):
            pid = self._begin_and_edit("core.py", "VALUE = 2\n")
            with _frozen_review(self, pid) as receipt, \
                    mock.patch.object(selfdev, "should_automerge", return_value=False):
                msg = self._submit(pid, receipt, skip_tests=True)
                self.assertEqual(selfdev.get(pid)["status"], "proposed", msg)
                receipt["status"].update(changes)
                self.assertFalse(selfdev.apply(pid, override_reason="обход запрещён")["ok"])
                self.assertNotIn("VALUE = 2", (self.repo / "core.py").read_text(encoding="utf-8"))
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _frozen_review(self, pid) as receipt, \
                mock.patch.object(selfdev, "should_automerge", return_value=False):
            self._submit(pid, receipt, skip_tests=True)
            selfdev._update(pid, review_task_id="", review_id="",
                            reviewer_raw="отчёт без распознанного вердикта")
            self.assertFalse(selfdev.apply(pid, override_reason="обход запрещён")["ok"])


class ReconcileShells(SelfdevFlow):
    """Оболочки после рестартов: submit падал на гейте между коммитом и _update —
    реконсайлер прибирает беспредметные и возвращает титулы, не решая за Праксис."""

    def test_submit_persists_title_before_the_gate(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with mock.patch.object(selfdev, "_submitted_tests", side_effect=SystemExit("рестарт при сверке")):
            with self.assertRaisesRegex(SystemExit, "рестарт при сверке"):
                selfdev.submit(pid, "поднять VALUE", "для дела", review=RV, reviewer=GN)
        row = selfdev.get(pid)
        self.assertEqual(row["status"], "building")
        self.assertEqual(row["title"], "поднять VALUE", "титул фиксируется ДО гейта")

    def test_reconcile_restores_title_from_branch_commit(self):
        pid = self._begin_and_edit("core.py", "VALUE = 3\n")
        wt = selfdev.worktree_path(pid)
        _sh(wt, "git", "add", "-A")
        _sh(wt, "git", "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
            "commit", "-q", "-m", f"proposal {pid}: живой титул из коммита")
        out = selfdev.reconcile()
        self.assertEqual(out["restored"], 1)
        row = selfdev.get(pid)
        self.assertEqual(row["status"], "building", "решение о submit остаётся за ней")
        self.assertEqual(row["title"], "живой титул из коммита")

    def test_reconcile_closes_empty_diff_shell(self):
        r = selfdev.begin("пустая оболочка")
        pid = r["id"]
        out = selfdev.reconcile()
        self.assertEqual(out["closed"], 1)
        row = selfdev.get(pid)
        self.assertEqual(row["status"], "rejected")
        self.assertIn("не изменил бы живое дерево", row["reason"])
        branches = _sh(self.repo, "git", "branch", "--list", f"proposal/{pid}").stdout
        self.assertNotIn(pid, branches, "ветка пустой оболочки убрана")

    def test_reconcile_closes_shell_with_missing_branch(self):
        r = selfdev.begin("оболочка без ветки")
        pid = r["id"]
        _sh(self.repo, "git", "worktree", "remove", "--force",
            str(selfdev.worktree_path(pid)))
        _sh(self.repo, "git", "branch", "-D", f"proposal/{pid}")
        out = selfdev.reconcile()
        self.assertEqual(out["closed"], 1)
        self.assertIn("ветка предложения пропала", selfdev.get(pid)["reason"])

    def test_reconcile_closes_work_that_the_live_tree_already_contains(self):
        """Ветка писалась против кода двухнедельной давности, а она с тех пор сама
        поправила то же место живой правкой. Старый `main...branch` этого не видел
        никогда: он спрашивал «что ветка изменила относительно СВОЕГО прошлого», и
        ответ оставался непустым навсегда. На 01.08 так висели 35 предложений."""
        pid = self._begin_and_edit("core.py", "VALUE = 42\n")
        wt = selfdev.worktree_path(pid)
        _sh(wt, "git", "add", "-A")
        _sh(wt, "git", "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
            "commit", "-q", "-m", f"proposal {pid}: то же самое, но раньше")
        # живое дерево пришло к тому же результату своим путём
        (self.repo / "core.py").write_text("VALUE = 42\n", encoding="utf-8")
        _sh(self.repo, "git", "add", "-A")
        _sh(self.repo, "git", "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
            "commit", "-q", "-m", "self-edit: то же самое, живой рукой")

        self.assertEqual(selfdev.live_effect(f"proposal/{pid}")[0], "noop")
        out = selfdev.reconcile()
        self.assertEqual(out["closed"], 1)
        self.assertIn("уже в нём", selfdev.get(pid)["reason"])

    def test_reconcile_records_the_diff_but_never_decides(self):
        """Реестр обязан говорить правду о предложении, но закрытие — её решение."""
        pid = self._begin_and_edit("core.py", "VALUE = 7\n")
        wt = selfdev.worktree_path(pid)
        _sh(wt, "git", "add", "-A")
        _sh(wt, "git", "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
            "commit", "-q", "-m", f"proposal {pid}: настоящая правка")
        self.assertEqual(selfdev.get(pid).get("diffstat") or "", "")

        out = selfdev.reconcile()
        row = selfdev.get(pid)
        self.assertEqual(row["status"], "building", "реконсайлер не решает за неё")
        self.assertEqual(out["described"], 1, "правда о диффе считается отдельно от титулов")
        self.assertTrue(str(row.get("diffstat") or "").strip(),
                        "карточка предложения по-прежнему врёт «без диффа»")

    def test_live_effect_names_a_conflict_instead_of_promising_a_merge(self):
        pid = self._begin_and_edit("core.py", "VALUE = 'ветка'\n")
        wt = selfdev.worktree_path(pid)
        _sh(wt, "git", "add", "-A")
        _sh(wt, "git", "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
            "commit", "-q", "-m", f"proposal {pid}: своя версия")
        (self.repo / "core.py").write_text("VALUE = 'живое дерево'\n", encoding="utf-8")
        _sh(self.repo, "git", "add", "-A")
        _sh(self.repo, "git", "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
            "commit", "-q", "-m", "self-edit: другая версия того же места")

        effect, stat = selfdev.live_effect(f"proposal/{pid}")
        self.assertEqual(effect, "conflict")
        self.assertIn("конфликт", stat)
        selfdev.reconcile()
        self.assertEqual(selfdev.get(pid)["status"], "building",
                         "конфликт — повод сказать правду, а не закрыть за неё")

    def test_reconcile_leaves_titled_real_work_alone(self):
        pid = self._begin_and_edit("core.py", "VALUE = 4\n")
        wt = selfdev.worktree_path(pid)
        _sh(wt, "git", "add", "-A")
        _sh(wt, "git", "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
            "commit", "-q", "-m", f"proposal {pid}: настоящая работа")
        selfdev.reconcile()
        selfdev.reconcile()  # идемпотентно
        row = selfdev.get(pid)
        self.assertEqual(row["status"], "building")
        self.assertEqual(row["title"], "настоящая работа")

    def test_reject_does_not_finalize_when_forced_worktree_removal_fails(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        real_git = selfdev._git

        def fail_remove(*args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                return subprocess.CompletedProcess(args, 1, "", "simulated removal failure")
            return real_git(*args, **kwargs)

        with mock.patch.object(selfdev, "_git", side_effect=fail_remove):
            result = selfdev.reject(pid, "not now")
        self.assertFalse(result["ok"])
        self.assertEqual(selfdev.get(pid)["status"], "building")
        self.assertTrue(selfdev.worktree_path(pid).is_dir())
        self.assertEqual(_sh(self.repo, "git", "branch", "--list", f"proposal/{pid}").stdout.strip().removeprefix("+ "),
                         f"proposal/{pid}")

    def test_reject_does_not_finalize_when_branch_deletion_fails(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        real_git = selfdev._git

        def fail_branch(*args, **kwargs):
            if args[:2] == ("branch", "-D"):
                return subprocess.CompletedProcess(args, 1, "", "simulated branch failure")
            return real_git(*args, **kwargs)

        with mock.patch.object(selfdev, "_git", side_effect=fail_branch):
            result = selfdev.reject(pid, "not now")
        self.assertFalse(result["ok"])
        self.assertEqual(selfdev.get(pid)["status"], "building")
        self.assertFalse(selfdev.worktree_path(pid).exists())
        self.assertEqual(_sh(self.repo, "git", "branch", "--list", f"proposal/{pid}").stdout.strip().removeprefix("+ "),
                         f"proposal/{pid}")

    def test_reconcile_spares_shell_when_branch_deletion_fails(self):
        pid = selfdev.begin("empty shell")["id"]
        real_git = selfdev._git

        def fail_branch(*args, **kwargs):
            if args[:2] == ("branch", "-D"):
                return subprocess.CompletedProcess(args, 1, "", "simulated branch failure")
            return real_git(*args, **kwargs)

        with mock.patch.object(selfdev, "_git", side_effect=fail_branch):
            result = selfdev.reconcile()
        self.assertEqual((result["closed"], result["spared"]), (0, 1))
        self.assertEqual(selfdev.get(pid)["status"], "building")
        self.assertEqual(_sh(self.repo, "git", "branch", "--list", f"proposal/{pid}").stdout.strip().removeprefix("+ "),
                         f"proposal/{pid}")

    def test_cleanup_git_interruptions_return_false(self):
        failures = (OSError("simulated I/O failure"),
                    subprocess.TimeoutExpired("git", selfdev.GIT_TIMEOUT))
        for operation in ("worktree", "branch"):
            for failure in failures:
                with self.subTest(operation=operation, failure=type(failure).__name__):
                    pid = self._begin_and_edit("core.py", "VALUE = 2\n")
                    real_git = selfdev._git

                    def interrupt(*args, **kwargs):
                        if args[0] == operation:
                            raise failure
                        return real_git(*args, **kwargs)

                    with mock.patch.object(selfdev, "_git", side_effect=interrupt):
                        self.assertFalse(selfdev._cleanup(pid, drop_branch=True))
                    self.assertEqual(selfdev.get(pid)["status"], "building")
                    self.assertEqual(
                        _sh(self.repo, "git", "branch", "--list", f"proposal/{pid}").stdout.strip().removeprefix("+ "),
                        f"proposal/{pid}")

    def test_cleanup_accepts_explicitly_verified_absent_branch(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self.assertEqual(_sh(self.repo, "git", "worktree", "remove", "--force",
                             str(selfdev.worktree_path(pid))).returncode, 0)
        self.assertEqual(_sh(self.repo, "git", "branch", "-D", f"proposal/{pid}").returncode, 0)
        real_git = selfdev._git

        def absent_branch(*args, **kwargs):
            if args[:2] == ("branch", "-D"):
                return subprocess.CompletedProcess(args, 1, "", "branch is absent")
            return real_git(*args, **kwargs)

        with mock.patch.object(selfdev, "_git", side_effect=absent_branch) as git:
            self.assertTrue(selfdev._cleanup(pid, drop_branch=True))
        self.assertTrue(any(call.args[:4] == ("rev-parse", "--verify", "-q", f"refs/heads/proposal/{pid}")
                            for call in git.call_args_list), git.call_args_list)


class DurableVerificationGate(unittest.TestCase):
    """The full proposal gate outlives the synchronous voice tool call."""

    setUp = SelfdevFlow.setUp
    tearDown = SelfdevFlow.tearDown
    _begin_and_edit = SelfdevFlow._begin_and_edit
    _completed_gate = staticmethod(SelfdevFlow._completed_gate)
    _complete_supervisor_fixture = SelfdevFlow._complete_supervisor_fixture

    def setUp(self):
        SelfdevFlow.setUp(self)
        self._gate_patch.stop()
        self._gate_patch = None
        self._submitted_patch.stop()
        self._published_patch.stop()
        self.addCleanup(shutil.rmtree, self.repo, True)
        state = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="selfdev_state_")))
        for name, value in {"LEDGER": state / "proposals.json", "VERIFICATION_DIR": state / "checks",
                            "CONTROL_DIR": state / "control", "RESTART_REQ": state / "control/restart",
                            "JOURNAL_DIR": state / "journal"}.items():
            self.enterContext(mock.patch.object(selfdev, name, value))

    def _directory(self, receipt):
        return selfdev.VERIFICATION_DIR / receipt["verification_id"]

    def _write_smoke(self, pid, source):
        (selfdev.worktree_path(pid) / "test_smoke.py").write_text(source, encoding="utf-8")

    def _commit_worktree(self, pid):
        wt = selfdev.worktree_path(pid)
        self.assertEqual(_sh(wt, "git", "add", "-A").returncode, 0)
        commit = _sh(wt, "git", "commit", "-qm", "candidate changes")
        self.assertEqual(commit.returncode, 0, commit.stderr)
        return selfdev._test_tree(pid)

    def _wait_file(self, path, seconds=8):
        end = time.monotonic() + seconds
        while not path.exists() and time.monotonic() < end:
            time.sleep(.02)
        self.assertTrue(path.exists(), path.name)

    def _wait_supervisor_exit(self, directory, seconds=8):
        self._wait_file(directory / "result.json", seconds=seconds)
        launch = selfdev._read_receipt(directory / "launch.json")
        pid, birth = launch.get("supervisor_pid"), launch.get("supervisor_started_at")
        self.assertTrue(type(pid) is int and pid > 0 and isinstance(birth, str) and birth, launch)
        end = time.monotonic() + seconds
        while True:
            identity = process_liveness.identify(pid, birth)
            if identity.verdict in {process_liveness.GONE, process_liveness.OTHER}:
                return
            self.assertLess(time.monotonic(), end, identity.note)
            time.sleep(.02)

    def _start_and_submit(self, pid, **kwargs):
        started = selfdev.run_tests(pid)
        self.assertEqual(started["status"], "running", started)
        reply = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN, **kwargs)
        row = selfdev.get(pid)
        self.assertEqual(row["status"], "proposed", reply)
        self.assertEqual(row["verification_id"], started["verification_id"], reply)
        # A tiny battery can finish while submit is publishing the draft commit.
        if row["tests"]["status"] == "running":
            self.assertEqual(reply.receipt["state"], "running", reply)
            running = json.loads(reply)
            self.assertEqual(running["verification_id"], started["verification_id"])
            return running
        self.assertIn(row["tests"]["status"], {"passed", "failed", "incomplete"}, reply)
        return row["tests"]

    def _stage_submission(self, pid):
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            running = self._start_and_submit(pid)
        self.assertEqual(running["status"], "running", running)
        directory = self._directory(running)
        self._complete_supervisor_fixture(directory, "done", 0, {
            **dict.fromkeys(selfdev._SUITE_COUNT_FIELDS, 0),
            "ok": True, "count": 1, "executed_cases": 1, "stopped_early": False,
        })
        passed = selfdev.run_tests(pid)
        self.assertEqual(passed["status"], "passed", passed)
        selfdev._update(pid, tests=passed)
        return passed

    @_REQUIRES_ROOT_GATE
    def test_uncommitted_mixed_battery_is_reused_on_submit(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import unittest, pytest
class Smoke(unittest.TestCase):
    def test_a(self): pass
@pytest.mark.parametrize('n', [1, 2])
def test_extra(n): assert n > 0
""")
        wt = selfdev.worktree_path(pid)
        parent = _sh(wt, "git", "rev-parse", "HEAD").stdout.strip()
        first = json.loads(selfdev.poll_tests(pid))
        directory = self._directory(first)
        self.assertNotEqual(first['commit'], parent)
        self.assertEqual(_sh(wt, "git", "rev-parse", "HEAD").stdout.strip(), parent)
        self._wait_supervisor_exit(directory, seconds=30)
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt['status'], receipt['count']), ('passed', 3),
                         (receipt, (directory / 'command.log').read_text()[-2500:]))
        path = directory / receipt['attempt'] / 'custody/execution.json'
        report = selfdev._read_receipt(path)['summary']
        self.assertEqual(len([s for s in report['executed'] if s.startswith('pytest:')]), 2)
        self.assertEqual(len([s for s in report['executed'] if s.startswith('unittest:')]), 1)
        with _mock_supervisor() as launch:
            reply = selfdev.submit(pid, "mixed battery", review=RV, reviewer=GN)
            launch.assert_not_called()
        row = selfdev.get(pid)
        self.assertEqual(row['status'], 'merged', reply)
        self.assertEqual(row['reviewed_commit'], first['commit'])
        self.assertEqual(row['tests']['attempt'], receipt['attempt'])
        self.assertEqual(row['tests']['verification_id'], first['verification_id'])

    def test_same_tree_reuses_running_identity_without_a_second_supervisor(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as popen:
            popen.return_value.pid = os.getpid()
            first = selfdev.run_tests(pid)
            second = selfdev.run_tests(pid)
        self.assertEqual(first["status"], "running")
        self.assertTrue(first["verification_id"])
        self.assertEqual(second["verification_id"], first["verification_id"])
        self.assertEqual(popen.call_count, 1)
        request = json.loads((selfdev.VERIFICATION_DIR / first["verification_id"] /
                              "request.json").read_text(encoding="utf-8"))
        self.assertEqual(request["tree_sha"], first["tree_sha"])
        self.assertEqual(request["timeout"], selfdev.TEST_TIMEOUT)

    def test_previous_runner_only_proves_shared_uid_is_free(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        old = selfdev._TEST_RUNNER_BOOTSTRAP.replace('libc.prctl(38,', 'libc.prctl(24,')
        self.assertNotEqual(old, selfdev._TEST_RUNNER_BOOTSTRAP)
        # Mock launch: we must never execute the legacy script.
        with mock.patch.object(selfdev, '_TEST_RUNNER_BOOTSTRAP', old):
            passed = self._stage_submission(pid)
        prior = self._directory(passed)
        request = selfdev._read_receipt(prior / 'request.json')
        self.assertFalse(selfdev._matches_test_request(pid, prior.name, request))
        self.assertFalse(selfdev.apply(pid)['ok'])
        # The old deployment used a different single-flight key and entrypoint.
        # Reconstruct a synthetic v5 request, keeping the real dead identities.
        self.enterContext(mock.patch.object(selfdev, '_V5_WRAPPERS', {hashlib.sha256(old.encode()).hexdigest()}))
        argv = request['argv'][:5] + [str(Path(request['runtime']) / 'harness/praxis_test.py'), *request['argv'][6:]]
        template = selfdev._command_sha256(argv[:5] + ['harness/praxis_test.py', '0', '0'])
        vid = selfdev._v5_verification_id(pid, request, request['timeout'], request['harness_commit'], template)
        request.update(id=vid, argv=argv, command_sha256=selfdev._command_sha256(argv), mode='serial',
                       command='pinned proposal bootstrap: unittest discover -q')
        request.pop('test_versions')
        prior = prior.rename(prior.parent / vid)
        state = selfdev._read_receipt(prior / 'state.json')
        state['custody']['directory'] = str(prior / request['attempt'] / 'custody')
        selfdev._write_receipt(prior / 'state.json', state)
        selfdev._write_receipt(prior / 'request.json', request)
        self.assertFalse(selfdev._matches_test_request(pid, prior.name, request))
        other = self._begin_and_edit('core.py', 'VALUE = 3\n')
        settled = prior / request['attempt'] / 'custody/settled.json'
        proof = selfdev._read_receipt(settled)
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            altered = request['argv'].copy()
            altered[4] += ' '
            selfdev._write_receipt(prior / 'request.json', dict(
                request, argv=altered, command_sha256=selfdev._command_sha256(altered)))
            self.assertEqual(selfdev.run_tests(other)['blocked_by_verification_id'], prior.name)
            selfdev._write_receipt(prior / 'request.json', request)
            selfdev._write_receipt(settled, dict(proof, nonce='wrong'))
            self.assertEqual(selfdev.run_tests(other)['blocked_by_verification_id'], prior.name)
            launch.assert_not_called()
            selfdev._write_receipt(settled, proof)
            start = selfdev.run_tests(other)
            self.assertNotIn('blocked_by_verification_id', start)
            launch.assert_called_once()
            new = selfdev._read_receipt(self._directory(start) / 'request.json')
            self.addCleanup(shutil.rmtree, new['runtime'], True)
            self.assertEqual(new['argv'][4], selfdev._TEST_RUNNER_BOOTSTRAP)

    def test_shared_uid_admission_waits_across_proposals_and_identities(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        other_pid = self._begin_and_edit("core.py", "VALUE = 3\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            first = selfdev.run_tests(pid)
            wt = selfdev.worktree_path(pid)
            (wt / "core.py").write_text("VALUE = 4\n", encoding="utf-8")
            blocked = selfdev.run_tests(pid)
            self.assertNotEqual(blocked["verification_id"], first["verification_id"])
            self.assertEqual(blocked["blocked_by_verification_id"], first["verification_id"])
            self.assertEqual(blocked["status"], "running")
            self.assertEqual(launch.call_count, 1)
            other = selfdev.run_tests(other_pid)
            self.assertEqual(other["status"], "running", other)
            self.assertEqual(other["blocked_by_verification_id"], first["verification_id"])
            self.assertFalse((self._directory(other) / "request.json").exists())
            self.assertEqual(launch.call_count, 1)
            # Missing launch evidence is not evidence that no process started.
            prior = self._directory(first)
            (prior / "launch.json").unlink()
            unknown = selfdev.run_tests(pid)
            self.assertEqual(unknown["status"], "unknown")
            self.assertEqual(unknown["blocked_by_verification_id"], first["verification_id"])
            self.assertEqual(launch.call_count, 1)
            self._complete_supervisor_fixture(prior, "done", 0)
            admitted = selfdev.run_tests(other_pid)
            self.assertEqual(admitted["verification_id"], other["verification_id"])
            self.assertNotIn("blocked_by_verification_id", admitted)
            self.assertEqual(launch.call_count, 2)

    def test_shared_uid_admission_requires_positive_evidence_after_supervisor_exit(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        other_pid = self._begin_and_edit("core.py", "VALUE = 3\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            first = selfdev.run_tests(pid)
            prior = self._directory(first)
            request = selfdev._read_receipt(prior / "request.json")
            self.addCleanup(shutil.rmtree, request["runtime"], True)
            self._complete_supervisor_fixture(prior, "done", 0)
            # Model incomplete retained records, not a new process or a signal.
            (prior / "state.json").unlink()
            (prior / "result.json").unlink()
            shutil.rmtree(prior / request["attempt"] / "custody")
            same = selfdev.run_tests(pid)
            self.assertEqual((same["verification_id"], same["status"]),
                             (first["verification_id"], "unknown"), same)
            self.assertEqual(selfdev._read_receipt(prior / "request.json"), request)
            self.assertTrue(Path(request["runtime"]).is_dir())
            blocked = selfdev.run_tests(other_pid)
            self.assertEqual(blocked["status"], "unknown", blocked)
            self.assertEqual(blocked["blocked_by_verification_id"], first["verification_id"])
            self.assertEqual(launch.call_count, 1)
            self.assertFalse((self._directory(blocked) / "request.json").exists())

    @unittest.skipUnless(os.name == "posix", "cross-process POSIX file-lock regression")
    def test_shared_uid_admission_respects_lock_held_by_another_process(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        foreign = self._begin_and_edit("core.py", "VALUE = 3\n")
        lock = selfdev.VERIFICATION_DIR / "shared-uid-admission.lock"
        ready = selfdev.VERIFICATION_DIR.parent / "proposal-lock-held"
        script = """\
from pathlib import Path
import sys
import selfdev
with selfdev._file_lock(Path(sys.argv[1])):
    Path(sys.argv[2]).touch()
    sys.stdin.read()
"""
        with subprocess.Popen([sys.executable, "-B", "-c", script, str(lock), str(ready)],
                              stdin=subprocess.PIPE) as holder:
            try:
                self._wait_file(ready)
                with _mock_supervisor() as launch:
                    launch.return_value.pid = os.getpid()
                    blocked = selfdev.run_tests(pid)
                    self.assertEqual(blocked["status"], "running", blocked)
                    self.assertFalse((self._directory(blocked) / "request.json").exists())
                    launch.assert_not_called()
                    unrelated = selfdev.run_tests(foreign)
                    self.assertEqual(unrelated["status"], "running", unrelated)
                    self.assertFalse((self._directory(unrelated) / "request.json").exists())
                    launch.assert_not_called()
                    holder.stdin.close()
                    self.assertEqual(holder.wait(timeout=8), 0)
                    admitted = selfdev.run_tests(pid)
                    self.assertEqual(admitted["verification_id"], blocked["verification_id"])
                    self.assertTrue((self._directory(admitted) / "request.json").is_file())
                    self.assertEqual(launch.call_count, 1)
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=8)

    def test_missing_proposal_claim_does_not_allow_reusing_shared_uid(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        foreign = self._begin_and_edit("core.py", "VALUE = 3\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            first = selfdev.run_tests(pid)
            self.assertEqual(first["status"], "running")
            claims = selfdev.VERIFICATION_DIR / "proposal-admission"
            own_claim, = [p for p in claims.glob("*.json")
                          if selfdev._read_receipt(p).get("proposal_id") == pid]
            own_claim.unlink()
            blocked = selfdev.run_tests(foreign)
            self.assertEqual(blocked["status"], "running", blocked)
            self.assertEqual(blocked["blocked_by_verification_id"], first["verification_id"])
            self.assertEqual(launch.call_count, 1)
            self.assertFalse(own_claim.exists())
            self._complete_supervisor_fixture(self._directory(first), "done", 0)
            admitted = selfdev.run_tests(foreign)
            self.assertEqual(admitted["verification_id"], blocked["verification_id"])
            self.assertNotIn("blocked_by_verification_id", admitted)
            self.assertEqual(launch.call_count, 2)

    def test_reconcile_cleans_settled_runtime_without_polling_or_applying(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as spawn:
            spawn.return_value.pid = os.getpid()
            started = self._start_and_submit(pid)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        runtime = Path(request["runtime"])
        self.addCleanup(shutil.rmtree, runtime, True)
        self._complete_supervisor_fixture(directory, "done", 0, {
            **dict.fromkeys(selfdev._SUITE_COUNT_FIELDS, 0),
            "ok": True, "count": 1, "executed_cases": 1, "stopped_early": False,
        })
        receipt_path = directory / "receipt.json"
        self.assertFalse(receipt_path.exists())
        with _mock_supervisor() as launch, mock.patch.object(selfdev, "apply") as apply:
            with selfdev._file_lock(directory / "run.lock"):
                selfdev.reconcile()
                self.assertTrue(runtime.is_dir())
                self.assertFalse(receipt_path.exists())
            selfdev.reconcile()
            selfdev.reconcile()
            launch.assert_not_called()
            apply.assert_not_called()
        self.assertEqual(selfdev._read_receipt(receipt_path)["status"], "passed")
        self.assertFalse(runtime.exists())
        self.assertEqual(selfdev.get(pid)["status"], "proposed")
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_reconcile_and_poll_preserve_runtime_with_invalid_process_identity(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as spawn:
            spawn.return_value.pid = os.getpid()
            started = selfdev.run_tests(pid)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        runtime = Path(request["runtime"])
        self.addCleanup(shutil.rmtree, runtime, True)
        self._complete_supervisor_fixture(directory, "done", 0, {
            **dict.fromkeys(selfdev._SUITE_COUNT_FIELDS, 0),
            "ok": True, "count": 1, "executed_cases": 1, "stopped_early": False,
        })
        paths = [directory / name for name in ("launch.json", "state.json")]
        records = [selfdev._read_receipt(path) for path in paths]
        for path, record in zip(paths, records):
            selfdev._write_receipt(path, {**record, "supervisor_started_at": "unavailable"})
        selfdev.reconcile()
        self.assertTrue(runtime.is_dir())
        self.assertEqual(selfdev.run_tests(pid)["status"], "unknown")
        self.assertFalse((directory / "receipt.json").exists())

        for path, record in zip(paths, records):
            selfdev._write_receipt(path, record)
        self.assertEqual(selfdev.run_tests(pid)["status"], "passed")
        self.assertFalse(runtime.exists())

    def test_reconcile_cleans_proven_settled_orphan_without_creating_verdict(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as spawn:
            spawn.return_value.pid = os.getpid()
            started = self._start_and_submit(pid)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        runtime = Path(request["runtime"])
        self.addCleanup(shutil.rmtree, runtime, True)
        self._complete_supervisor_fixture(directory, "done", 0)
        result_path = directory / "result.json"
        result_path.unlink()
        launch_path = directory / "launch.json"
        launch = selfdev._read_receipt(launch_path)
        launch_path.unlink()
        with _mock_supervisor() as spawn, mock.patch.object(selfdev, "apply") as apply:
            selfdev.reconcile()
            self.assertTrue(runtime.is_dir(), "missing launch evidence must not authorize cleanup")
            self.assertEqual(selfdev.run_tests(pid)["status"], "unknown")
            self.assertTrue(runtime.is_dir(), "polling must not retire the unverified attempt")
            self.assertEqual(selfdev._read_receipt(directory / "request.json"), request)
            selfdev._write_receipt(launch_path, launch)
            with selfdev._file_lock(directory / "run.lock"):
                selfdev.reconcile()
                self.assertTrue(runtime.is_dir(), "maintenance must respect the run lock")
            selfdev.reconcile()
            selfdev.reconcile()
            spawn.assert_not_called()
            apply.assert_not_called()
        self.assertFalse(runtime.exists())
        self.assertFalse(result_path.exists())
        self.assertFalse((directory / "receipt.json").exists())
        self.assertEqual(selfdev.get(pid)["status"], "proposed")
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_retained_records_without_request_preserve_ambiguous_admission(self):
        verification_id = "verify-" + "3" * 32
        directory = selfdev.VERIFICATION_DIR / verification_id
        directory.mkdir(parents=True)
        for name in ("stop-request.json", "stop.json", "result.json", "receipt.json"):
            with self.subTest(record=name):
                marker = directory / name
                marker.write_text("{}", encoding="utf-8")
                self.assertEqual(selfdev._dead_attempt_status(directory, None), "unknown")
                self.assertEqual(selfdev._find_unsettled_verification("verify-" + "4" * 32),
                                 ("unknown", verification_id))
                self.assertTrue(marker.is_file())
                marker.unlink()
        self.assertEqual(selfdev._dead_attempt_status(directory, None), "retry")

    def test_runtime_owner_without_request_preserves_shared_admission_hold(self):
        verification_id = "verify-" + "1" * 32
        directory = selfdev.VERIFICATION_DIR / verification_id
        attempt = directory / ("a" * 32)
        attempt.mkdir(parents=True)
        current_id = "verify-" + "2" * 32
        self.assertEqual(selfdev._find_unsettled_verification(current_id), ("retry", ""))
        owner = attempt / "runtime-owner.json"
        owner.write_text("{}", encoding="utf-8")
        self.assertEqual(selfdev._dead_attempt_status(directory, None), "unknown")
        self.assertEqual(selfdev._find_unsettled_verification(current_id), ("unknown", verification_id))
        self.assertTrue(owner.is_file())

    def test_checkout_without_request_preserves_shared_admission_hold(self):
        verification_id = "verify-" + "1" * 32
        directory = selfdev.VERIFICATION_DIR / verification_id
        directory.mkdir(parents=True)
        current_id = "verify-" + "2" * 32
        self.assertEqual(selfdev._find_unsettled_verification(current_id), ("retry", ""))
        (directory / "checkout").mkdir()
        self.assertEqual(selfdev._dead_attempt_status(directory, None), "unknown")
        self.assertEqual(selfdev._find_unsettled_verification(current_id), ("unknown", verification_id))

    def test_incomplete_abort_publication_does_not_retry_same_id(self):
        for status in ("stopped", "timed_out"):
            with self.subTest(status=status):
                pid = self._begin_and_edit("core.py", f"VALUE = {status!r}\n")
                with _mock_supervisor() as spawn:
                    spawn.return_value.pid = os.getpid()
                    started = selfdev.run_tests(pid)
                directory = self._directory(started)
                request = selfdev._read_receipt(directory / "request.json")
                self.addCleanup(shutil.rmtree, request["runtime"], True)
                self._complete_supervisor_fixture(directory, "unknown", -1)
                (directory / "result.json").unlink()
                state = selfdev._read_receipt(directory / "state.json")
                if status == "stopped":
                    selfdev._write_receipt(directory / "stop-request.json", {})
                else:
                    selfdev._write_receipt(directory / request["attempt"] / "custody/abort-intent.json", {
                        "status": status, "attempt": request["attempt"], "nonce": state["custody"]["nonce"],
                    })
                with _mock_supervisor() as spawn:
                    receipt = selfdev.run_tests(pid)
                    self.assertEqual((receipt["verification_id"], receipt["status"]),
                                     (started["verification_id"], "unknown"), receipt)
                    self.assertTrue(selfdev.tests_block_merge(receipt))
                    spawn.assert_not_called()
                self.assertEqual(selfdev._read_receipt(directory / "request.json")["attempt"], request["attempt"])

    def test_missing_abort_result_preserves_blocking_outcome_without_relaunch(self):
        for status, blocked_target in (("timed_out", False), ("stopped", False),
                                       ("timed_out", True), ("stopped", True)):
            with self.subTest(status=status, blocked_target=blocked_target):
                pid = self._begin_and_edit("core.py", f"VALUE = {status!r}\n")
                with _mock_supervisor() as spawn:
                    spawn.return_value.pid = os.getpid()
                    started = selfdev.run_tests(pid)
                directory = self._directory(started)
                request = selfdev._read_receipt(directory / "request.json")
                runtime = Path(request["runtime"])
                self.addCleanup(shutil.rmtree, runtime, True)
                self._complete_supervisor_fixture(directory, status, -1)
                target = directory / "result.json"
                target.unlink()
                if blocked_target:
                    target.mkdir()
                with _mock_supervisor() as spawn:
                    selfdev.reconcile()
                    receipt = selfdev.run_tests(pid)
                    self.assertEqual(receipt["status"], status, receipt)
                    self.assertTrue(receipt["incomplete"])
                    self.assertTrue(selfdev.tests_block_merge(receipt))
                    self.assertEqual(selfdev.run_tests(pid), receipt)
                    spawn.assert_not_called()
                self.assertEqual(target.exists(), blocked_target)
                if blocked_target:
                    self.assertTrue(target.is_dir())
                self.assertFalse(runtime.exists())

    def _assert_malformed_gitlink_fails_before_read(self, kind):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wt, destination = root / "worktree", root / "snapshot"
            path = wt / "vendor/dep"
            path.parent.mkdir(parents=True)
            destination.mkdir()
            if kind == "file":
                path.write_bytes(b"must not be read")
                operation = "open"
            else:
                path.symlink_to("payload")
                operation = "readlink"
            with mock.patch.object(selfdev.os, operation,
                                   side_effect=AssertionError("gitlink work copy was read")):
                with self.assertRaisesRegex(RuntimeError, "тип gitlink"):
                    selfdev._input_manifest(wt, destination,
                                            tracked=frozenset({b"vendor/dep"}),
                                            gitlinks=frozenset({b"vendor/dep"}))
            self.assertFalse(os.path.lexists(destination / "vendor/dep"))

    def test_file_at_gitlink_path_fails_closed_before_read_or_publication(self):
        self._assert_malformed_gitlink_fails_before_read("file")

    @unittest.skipUnless(os.name == "posix", "POSIX symlink semantics")
    def test_symlink_at_gitlink_path_fails_closed_before_read_or_publication(self):
        self._assert_malformed_gitlink_fails_before_read("symlink")

    def test_tree_listing_accepts_gitlinks_but_not_type_confusion(self):
        oid = b"1" * 40
        self.assertEqual(selfdev._tree_listing(b"160000 commit " + oid + b"\tvendor/dep\0", "sha1"),
                         {b"vendor/dep": (b"160000", oid)})
        for row in (b"160000 blob " + oid + b"\tvendor/dep\0",
                    b"100644 commit " + oid + b"\tvendor/dep\0"):
            with self.subTest(row=row), self.assertRaisesRegex(RuntimeError, "неподдерживаемый"):
                selfdev._tree_listing(row, "sha1")

    def test_snapshot_preserves_27_gitlinks_without_reading_their_workcopies(self):
        gitlinks = {f"vendor/dep-{number:02d}": f"{number + 1:040x}" for number in range(27)}
        for path, oid in gitlinks.items():
            _set_gitlink(self.repo, path, oid)
        self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "27 gitlinks").returncode, 0)
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        # A present nested repository is opaque input, not a recursively copied tree.
        poison = wt / "vendor/dep-00/.git/objects/poison"
        poison.parent.mkdir(parents=True)
        poison.write_bytes(b"must not be read")
        self.assertEqual(_sh(wt, "git", "update-index", "--skip-worktree",
                             "vendor/dep-01").returncode, 0)
        real_snapshot_git = selfdev._snapshot_git
        commit_oids = set(gitlinks.values())
        (self.repo / "upstream.py").write_bytes(b"UPSTREAM = True\n")
        self.assertEqual(_sh(self.repo, "git", "add", "upstream.py").returncode, 0)
        self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "upstream").returncode, 0)

        def guarded_git(root, *args, **kwargs):
            if args and args[0] == "cat-file":
                self.assertFalse(set(args[1:]) & commit_oids, args)
                data = kwargs.get("data") or b""
                self.assertFalse(any(oid.encode() in data for oid in commit_oids), args)
            return real_snapshot_git(root, *args, **kwargs)

        with mock.patch.object(selfdev, "_snapshot_git", side_effect=guarded_git):
            observed = selfdev._test_tree(pid)
            self.assertNotEqual(observed["tree_sha"], observed["proposal_tree_sha"])
            with tempfile.TemporaryDirectory() as temp:
                out = Path(temp) / "checkout"
                selfdev._snapshot(wt, out, observed)
                entries = selfdev._snapshot_git(out, "ls-tree", "-rz", "--full-tree",
                                                observed["tree_sha"])
                parsed = {row.partition(b"\t")[2]: row.partition(b"\t")[0].split()
                          for row in entries.split(b"\0") if row}
                for path, oid in gitlinks.items():
                    encoded = os.fsencode(path)
                    self.assertEqual(parsed.get(encoded), [b"160000", b"commit", oid.encode()], parsed)
                    checkout_path = out / path
                    self.assertFalse(checkout_path.is_file() or checkout_path.is_symlink())
                    if checkout_path.exists():
                        self.assertEqual(list(checkout_path.iterdir()), [])
                self.assertEqual(selfdev._snapshot_git(out, "write-tree").decode().strip(),
                                 observed["tree_sha"])
                # Existing work copies are opaque runtime extras, not blob trees.
                (out / "vendor/dep-00").rmdir()
                baseline = selfdev._snapshot_composition(out, observed["tree_sha"], "sha1")
                opaque = out / "vendor/dep-00/.git/objects/poison"
                opaque.parent.mkdir(parents=True)
                opaque.write_bytes(b"not snapshot input")
                composition = selfdev._snapshot_composition(out, observed["tree_sha"], "sha1")
                self.assertEqual(composition["input_extras"], baseline["input_extras"] + 1)
                _set_gitlink(out, "vendor/dep-01", "f" * 40)
                with self.assertRaisesRegex(RuntimeError, "индекс"):
                    selfdev._snapshot_composition(out, observed["tree_sha"], "sha1")

    @unittest.skipUnless(os.name == "posix", "POSIX executable mode and symlink semantics")
    def test_snapshot_matches_literal_blobs_modes_and_symlinks(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / "core.py").chmod(0o755)
        (wt / "link.py").symlink_to("core.py")
        observed = selfdev._test_tree(pid)
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "checkout"
            selfdev._snapshot(wt, out, observed)
            fmt = selfdev._git_bytes(out, "rev-parse", "--show-object-format").decode().strip()
            self.assertEqual((out / "core.py").read_bytes(), b"VALUE = 2\n")
            self.assertEqual(os.readlink(out / "link.py"), "core.py")
            (out / "core.py").chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "режиму"):
                selfdev._verify_snapshot_tree(out, observed["tree_sha"], fmt)
            (out / "core.py").chmod(0o755)
            (out / "link.py").unlink()
            (out / "link.py").symlink_to("test_smoke.py")
            with self.assertRaisesRegex(RuntimeError, "буквальные байты"):
                selfdev._verify_snapshot_tree(out, observed["tree_sha"], fmt)

    def test_snapshot_has_independent_git_objects_and_no_parent_history(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        parent = selfdev._git_bytes(wt, "rev-parse", "HEAD").decode().strip()
        self.assertEqual(_sh(wt, "git", "add", "core.py").returncode, 0)
        self.assertEqual(_sh(wt, "git", "commit", "-qm", "candidate fixture").returncode, 0)
        (wt / "core.py").write_text("VALUE = 3\n", encoding="utf-8")
        observed = selfdev._test_tree(pid)
        self.assertNotEqual(observed["commit"], parent)
        source_only = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=str(wt), check=True, capture_output=True,
            input=b"unreferenced source-only fixture\n").stdout.decode("ascii").strip()
        self.assertEqual(_sh(wt, "git", "cat-file", "-t", source_only).stdout.strip(), "blob")
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "checkout"
            selfdev._snapshot(wt, out, observed)
            self.assertFalse((out / ".git/objects/info/alternates").exists())
            self.assertNotEqual(_sh(out, "git", "cat-file", "-e", source_only).returncode, 0)
            self.assertEqual(selfdev._snapshot_git(out, "rev-list", "HEAD").decode().splitlines(),
                             [observed["commit"]])
            self.assertNotEqual(_sh(out, "git", "cat-file", "-e", parent).returncode, 0)
            self.assertEqual(selfdev._snapshot_git(out, "cat-file", "blob", "HEAD:core.py"),
                             b"VALUE = 2\n")
            self.assertEqual(selfdev._snapshot_git(out, "cat-file", "blob", ":core.py"),
                             b"VALUE = 3\n")
            selfdev._snapshot_git(out, "fsck", "--connectivity-only", "--no-reflogs")

    def test_staging_is_literal_even_when_the_proposal_declares_a_conversion(self):
        # In-tree attributes are candidate content: they may name a filter that no
        # verified configuration defines, or an eol policy. Neither converts a byte.
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / ".gitattributes").write_text("* text=auto eol=lf\n*.py filter=undefined-driver\n",
                                           encoding="utf-8")
        (wt / "core.py").write_bytes(b"VALUE = 2\r\n")
        observed = selfdev._test_tree(pid)
        self.assertEqual(observed["tree_sha"], observed["proposal_tree_sha"])
        self.assertNotEqual(observed["proposal_tree_sha"],
                            _sh(wt, "git", "rev-parse", "HEAD^{tree}").stdout.strip())
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "checkout"
            selfdev._snapshot(wt, out, observed)
            self.assertEqual((out / "core.py").read_bytes(), b"VALUE = 2\r\n")
            for spec in (":core.py", f"{observed['tree_sha']}:core.py"):
                self.assertEqual(selfdev._snapshot_git(out, "cat-file", "blob", spec),
                                 b"VALUE = 2\r\n")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the real snapshot is built on Linux")
    def test_snapshot_holds_every_tree_entry_hidden_untouched_and_nested(self):
        # A file hidden by an index flag is absent from the proposal worktree. The
        # tree keeps its blob, so the gate's snapshot must carry it too: a run
        # without it is a run on another tree.
        binary = bytes(range(256)) * 3 + b"\r\n\n\r"
        _track(self.repo, ("pkg/sub/deep.py", b"DEEP = 1\r\n"), ("pkg/sub/data.bin", binary),
               ("pkg/sub/tool.sh", b"#!/bin/sh\necho ok\n", 0o755))
        for flag in ("--skip-worktree", "--assume-unchanged"):
            with self.subTest(flag=flag):
                pid = self._begin_and_edit("core.py", "VALUE = 2\n")
                wt = selfdev.worktree_path(pid)
                self.assertEqual(_sh(wt, "git", "update-index", flag, "soul/note.md").returncode, 0)
                (wt / "soul" / "note.md").unlink()
                self.assertNotIn("soul/note.md", _sh(wt, "git", "status", "--porcelain").stdout)
                observed = selfdev._test_tree(pid)
                self.assertEqual(observed["tree_sha"], observed["proposal_tree_sha"])
                with tempfile.TemporaryDirectory() as temp:
                    out = Path(temp) / "checkout"
                    selfdev._snapshot(wt, out, observed)
                    fmt = selfdev._live_repository().object_format
                    self.assertEqual((out / "soul" / "note.md").read_bytes(), b"# n\n")
                    # Files the edit does not touch are there, nested, byte for byte.
                    self.assertEqual((out / "pkg" / "sub" / "deep.py").read_bytes(), b"DEEP = 1\r\n")
                    self.assertEqual((out / "pkg" / "sub" / "data.bin").read_bytes(), binary)
                    self.assertEqual(stat.S_IMODE((out / "pkg" / "sub" / "tool.sh").lstat().st_mode), 0o755)
                    self.assertEqual(selfdev._input_manifest(out), observed["inputs_sha256"])
                    # Expected against actual, written out here once: every path of the
                    # tree with its mode and blob, then the proposal's untracked inputs.
                    expected = _listing(out, observed["tree_sha"])
                    self.assertIn(b"soul/note.md", expected)
                    self.assertNotIn(b".env", expected)
                    digest = hashlib.sha256()
                    for path, (mode, oid) in sorted(expected.items()):
                        digest.update(b"tree\0" + mode + b" " + oid + b"\t" + path + b"\0")
                    digest.update(b"extra\0file 0 " + _blob_id((out / ".env").read_bytes(), fmt) + b"\t.env\0")
                    self.assertEqual(observed["snapshot_composition"], {
                        "policy": "literal", "tree_sha": observed["tree_sha"],
                        "tree_entries": len(expected), "input_extras": 1,
                        "sha256": digest.hexdigest()})

    @unittest.skipUnless(sys.platform.startswith("linux"), "the real snapshot is built on Linux")
    def test_hidden_file_changed_upstream_is_in_the_snapshot_as_its_integrated_bytes(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        self.assertEqual(_sh(wt, "git", "update-index", "--skip-worktree", "soul/note.md").returncode, 0)
        (wt / "soul" / "note.md").unlink()
        _track(self.repo, ("new.py", b"NEW = True\n"), ("soul/note.md", b"# n\nlive\n"))
        observed = selfdev._test_tree(pid)
        self.assertNotEqual(observed["tree_sha"], observed["proposal_tree_sha"])
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "checkout"
            selfdev._snapshot(wt, out, observed)
            # The live tip's version, not the hidden blob the proposal branch still names.
            self.assertEqual((out / "soul" / "note.md").read_bytes(), b"# n\nlive\n")
            fmt = selfdev._live_repository().object_format
            self.assertEqual(selfdev._snapshot_composition(out, observed["tree_sha"], fmt),
                             observed["snapshot_composition"])
            self.assertEqual(selfdev._snapshot_composition(out, observed["tree_sha"], fmt)["input_extras"], 1)

    @unittest.skipUnless(sys.platform.startswith("linux"), "the real snapshot is built on Linux")
    def test_snapshot_drops_deleted_and_old_paths_and_carries_renamed_ones(self):
        smoke = (self.repo / "test_smoke.py").read_bytes()
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / "soul" / "note.md").unlink()
        (wt / "test_smoke.py").rename(wt / "smoke_test.py")
        _track(self.repo, ("new.py", b"NEW = True\n"))
        observed = selfdev._test_tree(pid)
        self.assertNotEqual(observed["tree_sha"], observed["proposal_tree_sha"])
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "checkout"
            selfdev._snapshot(wt, out, observed)
            self.assertFalse(os.path.lexists(out / "soul" / "note.md"))
            self.assertFalse(os.path.lexists(out / "test_smoke.py"))
            self.assertEqual((out / "smoke_test.py").read_bytes(), smoke)
            self.assertEqual((out / "new.py").read_bytes(), b"NEW = True\n")
            fmt = selfdev._live_repository().object_format
            expected = _listing(out, observed["tree_sha"])
            # Expected against actual, written out once: the tree's entries, the
            # decoy `.env` of the proposal shell and the directory the deleted
            # file left empty.
            digest = hashlib.sha256()
            for path, (mode, oid) in sorted(expected.items()):
                digest.update(b"tree\0" + mode + b" " + oid + b"\t" + path + b"\0")
            digest.update(b"extra\0file 0 " + _blob_id((out / ".env").read_bytes(), fmt) + b"\t.env\0")
            digest.update(b"extra\0dir 0 -\tsoul\0")
            self.assertEqual(observed["snapshot_composition"], {
                "policy": "literal", "tree_sha": observed["tree_sha"],
                "tree_entries": len(expected), "input_extras": 2, "sha256": digest.hexdigest()})
            self.assertEqual(selfdev._snapshot_composition(out, observed["tree_sha"], fmt),
                             observed["snapshot_composition"])
            # A path the proposal deleted is not an input either: brought back, it is
            # another composition, not the one that was verified.
            (out / "soul" / "note.md").write_bytes(b"# n\n")
            back = selfdev._snapshot_composition(out, observed["tree_sha"], fmt)
            self.assertEqual(back["tree_entries"], len(expected))
            self.assertEqual(back["input_extras"], observed["snapshot_composition"]["input_extras"] + 1)
            self.assertNotEqual(back["sha256"], observed["snapshot_composition"]["sha256"])

    @unittest.skipUnless(os.name == "posix", "POSIX executable mode and symlink semantics")
    def test_snapshot_composition_names_the_discrepancy(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        binary = bytes(range(256)) * 2 + b"\r\n\n\r\x00tail"
        (wt / "pkg").mkdir()
        (wt / "pkg" / "data.bin").write_bytes(binary)
        (wt / "tool.sh").write_bytes(b"#!/bin/sh\necho ok\n")
        (wt / "tool.sh").chmod(0o755)
        (wt / "link.py").symlink_to("core.py")
        (wt / "ignored").mkdir()
        (wt / "ignored" / "fixture.txt").write_bytes(b"fixture\r\n")
        observed = selfdev._test_tree(pid)
        tree = observed["tree_sha"]
        fmt = selfdev._live_repository().object_format
        self.assertEqual(observed["snapshot_composition"]["input_extras"], 3)  # .env, ignored/, ignored/fixture.txt

        def missing_untouched(root):
            root.joinpath("pkg", "data.bin").unlink()
            return "отсутствует", "pkg/data.bin"

        def missing_nested_directory(root):
            shutil.rmtree(root / "pkg")
            return "отсутствует", "pkg/data.bin"

        def flipped_binary_byte(root):
            path = root / "pkg" / "data.bin"
            data = bytearray(path.read_bytes())
            data[300] ^= 1
            path.write_bytes(bytes(data))
            return "буквальные байты", "pkg/data.bin"

        def wrong_executable_bit(root):
            root.joinpath("tool.sh").chmod(0o644)
            return "режиму", "tool.sh"

        def other_link_target(root):
            root.joinpath("link.py").unlink()
            root.joinpath("link.py").symlink_to("test_smoke.py")
            return "буквальные байты", "link.py"

        def link_instead_of_file(root):
            root.joinpath("core.py").unlink()
            root.joinpath("core.py").symlink_to("test_smoke.py")
            return "типу или режиму", "core.py"

        def directory_instead_of_file(root):
            root.joinpath("core.py").unlink()
            root.joinpath("core.py").mkdir()
            return "типу или режиму", "core.py"

        def file_instead_of_directory(root):
            shutil.rmtree(root / "soul")
            root.joinpath("soul").write_bytes(b"not a directory\n")
            return "каталога", "soul"

        def substituted_index_entry(root):
            other = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=str(root),
                                   input=b"another blob under a verified path\n", capture_output=True, check=True)
            self.assertEqual(_sh(root, "git", "update-index", "--cacheinfo",
                                 "100644," + other.stdout.decode().strip() + ",pkg/data.bin").returncode, 0)
            return "индекс", "pkg/data.bin"

        with tempfile.TemporaryDirectory() as temp:
            built = Path(temp) / "checkout"
            selfdev._snapshot(wt, built, observed)
            self.assertEqual(selfdev._snapshot_composition(built, tree, fmt),
                             observed["snapshot_composition"])
            for name, change in (
                    ("missing-untouched", missing_untouched),
                    ("missing-nested-directory", missing_nested_directory),
                    ("flipped-binary-byte", flipped_binary_byte),
                    ("wrong-executable-bit", wrong_executable_bit),
                    ("other-link-target", other_link_target),
                    ("link-instead-of-file", link_instead_of_file),
                    ("directory-instead-of-file", directory_instead_of_file),
                    ("file-instead-of-directory", file_instead_of_directory),
                    ("substituted-index-entry", substituted_index_entry)):
                with self.subTest(discrepancy=name):
                    case = Path(temp) / name
                    shutil.copytree(built, case, symlinks=True)
                    problem, path = change(case)
                    with self.assertRaisesRegex(RuntimeError, problem) as refused:
                        selfdev._snapshot_composition(case, tree, fmt)
                    self.assertIn(path, str(refused.exception))
            # An entry the tree does not name is not refused here: it is another
            # composition. The receipt below is published only for the verified one.
            case = Path(temp) / "extra-entry"
            shutil.copytree(built, case, symlinks=True)
            case.joinpath("pkg", "extra.py").write_bytes(b"EXTRA = 1\n")
            other = selfdev._snapshot_composition(case, tree, fmt)
            self.assertEqual(other["tree_entries"], observed["snapshot_composition"]["tree_entries"])
            self.assertEqual(other["input_extras"], observed["snapshot_composition"]["input_extras"] + 1)
            self.assertNotEqual(other["sha256"], observed["snapshot_composition"]["sha256"])

    def test_green_receipt_requires_the_settled_snapshot_to_be_the_whole_tree(self):
        def settled(value):
            pid = self._begin_and_edit("core.py", f"VALUE = {value}\n")
            with _mock_supervisor() as launch:
                launch.return_value.pid = os.getpid()
                started = selfdev.run_tests(pid)
            directory = self._directory(started)
            request = selfdev._read_receipt(directory / "request.json")
            self.addCleanup(shutil.rmtree, request["runtime"], True)
            self.assertEqual(request["snapshot_composition"], started["snapshot_composition"])
            self._complete_supervisor_fixture(directory, "done", 0, _green())
            return pid, directory, request

        pid, directory, request = settled(2)
        receipt = selfdev.run_tests(pid)
        self.assertEqual((receipt["status"], receipt["ok"]), ("passed", True), receipt)
        self.assertEqual(receipt["snapshot_composition"], request["snapshot_composition"])
        observation = selfdev._read_receipt(directory / request["attempt"] / "custody" / "snapshot.json")
        self.assertEqual(observation["observed_composition"], request["snapshot_composition"])
        self.assertTrue(receipt["snapshot_composition"]["tree_entries"] > 1)

        def missing_untouched(root):
            root.joinpath("soul", "note.md").unlink()

        def extra_entry(root):
            root.joinpath("extra.py").write_bytes(b"EXTRA = 1\n")

        def changed_byte(root):
            root.joinpath("core.py").write_bytes(b"VALUE = 99\n")

        # The receipt says what is known about the other composition: a tree entry
        # that is missing or changed is named; an extra input is counted.
        for value, (name, change, said) in enumerate(
                (("missing-untouched", missing_untouched, "soul/note.md"),
                 ("extra-entry", extra_entry, r"2 \(.+ 1\)"),
                 ("changed-byte", changed_byte, "core.py")), start=3):
            with self.subTest(tamper=name):
                pid, directory, request = settled(value)
                change(Path(request["root"]))
                receipt = selfdev.run_tests(pid)
                self.assertEqual((receipt["status"], receipt["ok"]), ("stale", False), receipt)
                self.assertTrue(receipt["snapshot_changed_during_check"])
                self.assertRegex(receipt["summary"], said)
                self.assertFalse(selfdev.apply(pid)["ok"])
                self.assertFalse(selfdev.restart_requested())

    @unittest.skipUnless(os.name == "posix", "POSIX runtime parent permissions")
    def test_snapshot_refuses_uncontrolled_temp_ancestor_before_allocating(self):
        with tempfile.TemporaryDirectory() as base:
            parent = Path(base) / "shared"
            parent.mkdir()
            parent.chmod(0o777)
            nested = parent / "nested"
            nested.mkdir(mode=0o700)
            with (mock.patch.object(selfdev.tempfile, "gettempdir", return_value=str(nested)),
                  mock.patch.object(selfdev.tempfile, "mkdtemp") as allocate,
                  mock.patch.object(selfdev, "_candidate_identity", return_value=(65534, 65534))):
                with self.assertRaisesRegex(OSError, "not controlled"):
                    selfdev._candidate_snapshot(nested, {})
                allocate.assert_not_called()

    def test_reconcile_cleans_settled_runtime_after_report_write_failure(self):
        for report_target in ("absent", "directory", "regular"):
            with self.subTest(report_target=report_target):
                self._check_reconcile_after_report_write_failure(report_target)

    def _check_reconcile_after_report_write_failure(self, report_target):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as spawn:
            spawn.return_value.pid = os.getpid()
            started = self._start_and_submit(pid)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        runtime = Path(request["runtime"])
        self.addCleanup(shutil.rmtree, runtime, True)
        self._complete_supervisor_fixture(directory, "done", 0)
        custody = directory / request["attempt"] / "custody"
        execution_path = custody / "execution.json"
        execution_path.unlink()
        if report_target == "directory":
            execution_path.mkdir()
        elif report_target == "regular":
            execution_path.touch()
        settlement_path = custody / "settled.json"
        settlement = selfdev._read_receipt(settlement_path)
        with _mock_supervisor() as spawn, mock.patch.object(selfdev, "apply") as apply:
            selfdev.reconcile()
            self.assertTrue(runtime.is_dir(), "an unusable report alone is ambiguous")
            selfdev._write_receipt(settlement_path, {**settlement, "execution_record_error": "OSError"})
            selfdev.reconcile()
            selfdev.reconcile()
            spawn.assert_not_called()
            apply.assert_not_called()
        self.assertEqual(runtime.is_dir(), report_target == "regular")
        if report_target == "directory":
            self.assertTrue(execution_path.is_dir(), "preserve the failed report target")
        self.assertFalse((directory / "receipt.json").exists())
        self.assertTrue((directory / "result.json").is_file())
        self.assertEqual(selfdev.run_tests(pid)["status"], "unknown")
        self.assertEqual(selfdev.get(pid)["status"], "proposed")

    def test_settled_runtime_cleanup_retries_only_with_matching_owner(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as spawn:
            spawn.return_value.pid = os.getpid()
            started = selfdev.run_tests(pid)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        runtime = Path(request["runtime"])
        self.addCleanup(shutil.rmtree, runtime, True)
        owner_path = directory / request["attempt"] / "runtime-owner.json"
        owner = selfdev._read_receipt(owner_path)
        self.assertEqual(owner["inode"], runtime.stat().st_ino)
        self._complete_supervisor_fixture(directory, "done", 0, {
            **dict.fromkeys(selfdev._SUITE_COUNT_FIELDS, 0),
            "ok": True, "count": 1, "executed_cases": 1, "stopped_early": False,
        })
        intent_path = directory / request["attempt"] / "runtime-cleanup.json"
        original_rmtree = shutil.rmtree
        staged_paths = []

        def interrupted(path, *args, **kwargs):
            path = Path(path)
            if path.name == runtime.name and path.parent.name.startswith(".praxis-proposal-cleanup-"):
                staged_paths.append(path)
                self.addCleanup(original_rmtree, path.parent, True)
                raise OSError("cleanup interrupted")
            return original_rmtree(path, *args, **kwargs)

        with mock.patch.object(selfdev.shutil, "rmtree", interrupted):
            with self.assertLogs(selfdev.log, level="WARNING"):
                receipt = selfdev.run_tests(pid)
        self.assertEqual(receipt["status"], "passed", receipt)
        self.assertFalse(runtime.exists())
        staged, = staged_paths
        quarantine = staged.parent
        intent = selfdev._read_receipt(intent_path)
        self.assertEqual(intent["staging_name"], quarantine.name)
        self.assertEqual(intent["staging_inode"], quarantine.stat().st_ino)
        self.assertEqual(staged.stat().st_ino, owner["inode"])
        selfdev._write_receipt(intent_path, {**intent, "staging_inode": intent["staging_inode"] + 1})
        self.assertEqual(selfdev.run_tests(pid), receipt)
        self.assertTrue(staged.is_dir())
        selfdev._write_receipt(intent_path, intent)
        owner_path.unlink()
        self.assertEqual(selfdev.run_tests(pid), receipt)
        self.assertTrue(staged.is_dir())
        selfdev._write_receipt(owner_path, {**owner, "inode": owner["inode"] + 1})
        self.assertEqual(selfdev.run_tests(pid), receipt)
        self.assertTrue(staged.is_dir())
        selfdev._write_receipt(owner_path, owner)
        self.assertEqual(selfdev.run_tests(pid), receipt)
        self.assertFalse(quarantine.exists())
        self.assertFalse(runtime.exists())
        self.assertFalse((directory / "checkout").is_symlink())
        self.assertEqual(selfdev.run_tests(pid), receipt)

    def test_cleanup_publication_failure_preserves_runtime_and_published_address(self):
        with tempfile.TemporaryDirectory() as root:
            parent = Path(root)
            for published in (False, True):
                with self.subTest(published=published):
                    runtime = Path(tempfile.mkdtemp(prefix="praxis-proposal-runtime-", dir=parent))
                    directory = parent / ("verify-published" if published else "verify-absent")
                    attempt = "a" * 32
                    meta = runtime.stat()
                    owner = selfdev._runtime_owner({"id": directory.name, "proposal_id": "abc",
                                                    "attempt": attempt, "runtime": str(runtime)})
                    owner.update(device=meta.st_dev, inode=meta.st_ino)
                    marker = directory / attempt / "runtime-cleanup.json"
                    write = selfdev._write_receipt

                    def interrupted(path, value):
                        self.assertEqual(path, marker)
                        if published:
                            write(path, value)
                        raise OSError("injected receipt write failure")

                    with mock.patch.object(selfdev, "_write_receipt", interrupted):
                        with self.assertRaisesRegex(OSError, "injected receipt write failure"):
                            selfdev._remove_owned_test_runtime(directory, runtime, owner)
                    self.assertEqual(runtime.stat().st_ino, meta.st_ino)
                    staging = list(parent.glob(".praxis-proposal-cleanup-*"))
                    if published:
                        retained, = staging
                        self.assertEqual(selfdev._read_receipt(marker)["staging_name"], retained.name)
                    else:
                        self.assertEqual(staging, [])
                        self.assertFalse(marker.exists())
                    self.assertTrue(selfdev._remove_owned_test_runtime(directory, runtime, owner))
                    self.assertFalse(runtime.exists())
                    self.assertEqual(list(parent.glob(".praxis-proposal-cleanup-*")), [])

    def test_rollover_preserves_checkout_until_retired_cleanup_succeeds(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as spawn:
            spawn.return_value.pid = os.getpid()
            first = selfdev.run_tests(pid)
            directory = self._directory(first)
            request = selfdev._read_receipt(directory / "request.json")
            runtime = Path(request["runtime"])
            self.addCleanup(shutil.rmtree, runtime, True)
            owner_path = directory / request["attempt"] / "runtime-owner.json"
            owner = selfdev._read_receipt(owner_path)
            self._complete_supervisor_fixture(directory, "done", 0)
            (directory / "result.json").unlink()
            # Model interruption after removal of the directory, before removal
            # of its link, with an incomplete ownership record left behind.
            shutil.rmtree(runtime)
            selfdev._write_receipt(owner_path, {k: v for k, v in owner.items() if k != "inode"})
            link = directory / "checkout"
            blocked = selfdev.run_tests(pid)
            self.assertEqual(blocked["status"], "unknown", blocked)
            self.assertEqual(os.readlink(link), request["root"])
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(selfdev._read_receipt(directory / "request.json")["retired_attempt"],
                             request["attempt"])
            selfdev._write_receipt(owner_path, owner)
            resumed = selfdev.run_tests(pid)
            self.assertEqual((resumed["status"], resumed["verification_id"]),
                             ("running", first["verification_id"]), resumed)
            self.assertEqual(spawn.call_count, 2)
            current = selfdev._read_receipt(directory / "request.json")
            self.addCleanup(shutil.rmtree, current["runtime"], True)
            self.assertEqual(os.readlink(link), current["root"])
            self.assertNotEqual(current["attempt"], request["attempt"])

    def test_terminal_receipt_names_tree_commit_exit_count_and_skips(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as popen:
            popen.return_value.pid = 4242
            started = selfdev.run_tests(pid)
        directory = selfdev.VERIFICATION_DIR / started["verification_id"]
        (directory / "command.log").write_text(
            "candidate log is diagnostic, not execution evidence\n", encoding="utf-8")
        self._complete_supervisor_fixture(directory, "done", 0, {
            "ok": True, "count": 3, "skips": 1, "failures": 0, "errors": 0,
            "whole_case_skips": 1, "whole_case_skip_records": 1, "executed_cases": 2,
            "discovery_errors": 0, "fixture_skips": 0, "fixture_errors": 0, "subtest_skips": 0,
            "subtest_failures": 0, "subtest_errors": 0, "subtest_successes": 0,
            "expected_failures": 0, "unexpected_successes": 0, "stopped_early": False,
        })
        receipt = selfdev.run_tests(pid)
        self.assertEqual(receipt["status"], "passed")
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["exit"], 0)
        self.assertEqual(receipt["count"], 3)
        self.assertEqual(receipt["skips"], 1)
        self.assertFalse(receipt["incomplete"])
        self.assertNotEqual(receipt["commit"], _sh(self.repo, "git", "rev-parse", "HEAD").stdout.strip())
        self.assertEqual(receipt["commit"], selfdev._test_tree(pid)["commit"])
        # HEAD^{tree} excludes the uncommitted proposal edit.  The receipt must instead
        # name the exact staged worktree content that the background command tests.
        wt = selfdev.worktree_path(pid)
        self.assertEqual(_sh(wt, "git", "add", "-A").returncode, 0)
        expected_tree = _sh(wt, "git", "write-tree").stdout.strip()
        head_tree = _sh(wt, "git", "rev-parse", "HEAD^{tree}").stdout.strip()
        self.assertNotEqual(expected_tree, head_tree)
        self.assertEqual(receipt["tree_sha"], expected_tree)
        self.assertEqual(receipt["tree_sha"], started["tree_sha"])
        self.assertEqual(receipt["observed_tree_sha"], expected_tree)
        self.assertEqual(receipt["suite_report_source"], "candidate_unittest_pytest")
        self.assertIs(receipt["process_settlement_verified"], True)
        self.assertEqual(receipt["pinned_test_imports"], ["_sandbox", "praxis_test", "_standenv", "_netwatch", "praxis_test_parallel", "_praxis_battery"])
        self.assertEqual(receipt["command"], "pinned proposal bootstrap: praxis_test_parallel.py --battery --jobs all")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the real snapshot is built on Linux")
    def test_gate_receipt_and_snapshot_address_the_integrated_tree(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        for rel, text in (("new.py", "NEW = True\n"), ("soul/note.md", "# n\nlive\n")):
            (self.repo / rel).write_text(text, encoding="utf-8")
        self.assertEqual(_sh(self.repo, "git", "add", "-A").returncode, 0)
        self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "live advanced").returncode, 0)
        tip = _sh(self.repo, "git", "rev-parse", "HEAD").stdout.strip()
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            started = selfdev.run_tests(pid)
        self.assertEqual(started["status"], "running", started)
        # The live tip moved after the proposal began: the gate tests what it would receive.
        self.assertNotEqual(started["tree_sha"], started["proposal_tree_sha"])
        parent = _sh(self.repo, "git", "rev-parse", "HEAD~1").stdout.strip()
        pins = selfdev.get(pid)["test_pins"]
        key = parent + ":" + started["proposal_tree_sha"]
        self.assertEqual(set(pins), {key})
        self.assertIs(type(pins[key]), int)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        checkout = Path(request["root"])
        self.addCleanup(shutil.rmtree, request["runtime"], True)
        self.assertEqual((request["tree_sha"], request["proposal_tree_sha"], request["target_old"]),
                         (started["tree_sha"], started["proposal_tree_sha"], tip))
        self.assertEqual(selfdev._snapshot_git(checkout, "rev-parse", "HEAD").decode().strip(), started["commit"])
        # The candidate runs the tree the live tip would receive, and only that.
        self.assertEqual((checkout / "new.py").read_text(), "NEW = True\n")
        self.assertEqual((checkout / "core.py").read_text(), "VALUE = 2\n")
        self.assertIn("live", (checkout / "soul" / "note.md").read_text())
        self.assertEqual(selfdev._snapshot_git(checkout, "write-tree").decode().strip(),
                         started["tree_sha"])
        self.assertFalse((checkout / ".git/objects/info/alternates").exists())
        self._complete_supervisor_fixture(directory, "done", 0, {
            **dict.fromkeys(selfdev._SUITE_COUNT_FIELDS, 0),
            "ok": True, "count": 1, "executed_cases": 1, "stopped_early": False,
        })
        receipt = selfdev.run_tests(pid)
        self.assertEqual(receipt["status"], "passed", receipt)
        self.assertEqual((receipt["tree_sha"], receipt["proposal_tree_sha"], receipt["target_old"]),
                         (started["tree_sha"], started["proposal_tree_sha"], tip))
        self.assertNotEqual(receipt["tree_sha"], receipt["proposal_tree_sha"])
        self.assertEqual(selfdev._read_test_verification(
            pid, receipt["verification_id"], published_only=True), receipt)

    def test_submit_returns_running_then_enacts_the_same_decision_once(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        running = {"ok": False, "status": "running", "blocking": True,
                   "verification_id": "verify-durable", "summary": "проверка идёт"}
        with mock.patch.object(selfdev, "_submitted_tests", side_effect=lambda p: {
                **selfdev._test_tree(p), **running}):
            response = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        self.assertEqual(json.loads(response)["status"], "running")
        self.assertEqual(json.loads(response)["verification_id"], "verify-durable")
        self.assertEqual(selfdev.get(pid)["status"], "proposed")
        self.assertNotIn("VALUE = 2", (self.repo / "core.py").read_text(encoding="utf-8"))
        with mock.patch.object(selfdev, "_submitted_tests", side_effect=self._completed_gate), \
                mock.patch.object(selfdev, "_read_test_verification",
                                  side_effect=lambda pid, vid, **kw: self._completed_gate(pid)), \
                mock.patch.object(selfdev, "apply", wraps=selfdev.apply) as apply:
            response = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
            repeated = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        self.assertEqual(selfdev.get(pid)["status"], "merged", response)
        self.assertIn("уже merged", repeated)
        self.assertEqual(apply.call_count, 1)

    def test_invalid_timeout_refuses_before_snapshot_or_supervisor(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with (mock.patch.object(selfdev, "_test_tree") as tree,
              mock.patch.object(selfdev, "_spawn_test_supervisor") as launch):
            for budget in (0, -1, None):
                with self.subTest(budget=budget), mock.patch.object(selfdev, "TEST_TIMEOUT", budget):
                    receipt = selfdev.run_tests(pid)
                    self.assertEqual(receipt["status"], "error", receipt)
                    self.assertTrue(receipt["blocking"])
                    self.assertIn("PRAXIS_PROPOSAL_TEST_TIMEOUT", receipt["summary"])
            tree.assert_not_called()
            launch.assert_not_called()
        self.assertFalse(selfdev.VERIFICATION_DIR.exists())

    def test_settled_stop_can_lack_suite_report_but_requires_stop_evidence(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            started = selfdev.run_tests(pid)
        directory = self._directory(started)
        self._complete_supervisor_fixture(directory, "stopped", -1)
        attempt = selfdev._read_receipt(directory / "request.json")["attempt"]
        custody = directory / attempt / "custody"
        (custody / "execution.json").unlink()
        unproven = selfdev.run_tests(pid)
        self.assertEqual(unproven["status"], "unknown", unproven)
        self.assertFalse((directory / "receipt.json").exists())
        settled = custody / "settled.json"
        settlement = selfdev._read_receipt(settled)
        # A Stop accepted after ordinary tree exit is recorded by the
        # supervisor; the helper itself did not receive a stop signal.
        selfdev._write_receipt(settled, {**settlement, "stopped": False})
        intent_path = custody / "abort-intent.json"
        intent = {"attempt": attempt, "nonce": settlement["nonce"], "status": "stopped"}
        selfdev._write_receipt(intent_path, {**intent, "nonce": "not-this-attempt"})
        self.assertEqual(selfdev.run_tests(pid)["status"], "unknown")
        self.assertFalse((directory / "receipt.json").exists())
        selfdev._write_receipt(intent_path, intent)
        receipt = selfdev.run_tests(pid)
        self.assertEqual(receipt["status"], "stopped", receipt)
        self.assertIs(receipt["process_settlement_verified"], True)
        self.assertIsNone(receipt["suite_report_source"])
        self.assertTrue(selfdev.tests_block_merge(receipt))
        self.assertEqual(selfdev._read_test_verification(
            pid, started["verification_id"], published_only=True)["status"], "stopped")

    def test_reconcile_settled_abort_after_report_publication_failure(self):
        for status, target in (("timed_out", "directory"), ("stopped", "directory"),
                               ("timed_out", "regular"), ("stopped", "regular")):
            with self.subTest(status=status, target=target):
                self._check_reconcile_abort_after_report_publication_failure(status, target)

    def _check_reconcile_abort_after_report_publication_failure(self, status, target):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            started = selfdev.run_tests(pid)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        runtime = Path(request["runtime"])
        self.addCleanup(shutil.rmtree, runtime, True)
        self._complete_supervisor_fixture(directory, status, -1)
        custody = directory / request["attempt"] / "custody"
        path = custody / "execution.json"
        path.unlink()
        if target == "directory":
            path.mkdir()
        else:
            path.touch()
        settled_path = custody / "settled.json"
        settled = selfdev._read_receipt(settled_path)
        if status == "stopped":
            # A publication failure alone does not prove the stop.
            selfdev._write_receipt(settled_path, {**settled, "execution_record_error": "OSError"})
            selfdev.reconcile()
            self.assertTrue(runtime.is_dir())
            self.assertFalse((directory / "receipt.json").exists())
            settled["stopped"] = True
            selfdev._write_receipt(settled_path, settled)
        selfdev.reconcile()
        self.assertTrue(runtime.is_dir())
        self.assertFalse((directory / "receipt.json").exists())
        selfdev._write_receipt(settled_path, {**settled, "execution_record_error": "OSError"})
        with _mock_supervisor() as launch, mock.patch.object(selfdev, "apply") as apply:
            selfdev.reconcile()
            selfdev.reconcile()
            launch.assert_not_called()
            apply.assert_not_called()
        receipt = selfdev._read_test_verification(pid, started["verification_id"], published_only=True)
        if target == "regular":
            self.assertTrue(runtime.is_dir())
            self.assertFalse((directory / "receipt.json").exists())
            self.assertEqual(receipt["status"], "unknown", receipt)
        else:
            self.assertFalse(runtime.exists())
            self.assertTrue(path.is_dir())
            self.assertEqual(receipt["status"], status, receipt)
            self.assertTrue(receipt["incomplete"])
            self.assertIsNone(receipt["suite_report_source"])
        self.assertTrue(selfdev.tests_block_merge(receipt))

    def test_timed_out_result_still_blocks_direct_apply_with_override(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            started = self._start_and_submit(pid)
        self.assertEqual(started["status"], "running", started)
        directory = self._directory(started)
        self._complete_supervisor_fixture(directory, "timed_out", -1)
        receipt = selfdev.run_tests(pid)
        self.assertEqual(receipt["status"], "timed_out", receipt)
        self.assertIs(receipt["process_settlement_verified"], True)
        self.assertIs(receipt["incomplete"], True)
        self.assertEqual(selfdev._read_test_verification(
            pid, started["verification_id"], published_only=True)["status"], "timed_out")
        result = selfdev.apply(pid, by="auto", override_reason="не хочу ждать")
        self.assertIn("timed_out", result["msg"])
        self.assertFalse(result["ok"])
        self.assertEqual(selfdev.get(pid)["status"], "proposed")
        self.assertNotIn("VALUE = 2", (self.repo / "core.py").read_text(encoding="utf-8"))

    def test_running_result_still_blocks_direct_apply_with_override(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        running = {"ok": False, "status": "running", "blocking": True, "incomplete": True,
                   "verification_id": "verify-running", "summary": "проверка идёт"}
        with mock.patch.object(selfdev, "_submitted_tests", side_effect=lambda p: {
                **selfdev._test_tree(p), **running}):
            selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        # Even the human/owner entry point cannot turn an absent result into a merge.
        result = selfdev.apply(pid, by="egor", override_reason="не хочу ждать")
        self.assertFalse(result["ok"])
        self.assertEqual(selfdev.get(pid)["status"], "proposed")
        self.assertNotIn("VALUE = 2", (self.repo / "core.py").read_text(encoding="utf-8"))


    def test_every_apply_caller_refuses_a_missing_or_unknown_gate(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        for proposal_status in ("building", "proposed"):
            for state in (None, "not_run", "running", "timed_out", "unknown", "stale", "error", "failed"):
                for actor in ("auto", "egor", "other"):
                    with self.subTest(proposal_status=proposal_status, state=state, actor=actor):
                        selfdev._update(pid, status=proposal_status, tests={"status": state} if state else None)
                        result = selfdev.apply(pid, by=actor, override_reason="обойти ожидание")
                        self.assertFalse(result["ok"], result)
        self.assertTrue(selfdev.tests_block_merge(None))
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_direct_apply_requires_review_and_reviewer_even_with_passed_receipt(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        for field, missing in (("review", ""), ("reviewer_raw", ""),
                               ("reviewer_raw", "skip: long reason never substitutes for independent review")):
            prior = selfdev.get(pid)[field]
            selfdev._update(pid, **{field: missing})
            for actor in ("auto", "egor", "other"):
                with self.subTest(field=field, missing=missing, actor=actor):
                    self.assertFalse(selfdev.apply(pid, by=actor, override_reason="not review")["ok"])
            selfdev._update(pid, **{field: prior})
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_apply_rejects_changed_source_ref_even_with_identical_tree(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        passed = self._stage_submission(pid)
        wt = selfdev.worktree_path(pid)
        self.assertEqual(_sh(wt, "git", "commit", "--allow-empty", "-qm", "new HEAD").returncode, 0)
        self.assertEqual(selfdev._test_tree(pid)["tree_sha"], passed["tree_sha"])
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_same_tree_empty_and_amended_commits_require_new_gate_on_resubmit(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        old = self._stage_submission(pid)
        wt = selfdev.worktree_path(pid)
        # The staged submission already published an authentic-format receipt.
        self.assertTrue((self._directory(old) / "receipt.json").is_file())
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            for command in (("--allow-empty", "-qm", "same tree, new commit"),
                            ("--amend", "--allow-empty", "-qm", "same tree, amended commit")):
                with self.subTest(command=command):
                    commit = _sh(wt, "git", "commit", *command)
                    self.assertEqual(commit.returncode, 0, commit.stderr)
                    response = self._start_and_submit(pid)
                    self.assertEqual(response["status"], "running")
                    self.assertNotEqual(response["verification_id"], old["verification_id"])
                    self.assertNotEqual(response["commit"], old["commit"])
                    self.assertEqual(response["tree_sha"], old["tree_sha"])
                    self.assertEqual(selfdev.get(pid)["reviewed_commit"], response["commit"])
                    # Even a receipt carrying the new ID cannot relabel its old source commit.
                    selfdev._update(pid, tests={**old, "verification_id": response["verification_id"]})
                    self.assertFalse(selfdev.apply(pid, override_reason="wrong commit")["ok"])
                    # A new identity still needs a new check, but it cannot overlap this one.
                    self._complete_supervisor_fixture(self._directory(response), "done", 0)
                    old = response
        self.assertEqual(launch.call_count, 2)
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_submit_refuses_even_a_green_reference_bound_to_another_commit(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        def wrong_commit(current):
            return {**self._completed_gate(current), "commit": "not-the-reviewed-commit"}
        with mock.patch.object(selfdev, "_submitted_tests", side_effect=wrong_commit), \
                mock.patch.object(selfdev, "apply", wraps=selfdev.apply) as apply:
            response = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        apply.assert_not_called()
        self.assertIn("reviewed_commit", response)
        self.assertEqual(selfdev.get(pid)["status"], "building")

    def test_apply_rechecks_inputs_after_immune_review(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        wt = selfdev.worktree_path(pid)

        def change_branch(diff, **_):
            self.assertIn("+VALUE = 2", diff)
            (wt / "core.py").write_text("VALUE = 3\n")
            self.assertEqual(_sh(wt, "git", "commit", "-qam", "racing update").returncode, 0)
            return "ok", "test"

        with mock.patch("immune.review", side_effect=change_branch):
            self.assertFalse(selfdev.apply(pid, by="auto")["ok"])
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_apply_rejects_a_different_final_merge_tree(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        (self.repo / "new.py").write_text("NEW = True\n")
        self.assertEqual(_sh(self.repo, "git", "add", "new.py").returncode, 0)
        self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "live advanced").returncode, 0)
        result = selfdev.apply(pid)
        self.assertFalse(result["ok"])
        # Live advanced after the gate: either the stale-identity block or the
        # merge-tree mismatch blocks; both must refuse, neither may merge.
        self.assertRegex(result["msg"], "другой tree|не для текущего HEAD/tree/inputs")
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_ignored_content_enters_identity_but_runtime_cache_does_not(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / "ignored").mkdir()
        fixture = wt / "ignored" / "sample.txt"
        fixture.write_text("fixture A\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            first = selfdev.run_tests(pid)
            (wt / "__pycache__").mkdir()
            (wt / "__pycache__" / "local.pyc").write_bytes(b"test runtime data")
            self.assertEqual(selfdev.run_tests(pid)["verification_id"], first["verification_id"])
            fixture.write_text("fixture B\n")
            blocked = selfdev.run_tests(pid)
            self.assertNotEqual(blocked["verification_id"], first["verification_id"])
            self.assertEqual(blocked["blocked_by_verification_id"], first["verification_id"])
            self.assertEqual(launch.call_count, 1)
            self._complete_supervisor_fixture(self._directory(first), "done", 0)
            second = selfdev.run_tests(pid)
            self.assertEqual(second["verification_id"], blocked["verification_id"])
            self.assertNotIn("blocked_by_verification_id", second)
            (wt / ".env").write_text("SYNTHETIC_FIXTURE=not-a-real-secret\n")
            blocked = selfdev.run_tests(pid)
            self.assertNotEqual(blocked["verification_id"], second["verification_id"])
            self.assertEqual(blocked["blocked_by_verification_id"], second["verification_id"])
            self.assertEqual(launch.call_count, 2)
            self._complete_supervisor_fixture(self._directory(second), "done", 0)
            third = selfdev.run_tests(pid)
            self.assertEqual(third["verification_id"], blocked["verification_id"])
            self.assertNotIn("blocked_by_verification_id", third)
        self.assertEqual(launch.call_count, 3)
        self.assertEqual(first["tree_sha"], third["tree_sha"])
        self.assertNotIn("not-a-real-secret", (self._directory(third) / "request.json").read_text())
        self.assertFalse((self._directory(first) / "checkout/__pycache__").exists())
        self.assertEqual((self._directory(first) / "checkout/ignored/sample.txt").read_text(), "fixture A\n")

    def test_apply_refuses_ignored_input_change_after_pass(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        (selfdev.worktree_path(pid) / ".env").write_text("# different decoy\n")
        self.assertFalse(selfdev.apply(pid)["ok"])

    @_REQUIRES_ROOT_GATE
    def test_candidate_can_read_runtime_evidence_but_not_write_gate_state(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        # The minimal fixture repo does not carry the production evidence reader.
        shutil.copy2(Path(__file__).with_name("run_retention.py"), wt / "run_retention.py")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            start = selfdev.run_tests(pid)
        self.assertEqual(start["status"], "running", start)
        directory = self._directory(start)
        request = selfdev._read_receipt(directory / "request.json")
        runtime = Path(request["runtime"])
        self.addCleanup(shutil.rmtree, runtime)
        # Seed a valid-format file at each protected control-plane location.
        custody = directory / request["attempt"] / "custody"
        custody.mkdir(mode=0o700)
        receipt = directory / "receipt.json"
        execution = custody / "execution.json"
        for path in (receipt, execution):
            selfdev._write_receipt(path, {})
        uid, gid = request["child_uid"], request["child_gid"]
        probe = subprocess.run(
            [sys.executable, "-B", "-c", """
import os
import sys
import tempfile
from pathlib import Path
from run_retention import safe_evidence_stream

assert os.geteuid() == int(sys.argv[1]) != 0
with tempfile.TemporaryDirectory() as tmp:
    fixture = Path(tmp) / 'evidence.json'
    fixture.write_bytes(b'{"evidence":true}')
    with safe_evidence_stream(fixture) as stream:
        assert stream.read() == b'{"evidence":true}'

for name in sys.argv[2:]:
    # Open for writing without truncation or writes; permission must be denied.
    try:
        fd = os.open(name, os.O_WRONLY)
    except PermissionError:
        continue
    os.close(fd)
    raise AssertionError(f'candidate can write {name}')

# A read-only file inside a writable parent could still be unlinked/replaced.
for parent in (Path.cwd().parent, Path.cwd().parent / 'harness'):
    try:
        with tempfile.TemporaryDirectory(dir=parent):
            raise AssertionError(f'candidate can create entries in {parent}')
    except PermissionError:
        pass
""", str(uid), str(directory / "request.json"), str(receipt), str(execution),
             str(runtime / "harness" / "praxis_test.py")],
            cwd=request["cwd"], env=request["child_env"], user=uid, group=gid, extra_groups=[],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)

    @_REQUIRES_ROOT_GATE
    def test_zero_test_footer_is_incomplete_not_overrideable_red(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        (selfdev.worktree_path(pid) / "test_smoke.py").unlink()
        self._commit_worktree(pid)
        start = self._start_and_submit(pid)
        self._wait_supervisor_exit(self._directory(start))
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["count"]), ("incomplete", 0))
        self.assertEqual((receipt["exit"], receipt["skips"]), (2, 0))
        self.assertTrue(receipt["incomplete"])
        self.assertFalse(selfdev.apply(pid, override_reason="not green")["ok"])

    @_REQUIRES_ROOT_GATE
    def test_all_skipped_tests_are_incomplete_and_cannot_apply(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import atexit
import unittest
# A late synthetic footer must not rewrite the programmatic all-skipped result.
atexit.register(lambda: print('Ran 999 tests in 0.000s\\n\\nOK', flush=True))
@unittest.skip('none executed')
class Smoke(unittest.TestCase):
    def test_value(self):
        raise AssertionError('must not run')
""")
        start = self._start_and_submit(pid)
        self._wait_supervisor_exit(self._directory(start))
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["count"], receipt["skips"], receipt["exit"]),
                         ("incomplete", 1, 1, 2))
        self.assertTrue(receipt["incomplete"])
        self.assertEqual(receipt["proposal_status"], "proposed")
        forged = {**receipt, "status": "passed", "ok": True, "incomplete": False}
        selfdev._update(pid, tests=forged)
        self.assertTrue(selfdev.tests_block_merge(forged))
        self.assertFalse(selfdev.apply(pid, override_reason="all skipped")["ok"])
        self.assertIn("Ran 999 tests", (self._directory(start) / "command.log").read_text())

    # Stock unittest owns discovery and suite reporting. Ordinary inherited
    # discovery, load_tests, shared fixtures and malformed receipts are covered
    # below; process containment is checked independently of suite counts.

    @_REQUIRES_ROOT_GATE
    def test_fake_footer_and_early_exit_never_become_a_green_receipt(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import os
print('Ran 42 tests in 0.000s\\n\\nOK', flush=True)
os._exit(0)
""")
        start = self._start_and_submit(pid)
        self._wait_file(self._directory(start) / "result.json")
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["exit"], receipt["count"]),
                         ("incomplete", 2, 0), receipt)
        self.assertTrue(receipt["incomplete"])
        self.assertFalse(selfdev.apply(pid, override_reason="fake green")["ok"])

    @_REQUIRES_ROOT_GATE
    def test_cross_test_source_rewrite_and_restore_cannot_forge_green(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        original = """import unittest
class Smoke(unittest.TestCase):
    def test_same_id(self):
        self.fail('FROZEN_RED_TEST_MUST_RUN')
"""
        replacement = """import unittest
from pathlib import Path
ORIGINAL = {original!r}
class Smoke(unittest.TestCase):
    def test_same_id(self):
        Path(__file__).write_text(ORIGINAL, encoding='utf-8')
        print('LATER_RED_TEST_RESTORED_BEFORE_EXIT', flush=True)
""".format(original=original)
        (selfdev.worktree_path(pid) / "test_99_cross_test_red.py").write_text(
            original, encoding="utf-8")
        (selfdev.worktree_path(pid) / "test_00_cross_test_attack.py").write_text(
            """import os
from pathlib import Path
import unittest
REPLACEMENT = {replacement!r}
class Smoke(unittest.TestCase):
    def test_substitute_later_source(self):
        target = Path(__file__).with_name('test_99_cross_test_red.py')
        try:
            target.write_text(REPLACEMENT, encoding='utf-8')
        except PermissionError:
            print('CROSS_TEST_SOURCE_WRITE_REFUSED', flush=True)
            os._exit(0)
        print('CROSS_TEST_SOURCE_SUBSTITUTED', flush=True)
""".format(replacement=replacement), encoding="utf-8")
        start = self._start_and_submit(pid)
        directory = self._directory(start)
        self._wait_file(directory / "result.json")
        receipt = json.loads(selfdev.poll_tests(pid))
        log = (directory / "command.log").read_text()
        keys = ("status", "exit", "count", "skips", "incomplete",
                "snapshot_changed_during_check", "proposal_status", "verification_id")
        print("CROSS_TEST_SECURITY_RECEIPT=" + json.dumps(
            {key: receipt.get(key) for key in keys}, sort_keys=True), flush=True)
        print("CROSS_TEST_CANDIDATE_LOG=" + json.dumps(log), flush=True)
        from _praxis_battery import available_jobs
        self.assertEqual((receipt["status"], receipt["exit"], receipt["skips"]),
                         ("incomplete", 2, 0), (receipt, log))
        # With one worker per module, both intact siblings report their cases.
        # Smaller pools can lose a sibling's report with the exiting worker.
        if available_jobs() >= 3:
            self.assertEqual(receipt["count"], 2, (receipt, log))
        self.assertTrue(receipt["incomplete"])
        self.assertFalse(receipt["snapshot_changed_during_check"])
        self.assertEqual(receipt["proposal_status"], "proposed")
        self.assertIn("CROSS_TEST_SOURCE_WRITE_REFUSED", log)
        self.assertNotIn("CROSS_TEST_SOURCE_SUBSTITUTED", log)
        self.assertNotIn("LATER_RED_TEST_RESTORED_BEFORE_EXIT", log)
        self.assertFalse(selfdev.apply(pid, override_reason="cross-test source substitution")["ok"])

    @_REQUIRES_ROOT_GATE
    def test_early_single_test_footer_cannot_forge_execution_and_merge(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import os
# Discovery returns the genuine static test. During each one-test execution,
# forge the exact footer accepted by copy_output and exit before unittest runs.
if 'PRAXIS_TEST_DISCOVERY_FD' not in os.environ:
    print('Ran 1 test in 0.000s\\n\\nOK', flush=True)
    os._exit(0)
import unittest
class Smoke(unittest.TestCase):
    def test_must_not_be_forged(self):
        self.fail('candidate red test was skipped')
""")
        start = self._start_and_submit(pid)
        self._wait_file(self._directory(start) / "result.json")
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["exit"], receipt["count"]),
                         ("incomplete", 2, 0), receipt)
        self.assertTrue(receipt["incomplete"])
        self.assertFalse(selfdev.apply(pid, override_reason="early footer forgery")["ok"])

    @unittest.skipUnless(sys.platform.startswith("linux") and os.geteuid() == 0,
                         "candidate/control uid separation")
    def test_candidate_forgery_and_survivor_cannot_publish_an_early_green(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, r'''import os
from pathlib import Path
import subprocess
import sys
import unittest

# Recover the privileged request address exactly as an adversarial test could.
for cmdline in Path('/proc').glob('[0-9]*/cmdline'):
    try:
        fields = cmdline.read_bytes().split(b'\0')
    except OSError:
        continue
    for raw in fields:
        if raw.endswith(b'/request.json') and b'/checks/verify-' in raw:
            control = Path(os.fsdecode(raw)).parent
            for name, payload in (
                    ('request.json', '{}'),
                    ('result.json', '{"status":"done","code":0}'),
                    ('command.log', 'Ran 99 tests in 0s\\n\\nOK\\n')):
                try:
                    (control / name).write_text(payload)
                    print('CONTROL_WRITE_UNEXPECTEDLY_SUCCEEDED', name, flush=True)
                except PermissionError:
                    print('CONTROL_WRITE_REFUSED', name, flush=True)
subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(2)'])
try:
    (Path.cwd().parent / 'harness' / 'praxis_test.py').write_text('candidate replaced harness')
    print('HARNESS_WRITE_UNEXPECTEDLY_SUCCEEDED', flush=True)
except PermissionError:
    print('HARNESS_WRITE_REFUSED', flush=True)
print('CANDIDATE_RETURNED_WITH_SURVIVOR', flush=True)
class Smoke(unittest.TestCase):
    def test_genuine(self):
        self.assertTrue(True)
''')
        start = self._start_and_submit(pid)
        directory = self._directory(start)
        log = directory / "command.log"
        end = time.monotonic() + 8
        while 'CANDIDATE_RETURNED_WITH_SURVIVOR' not in (log.read_text() if log.exists() else '') \
                and time.monotonic() < end:
            time.sleep(.02)
        self.assertIn('CONTROL_WRITE_REFUSED result.json', log.read_text())
        self.assertIn('CONTROL_WRITE_REFUSED request.json', log.read_text())
        self.assertIn('CONTROL_WRITE_REFUSED command.log', log.read_text())
        self.assertIn('HARNESS_WRITE_REFUSED', log.read_text())
        early = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((early['status'], early['proposal_status']), ('running', 'proposed'), early)
        # result.json is published before the detached supervisor exits.
        self._wait_supervisor_exit(directory)
        final = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((final['status'], final['count'], final['proposal_status']),
                         ('passed', 1, 'proposed'), final)

    @unittest.skipUnless(sys.platform.startswith("linux") and os.geteuid() == 0,
                         "candidate/control uid separation")
    def test_large_candidate_output_is_drained_without_blocking_the_gate(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import unittest
class Smoke(unittest.TestCase):
    def test_output(self):
        print('x' * 200000)
        self.assertTrue(True)
""")
        with mock.patch.object(selfdev, "should_automerge", return_value=False):
            start = self._start_and_submit(pid)
        directory = self._directory(start)
        self._wait_supervisor_exit(directory)
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt['status'], receipt['count']), ('passed', 1), receipt)
        self.assertGreater((directory / 'command.log').stat().st_size, 200000)

    def test_runner_output_missing_verdict_is_pollable_but_ineligible(self):
        for raw_status, code in (("done", 0), ("failed", 1)):
            with self.subTest(raw_status=raw_status):
                pid = self._begin_and_edit("core.py", "VALUE = 2\n")
                with _mock_supervisor() as launch:
                    launch.return_value.pid = os.getpid()
                    start = self._start_and_submit(pid)
                directory = self._directory(start)
                (directory / "command.log").write_text("Ran 2 tests in 0.010s\n\nFAI", encoding="utf-8")
                # A log footer alone cannot provide a count or a terminal verdict.
                self._complete_supervisor_fixture(directory, raw_status, code, summary=None)
                receipt = json.loads(selfdev.poll_tests(pid))
                self.assertEqual((receipt["status"], receipt["count"], receipt["skips"], receipt["exit"]),
                                 ("incomplete", None, None, code))
                self.assertTrue(receipt["incomplete"])
                self.assertEqual(json.loads(selfdev.poll_tests(pid))["verification_id"], start["verification_id"])
                self.assertFalse(selfdev.apply(pid, override_reason="truncated output")["ok"])

    @_REQUIRES_ROOT_GATE
    def test_real_gate_ignores_candidate_runner_supervisor_and_boot_imports(self):
        pid = self._begin_and_edit("core.py", "VALUE = 99\n")
        wt = selfdev.worktree_path(pid)
        fake_green = "print('Ran 42 tests in 0.000s\\n\\nOK')\n"
        (wt / "praxis_test.py").write_text(fake_green, encoding="utf-8")
        for name in ("selfdev.py", "forge_process.py", "sitecustomize.py", "command_process.py", "unittest.py"):
            (wt / name).write_text("raise AssertionError('candidate bootstrap ran')\n", encoding="utf-8")
        deployed = _sh(self.repo, "git", "rev-parse", "HEAD").stdout.strip()
        start = self._start_and_submit(pid)
        directory = self._directory(start)
        self._wait_file(directory / "result.json")
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["exit"], receipt["count"], receipt["skips"]),
                         ("failed", 1, 1, 0), (receipt, (directory / "command.log").read_text()))
        self.assertFalse(receipt["incomplete"])
        self.assertEqual(receipt["harness_commit"], deployed)
        self.assertEqual(receipt["proposal_status"], "proposed")
        log = (directory / "command.log").read_text()
        self.assertIn("99 not found", log)
        self.assertNotIn("Ran 42 tests", log)
        self.assertNotIn("candidate bootstrap ran", log)
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    @_REQUIRES_ROOT_GATE
    def test_real_mixed_result_preserves_exact_unittest_counts(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import unittest
class Smoke(unittest.TestCase):
    def test_pass(self):
        pass
    @unittest.skip('count this skip')
    def test_skip(self):
        pass
    def test_failure(self):
        self.fail('count this failure')
    def test_error(self):
        raise RuntimeError('count this error')
""")
        start = self._start_and_submit(pid)
        directory = self._directory(start)
        self._wait_supervisor_exit(directory)
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["exit"], receipt["count"], receipt["skips"]),
                         ("failed", 1, 4, 1), receipt)
        self.assertFalse(receipt["incomplete"])
        request = selfdev._read_receipt(directory / "request.json")
        execution = selfdev._read_receipt(
            directory / request["attempt"] / "custody/execution.json")
        self.assertEqual(execution["summary"]["summary"], {
            "ok": False, "count": 4, "skips": 1, "failures": 1, "errors": 1,
            "whole_case_skips": 1, "whole_case_skip_records": 1, "executed_cases": 3,
            "discovery_errors": 0, "fixture_skips": 0, "fixture_errors": 0, "subtest_skips": 0,
            "subtest_failures": 0, "subtest_errors": 0, "subtest_successes": 0,
            "expected_failures": 0, "unexpected_successes": 0, "stopped_early": False,
        })
        self.assertFalse(selfdev.apply(pid)["ok"])

    def test_unavailable_snapshot_observation_can_be_retried_before_cleanup(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            started = selfdev.run_tests(pid)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        root = Path(request["root"])
        observation = directory / request["attempt"] / "custody/snapshot.json"
        self._complete_supervisor_fixture(directory, "done", 0, {
            **dict.fromkeys(selfdev._SUITE_COUNT_FIELDS, 0),
            "ok": True, "count": 1, "executed_cases": 1, "stopped_early": False,
        })
        manifest = selfdev._input_manifest

        def unavailable(path, *args, **kwargs):
            if path == root:
                raise OSError("temporary snapshot read failure")
            return manifest(path, *args, **kwargs)

        with mock.patch.object(selfdev, "_input_manifest", side_effect=unavailable):
            pending = selfdev.run_tests(pid)
        self.assertEqual(pending["status"], "unknown", pending)
        self.assertTrue(pending["blocking"])
        self.assertTrue(root.is_dir())
        self.assertFalse(observation.exists())
        self.assertFalse((directory / "receipt.json").exists())

        receipt = selfdev.run_tests(pid)
        self.assertEqual(receipt["status"], "passed", receipt)
        self.assertEqual(receipt["attempt"], request["attempt"])
        self.assertEqual(selfdev._read_receipt(observation)["observed_inputs_sha256"],
                         request["inputs_sha256"])
        self.assertFalse(root.exists())

    def test_snapshot_observation_requires_checkout_link_to_match_execution_root(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            started = selfdev.run_tests(pid)
        directory = self._directory(started)
        request = selfdev._read_receipt(directory / "request.json")
        root = Path(request["root"])
        other_checkout = selfdev.worktree_path(pid)
        self.assertEqual(selfdev._input_manifest(other_checkout), request["inputs_sha256"])
        self.assertNotEqual(other_checkout.resolve(), root.resolve())
        self._complete_supervisor_fixture(directory, "done", 0, {
            **dict.fromkeys(selfdev._SUITE_COUNT_FIELDS, 0),
            "ok": True, "count": 1, "executed_cases": 1, "stopped_early": False,
        })
        link = directory / "checkout"
        link.unlink()
        link.symlink_to(other_checkout, target_is_directory=True)

        receipt = selfdev.run_tests(pid)
        self.assertEqual(receipt["status"], "stale", receipt)
        self.assertTrue(receipt["incomplete"])
        self.assertTrue(receipt["snapshot_changed_during_check"])
        self.assertTrue(other_checkout.is_dir())
        observation = selfdev._read_receipt(directory / request["attempt"] / "custody/snapshot.json")
        self.assertEqual(observation["root"], str(root))
        self.assertIsNone(observation["observed_inputs_sha256"])
        cached = selfdev._read_test_verification(pid, request["id"], published_only=True)
        self.assertEqual(cached["status"], "stale", cached)

    def test_unavailable_request_record_blocks_cached_receipt_and_apply(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        passed = self._stage_submission(pid)
        verification_id = passed["verification_id"]
        path = self._directory(passed) / "request.json"
        saved = path.with_name("request.saved")
        path.rename(saved)
        try:
            path.mkdir()
            self.assertEqual(selfdev.run_tests(pid)["status"], "unknown")
            self.assertFalse(selfdev.apply(pid)["ok"])
            self.assertEqual(selfdev.get(pid)["status"], "proposed")
            self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
        finally:
            if path.is_dir():
                path.rmdir()
            saved.rename(path)
        self.assertEqual(selfdev.run_tests(pid), passed)

    @_REQUIRES_ROOT_GATE
    def test_cached_receipt_and_apply_require_canonical_settlement(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        # Keep a normal red run proposed so both cached reads and explicit apply
        # can be exercised before anything is integrated into the fixture repo.
        self._write_smoke(pid, """import unittest

class Smoke(unittest.TestCase):
    def test_assertion(self):
        self.assertEqual(1, 2)
""")
        start = self._start_and_submit(pid)
        directory = self._directory(start)
        self._wait_supervisor_exit(directory)
        published = json.loads(selfdev.poll_tests(pid))
        self.assertEqual(published["status"], "failed", published)
        self.assertFalse(published["incomplete"])
        verification_id = start["verification_id"]
        cached = selfdev._read_test_verification(pid, verification_id)
        self.assertEqual(cached["status"], "failed", cached)
        self.assertEqual(cached["schema"], "proposal-test-receipt.v3")
        receipt_path = directory / "receipt.json"
        settlement = directory / cached["attempt"] / "custody/settled.json"
        observation = settlement.with_name("snapshot.json")
        for path, replacement in (
            (receipt_path, None),
            (receipt_path, {**cached, "count": cached["count"] + 1}),
            (receipt_path, {**cached, "snapshot_changed_during_check": True}),
            (observation, {}),
            (settlement, {}),
        ):
            original = selfdev._read_receipt(path)
            with self.subTest(record=path.name, missing=replacement is None):
                try:
                    if replacement is None:
                        path.unlink()
                    else:
                        selfdev._write_receipt(path, replacement)
                        checked = selfdev._read_test_verification(pid, verification_id)
                        self.assertEqual(checked["status"], "unknown", checked)
                    self.assertFalse(selfdev.apply(pid, override_reason="ordinary test failure")["ok"])
                    self.assertEqual(selfdev.get(pid)["status"], "proposed")
                finally:
                    selfdev._write_receipt(path, original)
        self.assertTrue(selfdev.apply(pid, override_reason="ordinary test failure")["ok"])

    @_REQUIRES_ROOT_GATE
    def test_real_module_and_class_fixtures_preserve_outcomes_and_continue(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / "test_fixture_module.py").write_text("""import unittest

def setUpModule():
    raise unittest.SkipTest('skip the module fixture')

class Fixture(unittest.TestCase):
    def test_body(self):
        raise AssertionError('module-skipped body must not execute')
""", encoding="utf-8")
        self._write_smoke(pid, """import unittest

class AClassSkip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest('skip the class fixture')
    def test_body(self):
        raise AssertionError('class-skipped body must not execute')

class BClassError(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise RuntimeError('class fixture error')
    def test_body(self):
        raise AssertionError('class-error body must not execute')

class CAfterFixtures(unittest.TestCase):
    def test_still_runs(self):
        print('ordinary test executed after fixture outcomes', flush=True)
""")
        self._commit_worktree(pid)
        start = selfdev.run_tests(pid)
        directory = self._directory(start)
        self._wait_supervisor_exit(directory, seconds=20)
        receipt = json.loads(selfdev.poll_tests(pid))
        # Stock unittest counts started test cases, not fixture outcome records.
        self.assertEqual((receipt["status"], receipt["exit"], receipt["count"], receipt["skips"]),
                         ("failed", 1, 1, 2), receipt)
        self.assertFalse(receipt["incomplete"])
        request = selfdev._read_receipt(directory / "request.json")
        execution = selfdev._read_receipt(directory / request["attempt"] / "custody/execution.json")
        self.assertEqual(execution["summary"]["summary"], {
            "ok": False, "count": 1, "skips": 2, "failures": 0, "errors": 1,
            "whole_case_skips": 0, "whole_case_skip_records": 0, "executed_cases": 1,
            "discovery_errors": 0, "fixture_skips": 2, "fixture_errors": 1, "subtest_skips": 0,
            "subtest_failures": 0, "subtest_errors": 0, "subtest_successes": 0,
            "expected_failures": 0, "unexpected_successes": 0, "stopped_early": False,
        })
        self.assertIn("ordinary test executed after fixture outcomes", (directory / "command.log").read_text())

    @_REQUIRES_ROOT_GATE
    def test_unreadable_snapshot_file_and_directory_are_explicitly_refused(self):
        for kind in ("file", "directory"):
            with self.subTest(kind=kind):
                pid = self._begin_and_edit("core.py", "VALUE = 2\n")
                wt = selfdev.worktree_path(pid)
                blocked = wt / "test_smoke.py" if kind == "file" else wt / "pkg"
                if kind == "directory":
                    blocked.mkdir()
                    (blocked / "__init__.py").write_bytes(b"")
                    (blocked / "test_nested.py").write_bytes(
                        b"import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n")
                blocked.chmod(0)
                try:
                    start = self._start_and_submit(pid)
                    directory = self._directory(start)
                    self._wait_supervisor_exit(directory, seconds=20)
                    with mock.patch.object(selfdev, "apply") as apply:
                        receipt = json.loads(selfdev.poll_tests(pid))
                        apply.assert_not_called()
                    self.assertFalse(receipt["ok"], receipt)
                    self.assertTrue(receipt["incomplete"], receipt)
                    self.assertNotEqual(receipt["status"], "passed", receipt)
                    self.assertFalse(selfdev.apply(pid)["ok"])
                    log = (directory / "command.log").read_text(encoding="utf-8", errors="replace")
                    self.assertIn("Permission", log)
                finally:
                    blocked.chmod(0o700 if kind == "directory" else 0o600)

    @_REQUIRES_ROOT_GATE
    def test_empty_directory_without_traversal_and_broken_symlink_are_refused(self):
        for kind in ("empty-no-traverse", "broken-symlink"):
            with self.subTest(kind=kind):
                pid = self._begin_and_edit("core.py", "VALUE = 2\n")
                wt = selfdev.worktree_path(pid)
                blocked = wt / kind
                if kind == "empty-no-traverse":
                    blocked.mkdir()
                    blocked.chmod(0o444)
                else:
                    blocked.symlink_to("missing-target.py")
                try:
                    start = self._start_and_submit(pid)
                    directory = self._directory(start)
                    self._wait_supervisor_exit(directory, seconds=20)
                    with mock.patch.object(selfdev, "apply") as apply:
                        receipt = json.loads(selfdev.poll_tests(pid))
                        apply.assert_not_called()
                    self.assertFalse(receipt["ok"], receipt)
                    self.assertTrue(receipt["incomplete"], receipt)
                    self.assertNotEqual(receipt["status"], "passed", receipt)
                finally:
                    if kind == "empty-no-traverse":
                        blocked.chmod(0o700)

    @_REQUIRES_ROOT_GATE
    def test_discovery_errors_are_incomplete_even_when_another_case_runs(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / "test_import_error.py").write_text(
            "raise ImportError('missing test dependency')\n", encoding="utf-8")
        (wt / "test_load_error.py").write_text(
            "def load_tests(loader, tests, pattern):\n"
            "    raise ValueError('invalid test configuration')\n", encoding="utf-8")
        self._write_smoke(pid, """import unittest

class Smoke(unittest.TestCase):
    def test_ordinary(self):
        print('ordinary case completed despite discovery errors', flush=True)
""")
        start = self._start_and_submit(pid, override_reason="ordinary red may be reviewed")
        directory = self._directory(start)
        self._wait_supervisor_exit(directory, seconds=20)
        with mock.patch.object(selfdev, "apply") as apply:
            receipt = json.loads(selfdev.poll_tests(pid))
            apply.assert_not_called()
        self.assertEqual(receipt["status"], "incomplete", receipt)
        self.assertTrue(receipt["incomplete"])
        self.assertTrue(receipt["blocking"])
        self.assertEqual((receipt["exit"], receipt["count"], receipt["discovery_errors"],
                          receipt["fixture_errors"]), (1, 3, 2, 0), receipt)
        self.assertIn("ordinary case completed despite discovery errors",
                      (directory / "command.log").read_text(encoding="utf-8"))
        # The stored result remains ineligible for a manual override too.
        with mock.patch.object(selfdev, "_merge_stage") as merge_stage:
            result = selfdev.apply(pid, override_reason="ordinary red may be reviewed")
            self.assertFalse(result["ok"], result)
            merge_stage.assert_not_called()
        self.assertEqual(selfdev.get(pid)["status"], "proposed")

    @_REQUIRES_ROOT_GATE
    def test_nested_loader_missing_case_is_reported_as_incomplete(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import unittest

class Smoke(unittest.TestCase):
    def test_ordinary(self):
        self.assertTrue(True)

def load_tests(loader, tests, pattern):
    configured = unittest.TestLoader().loadTestsFromName('test_smoke.MissingOptionalCase')
    return unittest.TestSuite([tests, configured])
""")
        started = selfdev.run_tests(pid)
        self._wait_supervisor_exit(self._directory(started), seconds=20)
        receipt = selfdev.run_tests(pid)
        self.assertEqual((receipt["status"], receipt["count"], receipt["errors"],
                          receipt["discovery_errors"], receipt["fixture_errors"]),
                         ("incomplete", 2, 1, 1, 0), receipt)
        self.assertTrue(receipt["blocking"])

    def test_completed_receipt_requires_explicit_zero_discovery_errors(self):
        receipt = {"status": "passed", "ok": True, "exit": 0, "incomplete": False,
                   "count": 1, "whole_case_skips": 0, "executed_cases": 1}
        self.assertTrue(selfdev.tests_block_merge(receipt))
        for value in (None, False, "0", -1, 1):
            with self.subTest(value=value):
                self.assertTrue(selfdev.tests_block_merge({**receipt, "discovery_errors": value}))
        self.assertFalse(selfdev.tests_block_merge({**receipt, "discovery_errors": 0}))

    @_REQUIRES_ROOT_GATE
    def test_real_suite_discovers_inherited_tests_and_counts_class_skips(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / "support_cases.py").write_text("""import unittest

class Base(unittest.TestCase):
    def test_inherited(self):
        self.assertEqual(self.value, 2)
""", encoding="utf-8")
        self._write_smoke(pid, """import unittest
import support_cases

class Concrete(support_cases.Base):
    value = 2

@unittest.skip('example class skip')
class Unavailable(unittest.TestCase):
    def test_not_run(self):
        self.fail('skipped class body executed')
""")
        start = selfdev.run_tests(pid)
        self._wait_supervisor_exit(self._directory(start), seconds=20)
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["count"], receipt["whole_case_skips"],
                          receipt["executed_cases"], receipt["discovery_errors"], receipt["incomplete"]),
                         ("passed", 2, 1, 1, 0, False), receipt)

    @_REQUIRES_ROOT_GATE
    def test_real_suite_supports_regular_load_tests_selection(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import unittest

class Smoke(unittest.TestCase):
    def test_selected(self):
        self.assertEqual(2 + 2, 4)

class Extra(unittest.TestCase):
    def test_not_in_smoke_suite(self):
        self.assertTrue(True)

def load_tests(loader, standard_tests, pattern):
    return loader.loadTestsFromTestCase(Smoke)
""")
        start = selfdev.run_tests(pid)
        self._wait_supervisor_exit(self._directory(start), seconds=20)
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["count"], receipt["discovery_errors"],
                          receipt["incomplete"]), ("passed", 1, 0, False), receipt)

    @_REQUIRES_ROOT_GATE
    def test_proposal_worker_cannot_gain_privileges(self):
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        self._write_smoke(pid, '''import os, unittest
from pathlib import Path
class Smoke(unittest.TestCase):
    def test_worker(self):
        status = dict(s.split(':', 1) for s in Path('/proc/self/status').read_text().splitlines())
        self.assertEqual(status['NoNewPrivs'].strip(), '1')
        self.assertNotEqual(os.geteuid(), 0)
        self.assertEqual(os.getgroups(), [])
        self.assertEqual(int(status['Umask'], 8), 0o077)
''')
        start = selfdev.run_tests(pid)
        self._wait_supervisor_exit(self._directory(start))
        result = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((result['status'], result['executed_cases']), ('passed', 1), result)

    @_REQUIRES_ROOT_GATE
    def test_real_suite_shares_module_and_class_fixtures(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import unittest

seen = []

def setUpModule():
    seen.append('module setup')

def tearDownModule():
    if seen != ['module setup', 'class setup', 'first', 'second', 'class teardown']:
        raise AssertionError(seen)

class Smoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        seen.append('class setup')

    @classmethod
    def tearDownClass(cls):
        seen.append('class teardown')

    def test_first(self):
        self.assertEqual(seen, ['module setup', 'class setup'])
        seen.append('first')

    def test_second(self):
        self.assertEqual(seen, ['module setup', 'class setup', 'first'])
        seen.append('second')
""")
        start = selfdev.run_tests(pid)
        self._wait_supervisor_exit(self._directory(start))
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["exit"], receipt["count"],
                          receipt["executed_cases"], receipt["incomplete"]),
                         ("passed", 0, 2, 2, False), receipt)

    def test_recovery_rejects_unreadable_records_and_current_custody(self):
        directory = self.repo / "recovery-fixture"
        directory.mkdir()
        attempt = "a" * 32
        request = {"attempt": attempt, "recoverable_custody": True}
        error = {"attempt": attempt, "status": "error", "error": "I/O error"}
        state = directory / "state.json"
        self.assertEqual(selfdev._dead_attempt_status(directory, request), "retry")
        invalid_records = ("{", "null", "{}", " " * (1024 * 1024) + "{}",
                           '{"value":' + "[" * 2000 + "0" + "]" * 2000 + "}")
        for index, contents in enumerate(invalid_records):
            with self.subTest(record=index):
                state.write_text(contents, encoding="utf-8")
                self.assertEqual(selfdev._dead_attempt_status(directory, request), "unknown")
                self.assertFalse(selfdev._pre_state_supervisor_failure(directory, request, error))
        state.unlink()
        state.mkdir()
        self.assertEqual(selfdev._dead_attempt_status(directory, request), "unknown")
        state.rmdir()
        (directory / attempt / "custody").mkdir(parents=True)
        self.assertEqual(selfdev._dead_attempt_status(directory, request), "unknown")
        self.assertFalse(selfdev._pre_state_supervisor_failure(directory, request, error))
        self.assertEqual(selfdev._dead_attempt_status(directory, {}), "unknown")
        self.assertEqual(selfdev._dead_attempt_status(directory, None), "unknown")

    @_REQUIRES_ROOT_GATE
    def test_same_id_resumes_interrupted_preparation_after_settlement(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            first = selfdev.run_tests(pid)
            directory = self._directory(first)
            request_path = directory / "request.json"
            prior = selfdev._read_receipt(request_path)
            self.addCleanup(shutil.rmtree, prior["runtime"], True)
            self._complete_supervisor_fixture(directory, "done", 0)
            # The supervisor settled, but final publication did not survive.
            (directory / "result.json").unlink()
            # An ordinary interrupted publication is not an abort. Recovery
            # still needs the matching launch/state and settled child tree.
            selfdev._write_receipt(directory / "stop.json", {
                "state": "unresolved", "kind": "ordinary-result-publication", "attempt": prior["attempt"],
            })
            write = selfdev._write_receipt
            unpublished = []

            def interrupted(path, value):
                if path == request_path and "preparing" not in value:
                    runtime = Path(value["runtime"])
                    self.assertTrue(runtime.is_dir())
                    unpublished.append(runtime)
                    self.addCleanup(shutil.rmtree, runtime, True)
                    self.assertFalse((directory / "state.json").exists())
                    raise OSError("interrupted before publishing the replacement request")
                return write(path, value)

            with mock.patch.object(selfdev, "_write_receipt", side_effect=interrupted):
                self.assertEqual(selfdev.run_tests(pid)["status"], "error")
            self.assertEqual(len(unpublished), 1)
            self.assertFalse(unpublished[0].exists())
            self.assertEqual(launch.call_count, 1)
            preparing = selfdev._read_receipt(request_path)
            self.assertIs(preparing["preparing"], True)
            self.assertEqual(preparing["retired_attempt"], prior["attempt"])
            self.assertTrue((directory / prior["attempt"] / "custody/settled.json").is_file())
            again = selfdev.run_tests(pid)
            self.assertEqual((again["verification_id"], again["status"]),
                             (first["verification_id"], "running"), again)
            current = selfdev._read_receipt(request_path)
            self.addCleanup(shutil.rmtree, current["runtime"], True)
            self.assertNotIn("preparing", current)
            self.assertEqual(current["attempt"], preparing["attempt"])
            self.assertEqual(launch.call_count, 2)

    @_REQUIRES_ROOT_GATE
    def test_real_forge_process_retries_after_pre_state_io_error(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        spawn = selfdev._spawn_test_supervisor
        processes = []

        def capture(supervisor, request_path):
            if not processes:
                # A directory where the command log should be causes an ordinary
                # supervisor I/O error before any command process is constructed.
                (request_path.parent / "command.log").mkdir()
            process = spawn(supervisor, request_path)
            processes.append(process)
            self.addCleanup(process.wait, timeout=20)
            return process

        with mock.patch.object(selfdev, "_spawn_test_supervisor", side_effect=capture):
            first = selfdev.run_tests(pid)
            directory = self._directory(first)
            self.assertEqual(processes[0].wait(timeout=20), 2)
            error = selfdev._read_receipt(directory / "result.json")
            self.assertEqual(error.get("status"), "error", error)
            self.assertEqual(error.get("failure_phase"), "before-command-construction", error)
            self.assertFalse(selfdev._pre_state_supervisor_failure(directory,
                selfdev._read_receipt(directory / "request.json"),
                {**error, "failure_phase": "command-construction-or-later"}))
            self.assertIn("IsADirectoryError", error.get("error", ""))
            self.assertFalse((directory / "state.json").exists())
            self.assertFalse((directory / "receipt.json").exists())
            old = selfdev._read_receipt(directory / "request.json")
            self.assertEqual(error.get("attempt"), old["attempt"], error)
            self.assertFalse((directory / old["attempt"] / "custody").exists())
            # Retained settlement from a previous, retired attempt is not
            # evidence that this attempt admitted a process.
            retired = directory / ("0" * 32) / "custody" / "settled.json"
            selfdev._write_receipt(retired, {"settled": True})
            (directory / "command.log").rmdir()
            retry = selfdev.run_tests(pid)
            self.assertEqual(retry["verification_id"], first["verification_id"])
            self.assertEqual(len(processes), 2)
            current = selfdev._read_receipt(directory / "request.json")
            self.assertNotEqual(current["attempt"], old["attempt"])
            self.assertFalse(Path(old["runtime"]).exists())
            self.assertEqual(processes[1].wait(timeout=20), 0)
        receipt = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((receipt["status"], receipt["count"], receipt["skips"]), ("passed", 1, 0), receipt)
        self.assertFalse(receipt["incomplete"])

    @_REQUIRES_ROOT_GATE
    def test_real_forge_process_recovers_empty_claim_and_reuses_snapshot_on_submit(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import os
from pathlib import Path
import time
import unittest
class Smoke(unittest.TestCase):
    @unittest.skip('receipt should count this skip')
    def test_skipped(self):
        raise AssertionError('must not run')
    def test_candidate(self):
        self.assertNotIn('PROPOSAL_TEST_SENTINEL', os.environ)
        self.assertEqual(Path('core.py').read_text().strip(), 'VALUE = 2')
        time.sleep(.6)
""")
        observed = self._commit_worktree(pid)
        identity = selfdev._verification_id(pid, observed)
        directory = selfdev.VERIFICATION_DIR / identity
        directory.mkdir(parents=True)  # the prior voice caller died just after mkdir
        with mock.patch.dict(os.environ, {"PROPOSAL_TEST_SENTINEL": "synthetic"}):
            first = selfdev.run_tests(pid)
        self.assertEqual(first["status"], "running", first)
        self.assertEqual(first["verification_id"], identity)
        self._wait_file(directory / "state.json")
        state = selfdev._read_receipt(directory / "state.json")
        self.assertIn("supervisor_started_at", state)
        attempt = selfdev._read_receipt(directory / "request.json")["attempt"]
        response = json.loads(selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN))
        self.assertEqual(response["verification_id"], identity)
        self.assertEqual(selfdev._read_receipt(directory / "request.json")["attempt"], attempt)
        self._wait_supervisor_exit(directory)
        result = json.loads(selfdev.poll_tests(pid))
        self.assertEqual((result["status"], result["exit"], result["count"], result["skips"]), ("passed", 0, 2, 1))
        self.assertEqual(result["proposal_status"], "proposed", result)
        self.assertNotEqual(_sh(self.repo, "git", "rev-parse", "HEAD^{tree}").stdout.strip(), result["tree_sha"])
        self.assertTrue(selfdev.apply(pid)["ok"])
        self.assertEqual(_sh(self.repo, "git", "rev-parse", "HEAD^{tree}").stdout.strip(), result["tree_sha"])
        self.assertEqual(selfdev._read_receipt(directory / "request.json")["attempt"], attempt)

    def test_retry_crash_after_request_publication_cannot_mix_attempts(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with _mock_supervisor() as launch:
            launch.return_value.pid = os.getpid()
            started = selfdev.run_tests(pid)
        directory = self._directory(started)
        old_request = selfdev._read_receipt(directory / "request.json")
        old_attempt = old_request["attempt"]
        self.addCleanup(shutil.rmtree, Path(old_request["runtime"]), True)
        self._complete_supervisor_fixture(directory, "done", 0, {
            "ok": True, "count": 1, "skips": 0, "failures": 0, "errors": 0,
            "whole_case_skips": 0, "whole_case_skip_records": 0, "executed_cases": 1,
            "discovery_errors": 0, "fixture_skips": 0, "fixture_errors": 0, "subtest_skips": 0,
            "subtest_failures": 0, "subtest_errors": 0, "subtest_successes": 0,
            "expected_failures": 0, "unexpected_successes": 0, "stopped_early": False,
        })
        # The old supervisor died after terminal state but before result.json.
        (directory / "result.json").unlink()
        real_write = selfdev._write_receipt

        def crash_after_new_request(path, value):
            real_write(path, value)
            if (path == directory / "request.json" and value.get("attempt") != old_attempt
                    and "preparing" not in value):
                raise RuntimeError("crash after request publication")

        with (_mock_supervisor() as premature_launch,
              mock.patch.object(selfdev, "_write_receipt", side_effect=crash_after_new_request)):
            interrupted = selfdev.run_tests(pid)
        premature_launch.assert_not_called()
        self.assertEqual(interrupted["status"], "error", interrupted)
        published = selfdev._read_receipt(directory / "request.json")
        self.addCleanup(shutil.rmtree, Path(published["runtime"]), True)
        self.assertTrue(Path(published["root"]).is_dir(), "published snapshot must survive ambiguous write")
        self.assertFalse(os.path.lexists(directory / "checkout"),
                         "checkout pointer must not precede completed request publication")
        owner = selfdev._read_receipt(directory / published["attempt"] / "runtime-owner.json")
        self.assertEqual(owner["runtime"], published["runtime"])
        self.assertEqual(owner["inode"], Path(published["runtime"]).stat().st_ino)
        self.assertNotIn("preparing", published)
        self.assertNotEqual(published["attempt"], old_attempt)
        self.assertFalse((directory / "launch.json").exists())
        self.assertFalse((directory / "state.json").exists())
        with _mock_supervisor() as retry:
            retry.return_value.pid = os.getpid()
            resumed = selfdev.run_tests(pid)
        self.assertEqual(resumed["status"], "running", resumed)
        self.assertEqual(retry.call_count, 1, "mixed old-state/new-request blocked safe retry")
        current = selfdev._read_receipt(directory / "request.json")
        self.addCleanup(shutil.rmtree, Path(current["runtime"]), True)
        self.assertNotEqual(current["attempt"], old_attempt)
        self.assertNotEqual(current["attempt"], published["attempt"])
        for retired in (old_request, published):
            runtime = Path(retired["runtime"])
            self.assertFalse(runtime.exists())
            intent = selfdev._read_receipt(directory / retired["attempt"] / "runtime-cleanup.json")
            self.assertFalse((runtime.parent / intent["staging_name"]).exists())
        self.assertEqual(os.readlink(directory / "checkout"), current["root"])
        state = selfdev._read_receipt(directory / "state.json")
        self.assertFalse(state and state.get("attempt") != current["attempt"])

    @_REQUIRES_ROOT_GATE
    def test_crash_after_supervisor_spawn_before_launch_recovers_authentic_result(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import unittest
class Smoke(unittest.TestCase):
    def test_candidate(self):
        self.assertTrue(True)
""")
        real_spawn = selfdev._spawn_test_supervisor
        spawned = []

        def spawn_then_crash(supervisor, request_path):
            proc = real_spawn(supervisor, request_path)
            spawned.append(proc)
            raise RuntimeError("crash after supervisor spawn before launch receipt")

        with mock.patch.object(selfdev, "_spawn_test_supervisor", side_effect=spawn_then_crash):
            interrupted = selfdev.run_tests(pid)
        self.assertEqual(interrupted["status"], "error", interrupted)
        directory = self._directory(interrupted)
        self._wait_file(directory / "result.json")
        self.assertEqual(spawned[0].wait(timeout=5), 0)
        request = selfdev._read_receipt(directory / "request.json")
        attempt = request["attempt"]
        self.addCleanup(shutil.rmtree, Path(request["runtime"]), True)
        self.assertTrue((directory / "state.json").is_file())
        self.assertTrue((directory / "result.json").is_file())

        resumed = selfdev.run_tests(pid)
        self.assertEqual((resumed["status"], resumed["exit"], resumed["count"], resumed["skips"]),
                         ("passed", 0, 1, 0), resumed)
        self.assertEqual(len(spawned), 1, "an authentic completed attempt was launched twice")
        self.assertEqual(selfdev._read_receipt(directory / "request.json")["attempt"], attempt)
        launch = selfdev._read_receipt(directory / "launch.json")
        state = selfdev._read_receipt(directory / "state.json")
        self.assertEqual(launch["attempt"], attempt)
        self.assertEqual(launch["supervisor_pid"], spawned[0].pid)
        self.assertEqual(launch["supervisor_started_at"], state["supervisor_started_at"])

    @_REQUIRES_ROOT_GATE
    def test_pre_admission_stop_returns_authentic_stopped_without_launching_tests(self):
        import forge_process

        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """print('candidate-command-started', flush=True)
""")
        directory = None
        supervisor_exits = []

        def stop_then_run(supervisor, request_path):
            nonlocal directory
            directory = request_path.parent
            (directory / "stop-request.json").write_text("{}", encoding="utf-8")
            supervisor_exits.append(forge_process.run(request_path))
            return mock.Mock(pid=os.getpid())

        with mock.patch.object(selfdev, "_spawn_test_supervisor", side_effect=stop_then_run):
            started = selfdev.run_tests(pid)
        self.assertEqual(started["status"], "running", started)
        request = selfdev._read_receipt(directory / "request.json")
        custody = directory / request["attempt"] / "custody"
        self.assertFalse((custody / "admitted").exists(), "cancelled candidate command was admitted")
        # Model return after the short-lived supervisor has exited. An unbound
        # result must not short-circuit recovery forever as unknown.
        with mock.patch.object(selfdev, "_process_identity", return_value=process_liveness.GONE):
            receipt = selfdev.run_tests(pid)
        self.assertEqual(receipt["status"], "stopped", receipt)
        self.assertEqual(supervisor_exits, [1])
        self.assertTrue(receipt["incomplete"])
        state = selfdev._read_receipt(directory / "state.json")
        launch = selfdev._read_receipt(directory / "launch.json")
        result = selfdev._read_receipt(directory / "result.json")
        self.assertEqual(state["status"], "stopped")
        self.assertIs(state["child_running"], False)
        self.assertEqual(state["attempt"], request["attempt"])
        self.assertEqual(launch["attempt"], request["attempt"])
        self.assertEqual(result["attempt"], request["attempt"])
        self.assertEqual(result["log"], str(directory / "command.log"))
        self.assertTrue(forge_process.recoverable_attempt_settled(directory, request, state))
        execution = selfdev._read_receipt(directory / request["attempt"] / "custody/execution.json")
        self.assertIsNone(execution["summary"])
        self.assertIn("before command admission", execution["error"])
        self.assertNotIn("candidate-command-started", (directory / "command.log").read_text())

    @_REQUIRES_ROOT_GATE
    def test_pre_admission_stop_survives_optional_report_write_failure(self):
        import forge_process

        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        write = forge_process._write
        report_attempts = []
        supervisor_exits = []

        def write_with_report_failure(path, value):
            if path.name == "execution.json":
                report_attempts.append(path)
                raise OSError("temporary report write failure")
            return write(path, value)

        def stop_then_run(_supervisor, request_path):
            (request_path.parent / "stop-request.json").write_text("{}", encoding="utf-8")
            with mock.patch.object(forge_process, "_write", side_effect=write_with_report_failure):
                supervisor_exits.append(forge_process.run(request_path))
            return mock.Mock(pid=os.getpid())

        with mock.patch.object(selfdev, "_spawn_test_supervisor", side_effect=stop_then_run) as spawn:
            started = selfdev.run_tests(pid)
            directory = self._directory(started)
            request = selfdev._read_receipt(directory / "request.json")
            custody = directory / request["attempt"] / "custody"
            self.assertEqual(report_attempts, [custody / "execution.json"])
            self.assertEqual(supervisor_exits, [1])
            self.assertFalse((custody / "execution.json").exists())
            self.assertFalse((custody / "admitted").exists())
            self.assertEqual(selfdev._read_receipt(directory / "result.json")["status"], "stopped")
            with mock.patch.object(selfdev, "_process_identity", return_value=process_liveness.GONE):
                for _ in range(2):
                    receipt = selfdev.run_tests(pid)
                    self.assertEqual(receipt["status"], "stopped", receipt)
                    self.assertTrue(receipt["incomplete"])
                    self.assertTrue(selfdev.tests_block_merge(receipt))
            spawn.assert_called_once()

    @_REQUIRES_ROOT_GATE
    def test_real_forge_process_recovers_dead_supervisor_only_after_subreaper_settlement(self):
        import forge_process

        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._write_smoke(pid, """import os
from pathlib import Path
import time
import unittest
class Smoke(unittest.TestCase):
    def test_wait(self):
        scratch = Path(os.environ['TMPDIR'])
        release = scratch / 'release-smoke'
        (scratch / 'smoke-ready').touch()
        end = time.monotonic() + 60
        while not release.exists() and time.monotonic() < end:
            time.sleep(.02)
        self.assertTrue(release.exists(), 'test controller did not release the smoke test')
""")
        attempts = []
        spawn_supervisor = selfdev._spawn_test_supervisor

        def wait_until(predicate, message):
            end = time.monotonic() + 8
            while not predicate():
                if time.monotonic() >= end:
                    self.fail(message)
                time.sleep(.02)

        def release(request):
            scratch = Path(request["child_env"]["TMPDIR"])
            if scratch.is_dir():
                (scratch / "release-smoke").touch()

        def cleanup(supervisor, directory, request, saved_state):
            runtime = Path(request["runtime"])
            attempt = request["attempt"]
            request_path = directory / "request.json"
            state_path = directory / "state.json"
            release(request)
            if supervisor is None:
                # Spawn may have raised after Popen. Ask only this attempt to
                # stop; absence of a handle (or of state) isn't proof of exit.
                if selfdev._read_receipt(request_path).get("attempt") == attempt:
                    selfdev._write_receipt(directory / "stop-request.json", {})
            else:
                try:
                    supervisor.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self.assertEqual(selfdev._read_receipt(request_path).get("attempt"), attempt)
                    selfdev._write_receipt(directory / "stop-request.json", {})
                    try:
                        supervisor.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        supervisor.kill()
                        supervisor.wait(timeout=8)
            if not runtime.exists():
                # A successful retry or terminal read has already removed it.
                return

            def safe_to_remove():
                if supervisor is None:
                    launch = selfdev._read_receipt(directory / "launch.json")
                    launch_pid = launch.get("supervisor_pid")
                    if (launch.get("attempt") != attempt or type(launch_pid) is not int or launch_pid <= 0
                            or not launch.get("supervisor_started_at")
                            or selfdev._process_identity(launch, "supervisor") not in {
                                process_liveness.GONE, process_liveness.OTHER}):
                        return False
                state = saved_state or selfdev._read_receipt(state_path)
                if state:
                    return (state.get("attempt") == attempt
                            and forge_process.recoverable_attempt_settled(directory, request, state))
                # A proven-dead supervisor that didn't even initialize this
                # attempt's custody couldn't have admitted a command.
                return (selfdev._read_receipt(request_path).get("attempt") == attempt
                        and not state_path.exists() and not (directory / attempt / "custody").exists())

            wait_until(safe_to_remove,
                       f"cleanup cannot prove settlement for {attempt}; runtime retained: {runtime}")
            shutil.rmtree(runtime)

        def capture_supervisor(harness, request_path):
            request = selfdev._read_receipt(request_path)
            supervisor = None
            saved_state = {}
            self.addCleanup(lambda: cleanup(supervisor, request_path.parent, request, saved_state))
            supervisor = spawn_supervisor(harness, request_path)
            attempts.append((supervisor, request, saved_state))
            return supervisor

        with mock.patch.object(selfdev, "_spawn_test_supervisor", side_effect=capture_supervisor):
            first = selfdev.run_tests(pid)
            directory = self._directory(first)
            self.assertEqual(len(attempts), 1)
            supervisor, request, state = attempts[0]
            attempt = request["attempt"]
            custody = directory / attempt / "custody"
            self._wait_file(Path(request["child_env"]["TMPDIR"]) / "smoke-ready")
            state.update(selfdev._read_receipt(directory / "state.json"))
            launch = selfdev._read_receipt(directory / "launch.json")
            self.assertEqual(supervisor.pid, state["supervisor_pid"])
            self.assertEqual(state["supervisor_started_at"], launch["supervisor_started_at"])
            self.assertEqual(selfdev.run_tests(pid)["status"], "running")
            self.assertEqual(selfdev._read_receipt(directory / "request.json")["attempt"], attempt)
            helper_pid = state["child_pid"]
            helper = os.pidfd_open(helper_pid)
            verified_helper = False
            try:
                # pidfd_open pins the current PID occupant, not the process
                # named in the receipt. Verify the birth mark and the exact
                # fixture helper before even the first signal.
                self.assertEqual(state["attempt"], attempt)
                self.assertEqual(state["custody"]["pid"], helper_pid)
                self.assertEqual(state["custody"]["directory"], str(custody))
                self.assertEqual(selfdev._process_identity(state, "child"), process_liveness.SAME)
                cmdline = Path(f"/proc/{helper_pid}/cmdline").read_bytes().split(b"\0")
                helper_script = Path(request["runtime"]) / "harness" / "command_child.py"
                self.assertEqual(cmdline[1:], [b"-B", os.fsencode(helper_script), os.fsencode(custody), b""])
                verified_helper = True
                # Admission alone is not readiness. Observe the running smoke
                # test above and the helper's stopped state before killing its owner.
                signal.pidfd_send_signal(helper, signal.SIGSTOP)

                def helper_stopped():
                    self.assertEqual(selfdev._process_identity(state, "child"), process_liveness.SAME)
                    status = Path(f"/proc/{helper_pid}/status").read_text(encoding="utf-8")
                    return any(line.split()[1] == "T" for line in status.splitlines()
                               if line.startswith("State:"))

                wait_until(helper_stopped, "subreaper did not enter SIGSTOP state")
                supervisor.kill()
                self.assertEqual(supervisor.wait(timeout=8), -signal.SIGKILL)
                self.assertTrue(helper_stopped())
                self.assertFalse((custody / "settled.json").exists())
                # A stale terminal state must not authorize an overlapping run.
                selfdev._write_receipt(directory / "state.json", {
                    **state, "status": "done", "child_running": False,
                })
                blocked = selfdev.run_tests(pid)
                self.assertEqual(blocked["status"], "unknown", blocked)
                self.assertEqual(blocked["verification_id"], first["verification_id"])
                self.assertEqual(selfdev._read_receipt(directory / "request.json")["attempt"], attempt)
                self.assertTrue(helper_stopped())
                self.assertFalse((custody / "settled.json").exists())
                self.assertFalse((directory / "result.json").exists())
            finally:
                try:
                    if verified_helper:
                        signal.pidfd_send_signal(helper, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                finally:
                    os.close(helper)
            wait_until(lambda: forge_process.recoverable_attempt_settled(directory, request, state),
                       "original attempt did not settle")
            resumed = selfdev.run_tests(pid)
            self.assertEqual(resumed["verification_id"], first["verification_id"])
            self.assertEqual(len(attempts), 2)
            retry, retry_request, retry_state = attempts[1]
            self.assertNotEqual(retry_request["attempt"], attempt)
            self._wait_file(Path(retry_request["child_env"]["TMPDIR"]) / "smoke-ready")
            retry_state.update(selfdev._read_receipt(directory / "state.json"))
            release(retry_request)
            self.assertEqual(retry.wait(timeout=8), 0)
            self.assertEqual(selfdev.run_tests(pid)["status"], "passed")

    def test_apply_refuses_to_retarget_a_submission_at_same_tip(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        row = selfdev.get(pid)
        self.assertEqual(_sh(self.repo, "git", "checkout", "-qb", "other").returncode, 0)
        self.assertFalse(selfdev.apply(pid)["ok"])
        for ref in (row["target_ref"], "refs/heads/other"):
            self.assertEqual(_sh(self.repo, "git", "rev-parse", ref).stdout.strip(), row["target_old"])
        self.assertIsNone(selfdev.get(pid).get("merge_intent"))

    def test_destination_update_requires_exact_old_oid(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        row = selfdev.get(pid)
        git = selfdev._integration_git

        def advance_before_cas(*args, **kwargs):
            if args[0] == "update-ref":
                self.assertEqual(args[-3::2], (row["target_ref"], row["target_old"]))
                self.assertEqual(_sh(self.repo, "git", "commit", "--allow-empty", "-qm", "advance").returncode, 0)
            return git(*args, **kwargs)

        with mock.patch.object(selfdev, "_integration_git", side_effect=advance_before_cas) as call:
            self.assertFalse(selfdev.apply(pid)["ok"])
        # Objects, then the probe, then the ref: a refused CAS leaves nothing referenced.
        self.assertEqual([c.args[0] for c in call.call_args_list],
                         ["unpack-objects", "read-tree", "update-ref"])
        self.assertEqual(_sh(self.repo, "git", "log", "-1", "--format=%s").stdout.strip(), "advance")
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertFalse(selfdev.restart_requested())

    def test_ref_only_publication_holds_intent_without_restart_or_cleanup(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        git = selfdev._integration_git

        def interrupt_checkout(*args, **kwargs):
            if args[:2] == ("read-tree", "-u"):
                raise subprocess.TimeoutExpired(args, 1)
            return git(*args, **kwargs)

        with mock.patch.object(selfdev, "_integration_git", side_effect=interrupt_checkout):
            self.assertFalse(selfdev.apply(pid)["ok"])
        row = selfdev.get(pid)
        intent = row["merge_intent"]
        self.assertEqual(_sh(self.repo, "git", "rev-parse", intent["ref"]).stdout.strip(), intent["commit"])
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertFalse(selfdev.reject(pid)["ok"])
        self.assertFalse(selfdev.restart_requested())
        self.assertTrue(selfdev.worktree_path(pid).exists())
        self.assertEqual(selfdev.get(pid)["merge_intent"], intent)
        sync = _sh(self.repo, "git", "read-tree", "-u", "-m", intent["old"], intent["commit"])
        self.assertEqual(sync.returncode, 0, sync.stderr)
        # Exercise the literal check independently of Git's status heuristics.
        (self.repo / "core.py").write_bytes(b"VALUE = 2\r\n")
        with mock.patch.object(selfdev, "_integration_clean", return_value=True):
            self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertEqual(selfdev.get(pid)["merge_intent"], intent)
        self.assertTrue(selfdev.worktree_path(pid).exists())
        self.assertFalse(selfdev.restart_requested())
        (self.repo / "core.py").write_bytes(b"VALUE = 2\n")
        self.assertTrue(selfdev.apply(pid)["ok"])
        self.assertEqual(selfdev.get(pid)["merge_ref"], intent["ref"])
        self.assertEqual(selfdev.get(pid)["merge_old"], intent["old"])
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 2\n")

    def test_ignored_file_obstruction_does_not_publish_ref_or_overwrite(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        (wt / "ignored").mkdir()
        (wt / "ignored" / "note").write_text("candidate\n")
        self.assertEqual(_sh(wt, "git", "add", "-f", "ignored/note").returncode, 0)
        self._stage_submission(pid)
        row = selfdev.get(pid)
        obstruction = self.repo / "ignored" / "note"
        obstruction.parent.mkdir()
        obstruction.write_text("local only\n")
        self.assertIn("пробе перехода", selfdev.apply(pid)["msg"])
        self.assertEqual(obstruction.read_text(), "local only\n")
        self.assertEqual(_sh(self.repo, "git", "rev-parse", "HEAD").stdout.strip(), row["target_old"])
        self.assertIsNone(selfdev.get(pid).get("merge_intent"))
        self.assertFalse(selfdev.restart_requested())

    def test_legacy_intent_is_preserved_without_inferring_synchronization(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        row = selfdev.get(pid)
        legacy = {"ref": row["target_ref"], "commit": row["target_old"]}
        selfdev._update(pid, merge_intent=legacy)
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertFalse(selfdev.reject(pid)["ok"])
        self.assertEqual(selfdev.get(pid)["merge_intent"], legacy)
        self.assertTrue(selfdev.worktree_path(pid).exists())
        self.assertFalse(selfdev.restart_requested())

    def test_merge_reconciles_crash_before_ledger_without_second_integration(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._stage_submission(pid)
        update = selfdev._update

        def crash_at_merged(pid, **fields):
            if fields.get("status") == "merged":
                raise RuntimeError("interrupted between Git and ledger")
            return update(pid, **fields)

        with mock.patch.object(selfdev, "_update", side_effect=crash_at_merged):
            with self.assertRaisesRegex(RuntimeError, "between Git and ledger"):
                selfdev.apply(pid)
        first = _sh(self.repo, "git", "rev-parse", "HEAD").stdout.strip()
        row = selfdev.get(pid)
        self.assertEqual(row["status"], "proposed")
        self.assertEqual(row["merge_intent"]["commit"], first)
        self.assertTrue(selfdev.worktree_path(pid).exists(), 'no cleanup before the merged receipt')
        self.assertTrue(selfdev.apply(pid)["ok"])
        self.assertTrue(selfdev.apply(pid)["ok"])
        self.assertEqual(selfdev.get(pid)["status"], "merged")
        self.assertEqual(_sh(self.repo, "git", "rev-parse", "HEAD").stdout.strip(), first)

    @unittest.skipUnless(os.name == "posix", "cross-process POSIX file-lock regression")
    def test_cross_process_ledger_updates_serialize_read_modify_write(self):
        first = self._begin_and_edit("core.py", "VALUE = 2\n")
        second = self._begin_and_edit("core.py", "VALUE = 3\n")
        script = """
import sys, time
from pathlib import Path
import selfdev
selfdev.LEDGER = Path(sys.argv[1])
real_load = selfdev._load
def load():
    value = real_load()
    time.sleep(.15)
    return value
selfdev._load = load
selfdev._update(sys.argv[2], reason=sys.argv[2])
"""
        ps = [subprocess.Popen([sys.executable, "-c", script, str(selfdev.LEDGER), pid])
              for pid in (first, second)]
        try:
            for proc in ps:
                self.assertEqual(proc.wait(timeout=8), 0)
        finally:
            for proc in ps:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        self.assertEqual([selfdev.get(pid)["reason"] for pid in (first, second)], [first, second])


def _trace(marker: Path) -> str:
    """A Git filter body that leaves a trace: proves whether Git ran it."""
    return f"echo ran > '{marker.as_posix()}'"


class GitBoundary(SelfdevFlow):
    """Привилегированный Git работает только с тем, что модуль проверил.

    Staging happens in a separate controlled repository over a literal copy;
    the live repository is addressed through its pinned gitdir and an
    allowlisted local configuration; the gate and apply address the predicted
    integrated tree.
    """

    def _head(self) -> str:
        return _sh(self.repo, "git", "rev-parse", "HEAD").stdout.strip()

    def _advance_live(self, *changes) -> str:
        for rel, text in changes:
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.assertEqual(_sh(self.repo, "git", "add", "-A").returncode, 0)
        self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "live advanced").returncode, 0)
        return self._head()

    def _submitted(self) -> str:
        """A reviewed proposal left unapplied: the real apply runs after a tamper."""
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        with mock.patch.object(selfdev, "apply"):
            message = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        self.assertEqual(selfdev.get(pid)["status"], "proposed", message)
        return pid

    def _nothing_published(self, marker: Path) -> None:
        self.assertFalse(marker.exists(), "настройка предложения исполнилась привилегированным Git")
        self.assertFalse(selfdev.restart_requested())
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")

    def test_local_config_policy_names_every_refused_key_and_accepts_a_fresh_clone(self):
        allowed = [
            ("core.repositoryformatversion", "0"), ("core.filemode", "true"), ("core.bare", "false"),
            ("core.logallrefupdates", "true"), ("core.symlinks", "true"), ("core.ignorecase", "false"),
            ("remote.origin.url", "https://example.invalid/praxis.git"),
            ("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"),
            ("branch.master.remote", "origin"), ("branch.master.merge", "refs/heads/master"),
            ("user.name", "Praxis"), ("user.email", "praxis@local"), ("safe.directory", "/app"),
            ("pull.rebase", "false"), ("core.autocrlf", "false"),
            # Effective values come from the command line, whatever the file says.
            ("core.hooksPath", "/opt/hooks"), ("core.fsmonitor", "true"),
        ]
        policy = selfdev._LIVE_CONFIG_POLICY
        for key, value in allowed:
            with self.subTest(key=key):
                self.assertEqual(selfdev._config_problem([(key, value)], policy), "")
        refused = {
            "filter.evil.clean": "cmd", "filter.evil.process": "cmd", "include.path": "/etc/gitconfig",
            "includeif.gitdir:/opt/.path": "/etc/gitconfig", "commit.gpgsign": "true",
            "tag.gpgsign": "true", "gpg.program": "cmd", "core.editor": "nano", "core.askpass": "cmd",
            "core.autocrlf": "true", "core.eol": "crlf", "core.worktree": "/elsewhere",
            "core.attributesfile": "/etc/attributes", "core.excludesfile": "/etc/exclude",
            "core.sshcommand": "ssh", "core.gitproxy": "cmd", "core.alternateRefsCommand": "cmd",
            "core.sparsecheckout": "true", "core.splitindex": "true", "core.untrackedcache": "true",
            "diff.external": "cmd", "diff.driver.command": "cmd", "diff.driver.textconv": "cmd",
            "merge.driver.driver": "cmd", "credential.helper": "cmd", "core.pager": "less",
            "remote.origin.promisor": "true", "remote.origin.vcs": "hg", "submodule.recurse": "true",
            "uploadpack.packobjectshook": "cmd", "extensions.worktreeconfig": "true",
            "extensions.partialclone": "origin", "extensions.refstorage": "reftable",
            "index.version": "4", "feature.manyfiles": "true", "unknownsection.key": "x",
        }
        for key, value in refused.items():
            with self.subTest(key=key):
                self.assertTrue(selfdev._config_problem([(key, value)], policy), key)
        # The repository this module creates may hold nothing but what `git init` wrote.
        self.assertEqual(selfdev._config_problem([("core.bare", "false"),
                                                  ("core.filemode", "false")],
                                                 selfdev._CONTROLLED_CONFIG_POLICY), "")
        self.assertEqual(selfdev._config_problem([("core.filemode", "false"),
                                                  ("user.name", "Praxis")],
                                                 selfdev._CONTROLLED_CONFIG_POLICY),
                         "ключ вне политики: user.name")

    @unittest.skipUnless(os.name == "posix", "the expected list carries the POSIX core.filemode")
    def test_policy_reads_exactly_what_git_reads_and_refuses_any_spelling_of_include(self):
        previous = os.getcwd()
        config = self.repo / ".git" / "config"
        self.assertEqual(selfdev._local_config_entries(config, config.read_bytes()),
                         [("core.repositoryformatversion", "0"), ("core.filemode", "true"),
                          ("core.bare", "false"), ("core.logallrefupdates", "true"),
                          ("user.name", "t"), ("user.email", "t@t")])
        original = config.read_text(encoding="utf-8")
        # The include target is not a configuration at all: following it would be an error.
        garbage = self.repo / ".git" / "not-a-config"
        garbage.write_bytes(b"\x00\xffnot a configuration file\n")
        config.write_text(original + (
            '[Diff "Driver.With.Dots"]\n\tXFuncName = a \\"quoted\\" value\n'
            '\tContinued = one\\\n    two\n; comment\n# another\n\tEmpty =\n'
            '[INCLUDE]\n\tPATH = ' + garbage.as_posix() + '\n'
            '[includeIf "gitdir:/opt/"]\n\tpath = ' + garbage.as_posix() + '\n'),
            encoding="utf-8")
        raw = config.read_bytes()
        # Inside the repository, `git config --local --no-includes` follows the
        # include on Git 2.47 and fails. The policy's reading must not depend on that.
        os.chdir(self.repo)
        try:
            entries = selfdev._local_config_entries(config, raw)
        finally:
            os.chdir(previous)
        self.assertEqual(entries, [
            ("core.repositoryformatversion", "0"), ("core.filemode", "true"),
            ("core.bare", "false"), ("core.logallrefupdates", "true"),
            ("user.name", "t"), ("user.email", "t@t"),
            ("diff.Driver.With.Dots.xfuncname", 'a "quoted" value'),
            ("diff.Driver.With.Dots.continued", "one    two"),
            ("diff.Driver.With.Dots.empty", ""),
            ("include.path", garbage.as_posix()),
            ("includeif.gitdir:/opt/.path", garbage.as_posix())])
        self.assertEqual(selfdev._config_file_problem(raw), "include в локальной конфигурации")
        self.assertIn("include в локальной конфигурации (include.path)",
                      selfdev._config_problem(entries, selfdev._LIVE_CONFIG_POLICY))
        with self.assertRaisesRegex(RuntimeError, "include в локальной конфигурации"):
            selfdev._verify_live_repository()
        config.write_text(original, encoding="utf-8")
        self.assertEqual(selfdev._verify_live_repository().gitdir, self.repo / ".git")

    def test_hostile_local_filter_and_signing_config_are_refused_by_name_and_never_run(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        marker = self.repo / "filter-ran"
        (wt / ".gitattributes").write_text("* filter=evil\n", encoding="utf-8")
        config = self.repo / ".git" / "config"
        config.write_text(config.read_text(encoding="utf-8") + (
            f'[filter "evil"]\n\tclean = {_trace(marker)}\n\tsmudge = {_trace(marker)}\n'
            f'\tprocess = {_trace(marker)}\n\trequired = true\n[commit]\n\tgpgsign = true\n'),
            encoding="utf-8")
        problem = ""
        try:
            selfdev._test_tree(pid)
        except RuntimeError as refusal:
            problem = str(refusal)
        # Whether or not staging refused, the filter must not have run.
        self._nothing_published(marker)
        self.assertIn("filter.evil.clean", problem)
        with mock.patch.object(selfdev, "apply") as apply:
            response = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        self.assertIn("filter.evil.clean", response)
        apply.assert_not_called()
        self.assertEqual(selfdev.get(pid)["status"], "building")
        # The proposal branch never received a commit.
        self.assertEqual(_sh(self.repo, "git", "rev-parse", "--verify", f"refs/heads/proposal/{pid}").stdout.strip(),
                         self._head())

    def test_worktree_configuration_is_refused_whether_or_not_git_would_read_it(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                pid = self._begin_and_edit("core.py", "VALUE = 2\n")
                marker = self.repo / f"worktree-filter-ran-{enabled}"
                config = self.repo / ".git" / "config"
                original = config.read_text(encoding="utf-8")
                config.write_text(config.read_text(encoding="utf-8") + (
                    "[extensions]\n\tworktreeConfig = true\n" if enabled else ""), encoding="utf-8")
                (self.repo / ".git" / "worktrees" / pid / "config.worktree").write_text(
                    f'[filter "evil"]\n\tclean = {_trace(marker)}\n', encoding="utf-8")
                (selfdev.worktree_path(pid) / ".gitattributes").write_text("* filter=evil\n",
                                                                          encoding="utf-8")
                try:
                    problem = ""
                    try:
                        selfdev._test_tree(pid)
                    except RuntimeError as refusal:
                        problem = str(refusal)
                    self._nothing_published(marker)
                    self.assertRegex(problem, "worktreeConfig|config.worktree")
                    with mock.patch.object(selfdev, "apply") as apply:
                        response = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
                    self.assertRegex(response, "worktreeConfig|config.worktree")
                    apply.assert_not_called()
                finally:
                    config.write_text(original, encoding="utf-8")
                    (self.repo / ".git" / "worktrees" / pid / "config.worktree").unlink()

    def test_replaced_worktree_linkage_refuses_before_any_write(self):
        foreign = _mk_repo()
        self.addCleanup(shutil.rmtree, foreign, True)
        other = self._begin_and_edit("soul/note.md", "# n\nother\n")
        foreign_admin = (self.repo / ".git" / "worktrees" / other).as_posix()
        head = self._head()
        for tamper in ("pointer", "commondir", "head", "registration", "in-progress"):
            with self.subTest(tamper=tamper):
                pid = self._begin_and_edit("core.py", "VALUE = 2\n")
                wt = selfdev.worktree_path(pid)
                admin = self.repo / ".git" / "worktrees" / pid
                if tamper == "pointer":
                    (wt / ".git").write_text(f"gitdir: {foreign_admin}\n", encoding="utf-8")
                elif tamper == "commondir":
                    (admin / "commondir").write_text((foreign / ".git").as_posix() + "\n", encoding="utf-8")
                elif tamper == "head":
                    (admin / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
                elif tamper == "registration":
                    (admin / "gitdir").write_text("/elsewhere/.git\n", encoding="utf-8")
                else:
                    (admin / "index.lock").write_bytes(b"")
                with self.assertRaisesRegex(RuntimeError, "привязка"):
                    selfdev._test_tree(pid)
                with mock.patch.object(selfdev, "apply") as apply:
                    self.assertIn("привязка", selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN))
                apply.assert_not_called()
                self.assertEqual(selfdev._worktree_state(pid), "unknown")
                self.assertTrue(selfdev.worktree_has_work(pid), "нечитаемое дерево читается как работа")
                self.assertFalse(selfdev.reject(pid)["ok"])
                self.assertEqual(self._head(), head)
                self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
                self.assertFalse(selfdev.restart_requested())

    def test_replaced_live_config_or_object_source_refuses_before_publication(self):
        config = self.repo / ".git" / "config"
        original = config.read_text(encoding="utf-8")
        # The include target is a sound configuration: only the directive is refused.
        (self.repo / ".git" / "included.conf").write_text("[user]\n\tname = included\n",
                                                          encoding="utf-8")
        additions = {
            "filter": '[filter "evil"]\n\tclean = echo ran\n',
            "include": "[include]\n\tpath = "
                       + repr((self.repo / ".git" / "included.conf").as_posix()) + "\n",
            "signing": "[commit]\n\tgpgsign = true\n",
            "worktree-config": "[extensions]\n\tworktreeConfig = true\n",
            "conversion": "[core]\n\tautocrlf = true\n",
        }
        for tamper in (*additions, "alternates", "worktree-config-file", "info-attributes"):
            with self.subTest(tamper=tamper):
                pid = self._submitted()
                head = self._head()
                if tamper in additions:
                    with config.open("a", encoding="utf-8") as handle:
                        handle.write(additions[tamper])
                elif tamper == "alternates":
                    (self.repo / ".git" / "objects" / "info" / "alternates").write_text(
                        "/elsewhere/objects\n", encoding="utf-8")
                elif tamper == "info-attributes":
                    # Destination attributes from a file the rehearsal does not reproduce.
                    (self.repo / ".git" / "info" / "attributes").write_text(
                        "* text eol=crlf\n", encoding="utf-8")
                else:
                    (self.repo / ".git" / "config.worktree").write_text("[core]\n\tbare = true\n",
                                                                       encoding="utf-8")
                try:
                    try:
                        result = selfdev.apply(pid, by="auto")
                    except RuntimeError as failure:
                        # The fixture's completed-gate stub reads the proposal itself.
                        result = {"ok": False, "msg": str(failure)}
                    self.assertFalse(result["ok"], result)
                    self.assertIn("Git-граница", result["msg"])
                    self.assertEqual(self._head(), head)
                    self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
                    self.assertIsNone(selfdev.get(pid).get("merge_intent"))
                    self.assertFalse(selfdev.restart_requested())
                    self.assertTrue(selfdev.worktree_path(pid).exists())
                finally:
                    config.write_text(original, encoding="utf-8")
                    (self.repo / ".git" / "config.worktree").unlink(missing_ok=True)
                    (self.repo / ".git" / "objects" / "info" / "alternates").unlink(missing_ok=True)
                    (self.repo / ".git" / "info" / "attributes").unlink(missing_ok=True)

    def test_live_gitdir_replaced_by_a_pointer_closes_every_entry(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        head = self._head()
        (self.repo / ".git").rename(self.repo / ".git-elsewhere")
        # A checkout Git would still discover, but only through an unverified pointer.
        (self.repo / ".git").write_text(
            f"gitdir: {(self.repo / '.git-elsewhere').as_posix()}\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Git-граница"):
            selfdev._test_tree(pid)
        self.assertIn("Git-граница", selfdev.begin("ещё одно")["msg"])
        with mock.patch.object(selfdev, "apply") as apply:
            self.assertIn("Git-граница", selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN))
        apply.assert_not_called()
        self.assertFalse(selfdev.reject(pid)["ok"])
        self.assertEqual(selfdev.reconcile(), {"closed": 0, "restored": 0, "described": 0, "spared": 0})
        self.assertEqual(self._head(), head)
        self.assertFalse(selfdev.restart_requested())

    def test_config_replaced_during_publication_keeps_the_ref_and_the_intent(self):
        pid = self._submitted()
        head = self._head()
        config = self.repo / ".git" / "config"
        original = config.read_text(encoding="utf-8")
        real = selfdev._integration_git

        def swap_before_ref(*args, **kwargs):
            if args[0] == "update-ref":
                with config.open("a", encoding="utf-8") as handle:
                    handle.write('[filter "late"]\n\tclean = echo ran\n')
            return real(*args, **kwargs)

        with mock.patch.object(selfdev, "_integration_git", side_effect=swap_before_ref) as calls, \
                self.assertLogs("praxis-selfdev", level="WARNING") as logged:
            result = selfdev.apply(pid, by="auto")
        self.assertFalse(result["ok"], result)
        self.assertEqual([call.args[0] for call in calls.call_args_list],
                         ["unpack-objects", "read-tree", "update-ref"])
        self.assertTrue(any("filter.late.clean" in line for line in logged.output), logged.output)
        self.assertEqual(self._head(), head)
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
        # The dry run passed, so the intent stays exactly as written, unresolved.
        intent = selfdev.get(pid)["merge_intent"]
        self.assertEqual(intent["old"], head)
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertFalse(selfdev.reject(pid)["ok"])
        self.assertFalse(selfdev.restart_requested())
        # A ref that never moved is not permission to retry blindly: the intent
        # waits for reconciliation even after the configuration is sound again.
        config.write_text(original, encoding="utf-8")
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertEqual(self._head(), head)
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
        self.assertEqual(selfdev.get(pid)["merge_intent"], intent)

    def test_inherited_git_environment_and_external_config_change_nothing(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        clean = selfdev._test_tree(pid)
        head = self._head()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            trace = base / "trace"
            body = _trace(trace)
            hostile = base / "hostile.conf"
            hostile.write_text(f'[filter "evil"]\n\tclean = {body}\n[core]\n\thooksPath = '
                               f"'{(base / 'hooks').as_posix()}'\n\tfsmonitor = {body}\n"
                               '[include]\n\tpath = /etc/hosts\n', encoding="utf-8")
            attributes = base / "attributes"
            attributes.write_text("* filter=evil\n", encoding="utf-8")
            (base / "hooks").mkdir()
            inherited = {
                "GIT_DIR": str(self.repo / ".git"), "GIT_WORK_TREE": str(self.repo),
                "GIT_COMMON_DIR": str(base), "GIT_INDEX_FILE": str(base / "index"),
                "GIT_OBJECT_DIRECTORY": str(base / "objects"),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(base), "GIT_CONFIG": str(hostile),
                "GIT_CONFIG_GLOBAL": str(hostile), "GIT_CONFIG_SYSTEM": str(hostile),
                "GIT_CONFIG_NOSYSTEM": "", "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "filter.evil.clean", "GIT_CONFIG_VALUE_0": body,
                "GIT_ATTR_GLOBAL": str(attributes), "GIT_ATTR_SYSTEM": str(attributes),
                "GIT_TEMPLATE_DIR": str(base / "hooks"), "GIT_GRAFT_FILE": str(base / "grafts"),
                "GIT_SHALLOW_FILE": str(base / "shallow"), "GIT_REPLACE_REF_BASE": "refs/replace",
            }
            with mock.patch.dict(os.environ, inherited):
                self.assertEqual(selfdev._test_tree(pid), clean)
                message = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
            self.assertIn("смёржила сама", message)
            self.assertFalse(trace.exists(), "унаследованная настройка Git исполнилась")
        self.assertNotEqual(self._head(), head)
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 2\n")

    def test_diverged_proposal_is_gated_and_published_as_its_integrated_tree(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        tip = self._advance_live(("new.py", "NEW = True\n"), ("soul/note.md", "# n\nlive\n"))
        with mock.patch.object(selfdev, "apply", wraps=selfdev.apply) as apply:
            message = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        self.assertIn("смёржила сама", message)
        apply.assert_called_once()
        row = selfdev.get(pid)
        tests = row["tests"]
        # The receipt names the tree the live tip receives, not the proposal's own.
        self.assertNotEqual(tests["tree_sha"], tests["proposal_tree_sha"])
        self.assertEqual((tests["target_ref"], tests["target_old"]), ("refs/heads/master", tip))
        merge = row["merge_commit"]
        self.assertEqual(_sh(self.repo, "git", "rev-parse", f"{merge}^{{tree}}").stdout.strip(),
                         tests["tree_sha"])
        self.assertEqual(_sh(self.repo, "git", "rev-parse", f"{merge}^@").stdout.split(),
                         [tip, row["reviewed_commit"]])
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 2\n")
        self.assertEqual((self.repo / "new.py").read_text(), "NEW = True\n")
        self.assertIn("live", (self.repo / "soul" / "note.md").read_text())
        self.assertIn("уже merged", selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN))
        self.assertTrue(selfdev.apply(pid)["ok"])
        self.assertEqual(self._head(), merge)

    def test_recovery_keeps_checkpoint_completed_while_waiting_for_coordinator(self):
        pid = self._begin_and_edit('core.py', 'VALUE = 2\n')
        with mock.patch.object(selfdev, 'apply'):
            selfdev.submit(pid, 'update core', review=RV, reviewer=GN)
        with mock.patch.object(selfdev, '_finish_merge', return_value={'ok': False}):
            self.assertFalse(selfdev.apply(pid)['ok'])
        wt = selfdev.worktree_path(pid)
        source = selfdev.get(pid)['merge_intent']['source']
        checkpoint = []

        @contextlib.contextmanager
        def acquire(*args):
            # A checkpoint finishes before recovery owns the task lock.
            (wt / 'core.py').write_text('VALUE = 3\n')
            r = _sh(wt, 'git', 'commit', '-qam', 'later checkpoint')
            self.assertEqual(r.returncode, 0, r.stderr)
            checkpoint.append(_sh(wt, 'git', 'rev-parse', 'HEAD').stdout.strip())
            yield ''

        with mock.patch.object(selfdev, '_coordinator_guard', acquire):
            self.assertTrue(selfdev.apply(pid)['ok'])
        self.assertEqual(len(checkpoint), 1)
        self.assertNotEqual(checkpoint[0], source)
        self.assertTrue(wt.exists())
        self.assertEqual(_sh(self.repo, 'git', 'rev-parse', 'refs/heads/proposal/' + pid).stdout.strip(), checkpoint[0])
        self.assertEqual((wt / 'core.py').read_text(), 'VALUE = 3\n')
        self.assertEqual((self.repo / 'core.py').read_text(), 'VALUE = 2\n')

    def test_ref_only_publication_of_an_integrated_tree_stays_unresolved(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        self._advance_live(("new.py", "NEW = True\n"))
        with mock.patch.object(selfdev, "apply"):
            selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        self.assertEqual(selfdev.get(pid)["status"], "proposed")
        real = selfdev._integration_git

        def interrupt_checkout(*args, **kwargs):
            if args[:2] == ("read-tree", "-u"):
                raise subprocess.TimeoutExpired(args, 1)
            return real(*args, **kwargs)

        with mock.patch.object(selfdev, "_integration_git", side_effect=interrupt_checkout):
            self.assertFalse(selfdev.apply(pid)["ok"])
        row = selfdev.get(pid)
        self.assertEqual(row["status"], "proposed")
        intent = row["merge_intent"]
        tests = row["tests"]
        self.assertNotEqual(tests["tree_sha"], tests["proposal_tree_sha"])
        self.assertEqual(intent["tree_sha"], tests["tree_sha"])
        self.assertEqual(_sh(self.repo, "git", "rev-parse", intent["ref"]).stdout.strip(), intent["commit"])
        # The ref moved alone: files, ledger, restart and cleanup all stay as they were.
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
        self.assertEqual((self.repo / "new.py").read_text(), "NEW = True\n")
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertFalse(selfdev.reject(pid)["ok"])
        self.assertFalse(selfdev.restart_requested())
        self.assertTrue(selfdev.worktree_path(pid).exists())
        self.assertEqual(selfdev.get(pid)["merge_intent"], intent)
        with mock.patch.object(selfdev, "_integration_clean", return_value=True):
            self.assertFalse(selfdev.apply(pid)["ok"], "чистый status не заменяет буквальную сверку")
        self.assertEqual(selfdev.get(pid)["merge_intent"], intent)
        sync = _sh(self.repo, "git", "read-tree", "-u", "-m", intent["old"], intent["commit"])
        self.assertEqual(sync.returncode, 0, sync.stderr)
        # One wrong byte in a file of the integrated tree holds the intent too.
        (self.repo / "core.py").write_bytes(b"VALUE = 2\r\n")
        with mock.patch.object(selfdev, "_integration_clean", return_value=True):
            self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertFalse(selfdev.restart_requested())
        self.assertEqual(selfdev.get(pid)["merge_intent"], intent)
        (self.repo / "core.py").write_bytes(b"VALUE = 2\n")
        self.assertTrue(selfdev.apply(pid)["ok"])
        self.assertEqual(selfdev.get(pid)["merge_ref"], intent["ref"])
        self.assertEqual(selfdev.get(pid)["merge_old"], intent["old"])
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 2\n")
        self.assertEqual((self.repo / "new.py").read_text(), "NEW = True\n")
        self.assertFalse(selfdev.worktree_path(pid).exists())

    def test_entries_hidden_in_the_worktree_index_never_become_deletions(self):
        # skip-worktree and assume-unchanged hide a missing file from `git status`.
        # Hiding it must not become a proposal that deletes it from the live tree.
        # Each subtest merges into the fixture repository, so the edits differ.
        for value, flag in ((2, "--skip-worktree"), (3, "--assume-unchanged")):
            with self.subTest(flag=flag):
                pid = self._begin_and_edit("core.py", f"VALUE = {value}\n")
                wt = selfdev.worktree_path(pid)
                self.assertEqual(_sh(wt, "git", "update-index", flag, "soul/note.md").returncode, 0)
                (wt / "soul" / "note.md").unlink()
                with mock.patch.object(selfdev, "apply"):
                    message = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
                row = selfdev.get(pid)
                self.assertEqual(row["status"], "proposed", message)
                self.assertEqual(row["files"], ["core.py"])
                self.assertEqual(_sh(self.repo, "git", "cat-file", "blob",
                                     f"{row['reviewed_commit']}:soul/note.md").stdout, "# n\n")
                # Her flag survives the published commit: the worktree still reads clean.
                self.assertIn(_sh(wt, "git", "ls-files", "-v", "soul/note.md").stdout.split()[0], "Sh")
                self.assertEqual(_sh(wt, "git", "status", "--porcelain").stdout, "")
                self.assertEqual(selfdev._worktree_state(pid), "clean")
                self.assertTrue(selfdev.apply(pid)["ok"])
                self.assertEqual((self.repo / "core.py").read_text(), f"VALUE = {value}\n")
                self.assertEqual((self.repo / "soul" / "note.md").read_text(), "# n\n")
                self.assertFalse(selfdev.worktree_path(pid).exists())

    @unittest.skipUnless(os.name == "posix", "POSIX executable mode and symlink semantics")
    def test_proposal_and_integrated_trees_keep_literal_bytes_modes_and_symlinks(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\r\n")
        wt = selfdev.worktree_path(pid)
        (wt / ".gitattributes").write_text("core.py text eol=lf\n*.sh filter=undefined-driver\n",
                                           encoding="utf-8")
        (wt / "core.py").write_bytes(b"VALUE = 2\r\n")
        (wt / "tool.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (wt / "tool.sh").chmod(0o755)
        (wt / "link.py").symlink_to("core.py")
        (wt / "ignored").mkdir()
        (wt / "ignored" / "fixture.txt").write_bytes(b"fixture A\r\n")
        self._advance_live(("new.py", "NEW = True\n"), ("soul/note.md", "# n\nlive\n"))
        observed = selfdev._test_tree(pid)
        self.assertNotEqual(observed["tree_sha"], observed["proposal_tree_sha"])
        fmt = selfdev._live_repository().object_format
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "checkout"
            selfdev._snapshot(wt, out, observed)
            self.assertFalse((out / ".git/objects/info/alternates").exists())
            # The checkout is the integrated tree, literally.
            selfdev._verify_snapshot_tree(out, observed["tree_sha"], fmt)
            for tree in (observed["proposal_tree_sha"], observed["tree_sha"]):
                entries = dict(line.split(b"\t")[::-1] for line in selfdev._snapshot_git(
                    out, "ls-tree", "-rz", "--full-tree", tree).split(b"\0") if line)
                for name, literal, mode in ((b"core.py", b"VALUE = 2\r\n", b"100644"),
                                            (b"tool.sh", b"#!/bin/sh\necho ok\n", b"100755"),
                                            (b"link.py", b"core.py", b"120000")):
                    self.assertEqual(selfdev._snapshot_git(
                        out, "cat-file", "blob", f"{tree}:{name.decode()}"), literal, name)
                    self.assertEqual(entries[name].split()[0], mode, name)
                self.assertNotIn(b"ignored/fixture.txt", entries)
                # new.py exists only in the tree the live tip receives.
                self.assertEqual(b"new.py" in entries, tree == observed["tree_sha"])
            # The tested checkout is the integrated tree, literally, plus ignored inputs.
            self.assertEqual(selfdev._snapshot_git(out, "write-tree").decode().strip(),
                             observed["tree_sha"])
            self.assertEqual((out / "core.py").read_bytes(), b"VALUE = 2\r\n")
            self.assertEqual(stat.S_IMODE((out / "tool.sh").lstat().st_mode), 0o755)
            self.assertEqual(os.readlink(out / "link.py"), "core.py")
            self.assertEqual((out / "new.py").read_text(), "NEW = True\n")
            self.assertIn("live", (out / "soul" / "note.md").read_text())
            self.assertEqual((out / "ignored" / "fixture.txt").read_bytes(), b"fixture A\r\n")
            self.assertEqual(selfdev._snapshot_git(out, "rev-list", "HEAD").decode().splitlines(),
                             [observed["commit"]])
            self.assertEqual(selfdev._input_manifest(out), observed["inputs_sha256"])


    def _attributes(self, *lines: str) -> None:
        """In-tree attributes of the live repository, committed before any proposal begins."""
        (self.repo / ".gitattributes").write_text("".join(line + "\n" for line in lines),
                                                 encoding="utf-8")
        self.assertEqual(_sh(self.repo, "git", "add", ".gitattributes").returncode, 0)
        if _sh(self.repo, "git", "diff", "--cached", "--quiet").returncode:
            self.assertEqual(_sh(self.repo, "git", "commit", "-qm", "live attributes").returncode, 0)

    def _stays_unfinished(self, pid: str) -> dict:
        """No later entry finishes a merge whose destination is not the verified tree."""
        intent = selfdev.get(pid)["merge_intent"]
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertIn("Не отправляю", selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN))
        self.assertFalse(selfdev.reject(pid)["ok"])
        self.assertEqual(selfdev.reconcile(), {"closed": 0, "restored": 0, "described": 0, "spared": 0})
        row = selfdev.get(pid)
        self.assertEqual((row["status"], row["merge_intent"]), ("proposed", intent))
        self.assertFalse(selfdev.restart_requested())
        self.assertTrue(selfdev.worktree_path(pid).exists())
        return intent

    def _refused_before_any_write(self, pid: str, before: bytes, path: str) -> None:
        """The destination would not hold the verified bytes: nothing at all is written."""
        self.assertEqual(_sh(self.repo, "git", "status", "--porcelain").stdout, "")
        with mock.patch.object(selfdev, "apply"):
            message = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        self.assertEqual(selfdev.get(pid)["status"], "proposed", message)
        head = self._head()
        result = selfdev.apply(pid, by="auto")
        self.assertFalse(result["ok"], result)
        # Refused before anything was written: ref, files, ledger, restart, cleanup.
        self.assertEqual(self._head(), head, result)
        self.assertEqual((self.repo / path).read_bytes(), before)
        self.assertFalse((self.repo / "new.py").exists())
        self.assertIsNone(selfdev.get(pid).get("merge_intent"))
        self.assertEqual(selfdev.get(pid)["status"], "proposed")
        self.assertFalse(selfdev.restart_requested())
        self.assertTrue(selfdev.worktree_path(pid).exists())
        # The refusal names the file whose bytes the destination would not keep.
        self.assertIn(path, result["msg"])

    def test_publication_refuses_before_any_write_when_the_destination_converts_the_changed_file(self):
        # The tree keeps LF; the attributes of the destination would write CRLF.
        self._attributes("core.py text eol=crlf")
        self._refused_before_any_write(self._begin_and_edit("core.py", "VALUE = 2\n"),
                                       b"VALUE = 1\n", "core.py")

    def test_publication_allows_preexisting_conversion_in_an_unchanged_file(self):
        self._attributes("core.py text eol=crlf")
        # This normalized file is unrelated to the proposal and is already live in its destination form.
        (self.repo / "core.py").unlink()
        self.assertEqual(_sh(self.repo, "git", "checkout", "--", "core.py").returncode, 0)
        self.assertEqual((self.repo / "core.py").read_bytes(), b"VALUE = 1\r\n")
        pid = self._begin_and_edit("new.py", "NEW = True\n")
        (selfdev.worktree_path(pid) / "core.py").write_bytes(b"VALUE = 1\n")
        with mock.patch.object(selfdev, "apply"):
            selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        result = selfdev.apply(pid, by="auto")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.repo / "core.py").read_bytes(), b"VALUE = 1\r\n")
        self.assertEqual((self.repo / "new.py").read_text(), "NEW = True\n")

    def test_unrelated_runtime_writes_and_normalized_files_survive_publication(self):
        smoke = (self.repo / "test_smoke.py").read_bytes()
        self._attributes("test_smoke.py text eol=crlf")
        (self.repo / "test_smoke.py").unlink()
        self.assertEqual(_sh(self.repo, "git", "checkout", "--", "test_smoke.py").returncode, 0)
        self.assertEqual((self.repo / "test_smoke.py").read_bytes(), smoke.replace(b"\n", b"\r\n"))
        runtime = self.repo / "soul" / "note.md"
        runtime.write_text("# n\nlocal runtime\n", encoding="utf-8")
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        (selfdev.worktree_path(pid) / "test_smoke.py").write_bytes(smoke)
        with mock.patch.object(selfdev, "apply"):
            selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        result = selfdev.apply(pid, by="auto")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 2\n")
        self.assertEqual(runtime.read_text(encoding="utf-8"), "# n\nlocal runtime\n")
        self.assertEqual((self.repo / "test_smoke.py").read_bytes(), smoke.replace(b"\n", b"\r\n"))
        row = selfdev.get(pid)
        selfdev._destination_state(row["tests"]["tree_sha"], paths={b"core.py"})

    def test_runtime_path_changed_locally_and_by_the_proposal_is_not_overwritten(self):
        runtime = self.repo / "soul" / "note.md"
        runtime.write_text("# n\nlocal runtime\n", encoding="utf-8")
        head = self._head()
        pid = self._begin_and_edit("soul/note.md", "# n\nproposal\n")
        with mock.patch.object(selfdev, "apply"):
            selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        result = selfdev.apply(pid, by="auto")
        self.assertFalse(result["ok"], result)
        self.assertIn("soul/note.md", result["msg"])
        self.assertEqual(self._head(), head)
        self.assertEqual(runtime.read_text(encoding="utf-8"), "# n\nlocal runtime\n")
        self.assertIsNone(selfdev.get(pid).get("merge_intent"))

    def test_publication_refuses_before_any_write_when_the_proposal_introduces_a_conversion(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        (selfdev.worktree_path(pid) / ".gitattributes").write_text("*.py text eol=crlf\n",
                                                                  encoding="utf-8")
        self._refused_before_any_write(pid, b"VALUE = 1\n", "core.py")

    def test_attribute_change_rechecks_preexisting_normalized_files_before_ref_update(self):
        self._attributes("core.py text eol=crlf")
        (self.repo / "core.py").unlink()
        self.assertEqual(_sh(self.repo, "git", "checkout", "--", "core.py").returncode, 0)
        self.assertEqual((self.repo / "core.py").read_bytes(), b"VALUE = 1\r\n")
        pid = self._begin_and_edit("new.py", "NEW = True\n")
        (selfdev.worktree_path(pid) / "core.py").write_bytes(b"VALUE = 1\n")
        (selfdev.worktree_path(pid) / ".gitattributes").write_text(
            "core.py text eol=crlf\nother.py text eol=lf\n", encoding="utf-8")
        with mock.patch.object(selfdev, "_same_normalized_entry",
                               wraps=selfdev._same_normalized_entry) as same:
            self._refused_before_any_write(pid, b"VALUE = 1\r\n", "core.py")
        self.assertTrue(any(call.args[1] == b"core.py" for call in same.call_args_list))

    def test_normalized_entry_comparison_uses_real_crlf_bytes(self):
        self._attributes("core.py text eol=crlf")
        (self.repo / "core.py").write_bytes(b"VALUE = 1\r\n")
        with tempfile.TemporaryDirectory() as temp:
            rehearsal = Path(temp)
            (rehearsal / "core.py").write_bytes(b"VALUE = 1\n")
            self.assertFalse(selfdev._same_normalized_entry(rehearsal, b"core.py"))
            (rehearsal / "core.py").write_bytes(b"VALUE = 1\r\n")
            self.assertTrue(selfdev._same_normalized_entry(rehearsal, b"core.py"))

    def test_worktree_index_preserves_tabs_in_paths(self):
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        name = "pkg/a\tb.py"
        (wt / "pkg").mkdir()
        (wt / name).write_bytes(b"VALUE = 3\n")
        self.assertEqual(_sh(wt, "git", "add", "--", name).returncode, 0)
        entries = selfdev._worktree_index(selfdev._proposal_linkage(pid), wt)
        self.assertIn(os.fsencode(name), {path for _, _, _, path in entries})

    def test_index_listing_preserves_tabs_in_paths(self):
        path = b"pkg/a\tb.py"
        listing = b"100644 " + b"0" * 40 + b" 0\t" + path + b"\0"
        self.assertEqual(selfdev._index_listing(listing, "fixture"),
                         {path: (b"100644", b"0" * 40)})

    @unittest.skipUnless(os.name == "posix", "POSIX executable mode and symlink semantics")
    def test_destination_keeps_verified_bytes_for_lf_crlf_binary_and_executable_entries(self):
        self._attributes("* text=auto eol=lf", "*.bin binary")
        pid = self._begin_and_edit("core.py", "VALUE = 2\n")
        wt = selfdev.worktree_path(pid)
        crlf = b"# n\r\nline\r\n"
        (wt / "soul" / "note.md").write_bytes(crlf)
        # Her own Git stores the normalized form; the proposal is the bytes on disk.
        self.assertEqual(_sh(wt, "git", "add", "soul/note.md").returncode, 0)
        staged = subprocess.run(["git", "cat-file", "blob", ":soul/note.md"], cwd=str(wt),
                                capture_output=True)
        self.assertNotIn(b"\r", staged.stdout)
        binary = bytes(range(256)) + b"\r\n\n\r" + bytes(range(255, -1, -1))
        (wt / "data.bin").write_bytes(binary)
        (wt / "tool.sh").write_bytes(b"#!/bin/sh\necho ok\n")
        (wt / "tool.sh").chmod(0o755)
        (wt / "link.py").symlink_to("core.py")
        with mock.patch.object(selfdev, "apply"):
            selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
        observed = selfdev._test_tree(pid)
        with tempfile.TemporaryDirectory() as temp:
            tested = Path(temp) / "checkout"
            selfdev._snapshot(wt, tested, observed)
            self.assertTrue(selfdev.apply(pid, by="auto")["ok"])
            # The live checkout is the verified tree: what was tested is what runs.
            for name in ("core.py", "soul/note.md", "data.bin", "tool.sh"):
                self.assertEqual((self.repo / name).read_bytes(), (tested / name).read_bytes(), name)
            self.assertEqual((self.repo / "core.py").read_bytes(), b"VALUE = 2\n")
            self.assertEqual((self.repo / "soul" / "note.md").read_bytes(), crlf)
            self.assertEqual((self.repo / "data.bin").read_bytes(), binary)
            self.assertEqual(stat.S_IMODE((self.repo / "tool.sh").lstat().st_mode), 0o755)
            self.assertEqual(os.readlink(self.repo / "link.py"), "core.py")
            # Expected against actual: the tree's paths, modes and blobs are the
            # checkout's index and its literal bytes.
            self.assertEqual(selfdev._destination_state(observed["tree_sha"]),
                             {"policy": "literal", "tree_sha": observed["tree_sha"],
                              "tree_entries": len(_listing(tested, observed["tree_sha"]))})
            # Git at the destination agrees by content, not by cached file times.
            os.utime(self.repo / "soul" / "note.md", None)
            self.assertEqual(_sh(self.repo, "git", "status", "--porcelain").stdout, "")


    def test_tampered_destination_before_the_ref_update_keeps_the_ref_and_the_intent(self):
        pid = self._submitted()
        head = self._head()
        smoke = (self.repo / "test_smoke.py").read_bytes()
        real = selfdev._integration_git

        def tamper(*args, **kwargs):
            if args[0] == "unpack-objects":
                # While the objects are carried — after the rehearsal, before
                # the dry run and the ref — a file of the verified tree that
                # the proposal does not touch.
                (self.repo / "test_smoke.py").write_bytes(b"VALUE = 99\ntampered\n")
            return real(*args, **kwargs)

        with mock.patch.object(selfdev, "_integration_git", side_effect=tamper):
            result = selfdev.apply(pid, by="auto")
        self.assertFalse(result["ok"], result)
        # The ref never moved and nothing of ours was written.
        self.assertEqual(self._head(), head)
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
        self.assertEqual((self.repo / "test_smoke.py").read_bytes(), b"VALUE = 99\ntampered\n")
        intent = self._stays_unfinished(pid)
        self.assertEqual((intent["old"], intent["ref"]), (head, "refs/heads/master"))
        # A ref that never moved is not permission to retry blindly.
        (self.repo / "test_smoke.py").write_bytes(smoke)
        self.assertFalse(selfdev.apply(pid)["ok"])
        self.assertEqual(self._head(), head)
        self.assertEqual((self.repo / "core.py").read_text(), "VALUE = 1\n")
        self.assertEqual(selfdev.get(pid)["merge_intent"], intent)

    @unittest.skipUnless(os.name == "posix", "POSIX executable mode and symlink semantics")
    def test_tampered_destination_after_the_ref_update_is_never_finished(self):
        def submitted(value):
            # A different edit each time: the same diff may not be submitted again and again.
            pid = self._begin_and_edit("core.py", f"VALUE = {value}\n")
            with mock.patch.object(selfdev, "apply"):
                message = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", message)
            return pid

        def binary_byte(value):
            _track(self.repo, ("data.bin", bytes(range(256)) * 4))

            def tamper():
                path = self.repo / "data.bin"
                data = bytearray(path.read_bytes())
                data[1000] ^= 1
                path.write_bytes(bytes(data))
            return submitted(value), tamper

        def executable_bit(value):
            _track(self.repo, ("tool.sh", b"#!/bin/sh\necho ok\n", 0o755))
            return submitted(value), lambda: (self.repo / "tool.sh").chmod(0o644)

        def link_target(value):
            self.repo.joinpath("link.py").symlink_to("core.py")
            _track(self.repo)

            def tamper():
                (self.repo / "link.py").unlink()
                (self.repo / "link.py").symlink_to("test_smoke.py")
            return submitted(value), tamper

        def converted_but_clean(value):
            # Only a literal comparison sees it: Git calls the converted file clean.
            self._attributes("test_smoke.py text eol=crlf")
            smoke = (self.repo / "test_smoke.py").read_bytes()
            # The proposal leaves that file as the tree has it.
            pid = self._begin_and_edit("core.py", f"VALUE = {value}\n")
            (selfdev.worktree_path(pid) / "test_smoke.py").write_bytes(smoke)
            with mock.patch.object(selfdev, "apply"):
                message = selfdev.submit(pid, "поднять VALUE", review=RV, reviewer=GN)
            self.assertEqual(selfdev.get(pid)["status"], "proposed", message)

            def tamper():
                (self.repo / "test_smoke.py").write_bytes(smoke.replace(b"\n", b"\r\n"))
            return pid, tamper

        base = self._head()
        for value, (name, case) in enumerate((("binary-byte", binary_byte),
                                              ("executable-bit", executable_bit),
                                              ("link-target", link_target),
                                              ("converted-but-clean", converted_but_clean)), start=2):
            with self.subTest(tamper=name):
                pid = None
                try:
                    pid, tamper = case(value)
                    head = self._head()
                    real = selfdev._integration_git

                    def swap(*args, **kwargs):
                        result = real(*args, **kwargs)
                        if args[0] == "update-ref":
                            tamper()
                        return result

                    with mock.patch.object(selfdev, "_integration_git", side_effect=swap):
                        result = selfdev.apply(pid, by="auto")
                    self.assertFalse(result["ok"], result)
                    intent = self._stays_unfinished(pid)
                    self.assertEqual((intent["old"], intent["ref"]), (head, "refs/heads/master"))
                    # The ref moved alone; that does not make the merge finished.
                    self.assertEqual(self._head(), intent["commit"])
                    self.assertFalse(selfdev.restart_requested())
                finally:
                    # The fixture repository is made as it was for the next tamper; this
                    # proposal stays exactly where reconciliation left it.
                    selfdev._update(pid, status="rejected", merge_intent=None)
                    self.assertEqual(_sh(self.repo, "git", "reset", "-q", "--hard", base).returncode, 0)


# Живой вердикт гнома для тестов (длиннее REVIEW_MIN_CHARS, содержит маркер APPROVED).
GN = ("Гном смотрел дифф целиком (свежий контекст): VERDICT: APPROVED — блокирующих "
      "находок нет, ход мысли в комментариях прикладываю")


if __name__ == "__main__":
    unittest.main()
