"""Old proposal runs can release process custody, never a current gate verdict."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import process_liveness
import selfdev


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux proposal subreaper records")
class HistoricalAdmission(unittest.TestCase):
    owner = "old-proposal"
    next_id = "verify-" + "f" * 32
    attempt = "a" * 32
    nonce = "b" * 48
    observed = {"commit": "1" * 40, "tree_sha": "2" * 40, "proposal_tree_sha": "3" * 40,
                "inputs_sha256": "4" * 64, "target_ref": "refs/heads/master", "target_old": "5" * 40}

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checks = self.base / "checks"
        self.enterContext(mock.patch.object(selfdev, "VERIFICATION_DIR", self.checks))
        self.identities = {(11, "101"): process_liveness.GONE, (22, "102"): process_liveness.OTHER}
        self.enterContext(mock.patch.object(process_liveness, "identify", side_effect=lambda pid, birth:
            process_liveness.Identity(self.identities.get((pid, birth), process_liveness.UNPROVEN), "fixture")))

    @staticmethod
    def _write(path, record):
        path.write_text(json.dumps(record), encoding="utf-8")
        path.chmod(0o600)

    def _fixture(self, *, v5=False, current=False):
        vid = "verify-" + "1" * 32
        request = {"proposal_id": self.owner, "attempt": self.attempt, "recoverable_custody": True,
                   "cwd": str(self.base / "old-checkout"), "argv": [sys.executable, "praxis_test.py", "discover", "-q"]}
        launch = {"attempt": self.attempt, "supervisor_pid": 11, "supervisor_started_at": "101", "detached": True}
        state = {**launch, "child_pid": 22, "child_started_at": "102", "status": "timed_out", "child_running": False}
        if v5 or current:
            root = self.base / "praxis-proposal-runtime-old"
            if current:
                vid = selfdev._verification_id(self.owner, self.observed, harness_commit="6" * 40, timeout=30)
                argv = selfdev._test_argv(root, 65534, 65534)
                command = selfdev._TEST_COMMAND
                request["test_versions"] = selfdev._test_versions()
            else:
                prefix = [sys.executable, "-I", "-B", "-c", "# previous runner; never execute\n"]
                self.enterContext(mock.patch.object(selfdev, '_V5_WRAPPERS', {hashlib.sha256(prefix[4].encode()).hexdigest()}))
                argv = prefix + [str(root / "harness/praxis_test.py"), "65534", "65534"]
                command = "pinned proposal bootstrap: unittest discover -q"
                template = selfdev._command_sha256(prefix + ["harness/praxis_test.py", "0", "0"])
                key = "\0".join(("v5", self.owner, "1" * 40, "2" * 40, "3" * 40, "4" * 64,
                                 "refs/heads/master", "5" * 40, "30", "6" * 40, template))
                vid = "verify-" + hashlib.sha256(key.encode()).hexdigest()[:32]
            request.update(self.observed, runtime=str(root), cwd=str(root / "checkout"), root=str(root / "checkout"),
                           child_uid=65534, child_gid=65534, execution_channel=True, external_runner=True,
                           command=command, mode="battery-all" if current else "serial", timeout=30, harness_commit="6" * 40, argv=argv,
                           command_sha256=selfdev._command_sha256(argv))
            state["command_cwd"] = request["root"]
        request["id"] = vid
        self.old = self.checks / vid
        self.custody = self.old / self.attempt / "custody"
        for path in (self.checks, self.old, self.custody.parent, self.custody):
            path.mkdir(mode=0o700)
        state["custody"] = {"kind": "linux-subreaper-v1", "pid": 22, "directory": str(self.custody),
                            "nonce": self.nonce}
        helper = {"command": request["argv"], "parent_pid": 11, "nonce": self.nonce,
                  "shell": False, "deferred": True, "parent_lifeline": True}
        if v5 or current:
            helper.update(external_runner=True, execution_channel=True)
        self._write(self.old / "request.json", request)
        self._write(self.old / "state.json", state)
        self._write(self.old / "launch.json", launch)
        self._write(self.custody / "request.json", helper)
        self._write(self.custody / "settled.json", {"subreaper_pid": 22, "nonce": self.nonce,
                                                  "exit_code": -9, "settled": True, "stopped": True})
        self._write(self.old / "result.json", {"attempt": self.attempt, "status": "timed_out", "code": -1,
                                               "log": str(self.old / "command.log")})
        (self.old / "run.lock").touch(mode=0o600)
        return request

    def _scan(self):
        with selfdev._file_lock(self.checks / "shared-uid-admission.lock"):
            return selfdev._find_unsettled_verification(self.next_id)

    def _assert_resource_only(self, request):
        def evidence():
            return {p: (p.stat().st_ino, p.read_bytes()) for p in self.old.rglob("*") if p.is_file()}

        before = evidence()
        self.assertEqual(self._scan(), ("retry", ""))
        with selfdev._file_lock(self.old / "run.lock"):
            self.assertEqual(selfdev._dead_attempt_status(self.old, request), "unknown")
            self.assertIsNone(selfdev._settlement_proof(self.old, self.owner, request))
        with mock.patch.object(selfdev, "_cleanup_test_runtime") as cleanup:
            selfdev._reconcile_verification_runtimes()
            self.assertEqual(selfdev._read_test_verification(self.owner, self.old.name)["status"], "unknown")
            cleanup.assert_not_called()
        self.assertEqual(evidence(), before)

    def test_pinned_before_command_digest_needs_independent_helper_binding(self):
        request = self._fixture()
        runtime = self.base / "old-run"
        request.update(runtime=str(runtime), cwd=str(runtime / "checkout"), root=str(runtime / "checkout"),
                       child_uid=65534, child_gid=65534, execution_channel=True, external_runner=True,
                       commit="1"*40, tree_sha="2"*40, harness_commit="3"*40, inputs_sha256="4"*64,
                       command="historical pinned runner", mode="serial", timeout=1200)
        self._write(self.old / "request.json", request)
        helper = self.custody / "request.json"
        self.assertEqual(self._scan(), ("unknown", self.old.name))
        self._write(helper, {**json.loads(helper.read_bytes()), "child_uid": 65534, "child_gid": 65534,
                             "external_runner": True, "execution_channel": True})
        self._assert_resource_only(request)
        self._reject_changes([(helper, "child_uid", 42), (helper, "nonce", "wrong"),
                              (self.old / "request.json", "target_old", "a" * 40)])

    def test_pre_harness_timeout_releases_only_the_uid(self):
        self._assert_resource_only(self._fixture())

    def test_pre_harness_shell_command_must_match_custody_exactly(self):
        request = self._fixture()
        del request["argv"]
        request["command"] = "python praxis_test.py discover -q"
        self._write(self.old / "request.json", request)
        self.assertEqual(self._scan(), ("unknown", self.old.name))
        helper = self.custody / "request.json"
        self._write(helper, {**json.loads(helper.read_bytes()), "shell": True, "command": request["command"]})
        self._assert_resource_only(request)

    def test_previous_v5_bootstrap_releases_only_the_uid(self):
        request = self._fixture(v5=True)
        with mock.patch.object(selfdev, '_V5_WRAPPERS', set()):
            self.assertEqual(self._scan(), ('unknown', self.old.name))
        self._assert_resource_only(request)

    def _lose_supervisor(self):
        # forge_process publishes the running state before admission. The
        # subreaper can settle after that writer disappears, without a result.
        path = self.old / "state.json"
        state = json.loads(path.read_bytes())
        state["status"] = "running"
        del state["child_running"]
        self._write(path, state)
        (self.old / "result.json").unlink()

    def test_v5_supervisor_loss_releases_only_the_uid_after_exact_settlement(self):
        request = self._fixture(v5=True)
        self._lose_supervisor()
        self._assert_resource_only(request)
        state = self.old / "state.json"
        settled = self.custody / "settled.json"
        self._reject_changes([(state, "child_running", True), (state, "child_running", False),
                              (state, "status", "unknown"), (state, "status", "error"),
                              (state, "command_cwd", "/elsewhere"), (state, "child_started_at", None),
                              (self.old / "launch.json", "attempt", "e" * 32),
                              (self.old / "request.json", "command_sha256", "0" * 64),
                              (settled, "nonce", "wrong"), (settled, "subreaper_pid", 23)])
        self._assert_live_or_unproven_blocked()
        settled.unlink()
        self.assertEqual(self._scan(), ("unknown", self.old.name))

    def test_v5_unresolved_supervisor_loss_can_settle_later(self):
        import forge_process
        request = self._fixture(v5=True)
        self._lose_supervisor()
        state_path = self.old / "state.json"
        state = json.loads(state_path.read_bytes())
        forge_process._unresolved(self.old, state, "supervisor exception after spawn")
        state_path.chmod(0o600)
        path = self.custody / "settled.json"
        proof = json.loads(path.read_bytes())
        path.unlink()
        self.assertEqual(self._scan(), ("unknown", self.old.name))
        self._write(path, proof)
        self._assert_resource_only(request)
        self._reject_changes([(state_path, "liveness", ""), (state_path, "finished", None)])

    def test_current_supervisor_loss_still_releases_uid_without_test_credit(self):
        self._fixture(current=True)
        self._lose_supervisor()
        self.assertEqual(self._scan(), ("retry", ""))
        self.assertEqual(selfdev._read_test_verification(self.owner, self.old.name)["status"], "unknown")

    def test_pre_digest_supervisor_loss_still_needs_terminal_state(self):
        self._fixture()
        self._lose_supervisor()
        self.assertEqual(self._scan(), ("unknown", self.old.name))

    def test_new_request_actually_reaches_spawn_after_old_claim(self):
        self._fixture()
        claim = self.checks / "proposal-admission" / (hashlib.sha256(self.owner.encode()).hexdigest() + ".json")
        claim.parent.mkdir()
        self._write(claim, {"schema": 1, "proposal_id": self.owner, "verification_id": self.old.name})
        runtime = self.base / "praxis-proposal-runtime-new"
        (runtime / "harness").mkdir(parents=True)
        staged = contextlib.nullcontext((runtime, runtime / "checkout", {}, 65534, 65534))
        with (mock.patch.object(selfdev, "get", return_value={"status": "building"}),
              mock.patch.object(selfdev, "_test_tree", return_value=self.observed),
              mock.patch.object(selfdev, "_deployed_harness_commit", return_value="7" * 40),
              mock.patch.object(selfdev, "_stage_candidate_snapshot", return_value=staged),
              mock.patch.object(selfdev, "_snapshot_test_harness"),
              mock.patch.object(selfdev, "_spawn_test_supervisor") as spawn):
            spawn.return_value.pid = os.getpid()
            with selfdev._file_lock(self.old / "run.lock"):
                self.assertEqual(selfdev._start_test_verification(self.owner)["blocked_by_verification_id"], self.old.name)
                spawn.assert_not_called()
            started = selfdev._start_test_verification(self.owner)
            self.assertEqual(started["status"], "running", started)
            self.assertNotEqual(started["verification_id"], self.old.name)
            spawn.assert_called_once()
            self.assertTrue((self.checks / started["verification_id"] / "request.json").is_file())

    def _reject_changes(self, cases):
        for path, key, value in cases:
            with self.subTest(path=path.name, key=key, value=value):
                before = json.loads(path.read_bytes())
                damaged = dict(before)
                if value is None:
                    del damaged[key]
                else:
                    damaged[key] = value
                self._write(path, damaged)
                try:
                    self.assertEqual(self._scan(), ("unknown", self.old.name))
                finally:
                    self._write(path, before)

    def test_incomplete_or_conflicting_old_custody_remains_blocking(self):
        self._fixture()
        self.identities[(11, "bad")] = process_liveness.GONE  # absence cannot substitute for a birth mark
        state = self.old / "state.json"
        launch = self.old / "launch.json"
        helper = self.custody / "request.json"
        settled = self.custody / "settled.json"
        self._reject_changes([(state, "child_running", True), (state, "status", "running"),
                              (launch, "attempt", "e" * 32), (state, "supervisor_started_at", "bad"),
                              (state, "child_started_at", None), (launch, "supervisor_pid", 2**80),
                              (state, "child_pid", 2**80), (helper, "nonce", "wrong"),
                              (helper, "parent_pid", 23), (helper, "command", ["different"]),
                              (settled, "settled", 1), (settled, "subreaper_pid", 23),
                              (settled, "nonce", "wrong"), (settled, "exit_code", False)])
        settled.unlink()
        self.assertEqual(self._scan(), ("unknown", self.old.name))

    def test_live_or_unprovable_birth_identity_never_releases_the_uid(self):
        self._fixture()
        self._assert_live_or_unproven_blocked()

    def _assert_live_or_unproven_blocked(self):
        for identity in tuple(self.identities):
            for verdict in (process_liveness.SAME, process_liveness.UNPROVEN):
                with self.subTest(identity=identity, verdict=verdict), mock.patch.dict(self.identities, {identity: verdict}):
                    self.assertEqual(self._scan()[1], self.old.name)

    def test_redirected_custody_is_not_evidence(self):
        self._fixture()
        other = self.base / "elsewhere"
        self.custody.rename(other)
        self.custody.symlink_to(other, target_is_directory=True)
        self.assertEqual(self._scan(), ("unknown", self.old.name))

    def test_legacy_requires_private_independent_launch_record(self):
        self._fixture()
        helper = self.custody / "request.json"
        helper.chmod(0o666)
        self.assertEqual(self._scan(), ("unknown", self.old.name))
        helper.unlink()
        self.assertEqual(self._scan(), ("unknown", self.old.name))

    def test_missing_modern_fields_do_not_downgrade_to_legacy(self):
        request = self._fixture(current=True)
        self.assertEqual(self._scan(), ("retry", ""))
        path = self.old / "request.json"
        state = self.old / "state.json"
        self._reject_changes([(path, "command_sha256", None), (state, "command_cwd", None)])
        del request["command_sha256"]
        self._write(path, request)
        self._reject_changes([(state, "command_cwd", None)])

    def test_previous_v5_requires_stored_digest_cwd_and_original_template_identity(self):
        request = self._fixture(v5=True)
        path = self.old / "request.json"
        self._reject_changes([(path, "command_sha256", "0" * 64), (path, "harness_commit", "e" * 40),
                              (path, "commit", "e" * 40), (self.old / "state.json", "command_cwd", "/elsewhere")])
        request["argv"][4] += "# altered after launch"
        request["command_sha256"] = selfdev._command_sha256(request["argv"])
        self._write(path, request)
        self.assertEqual(self._scan(), ("unknown", self.old.name))
