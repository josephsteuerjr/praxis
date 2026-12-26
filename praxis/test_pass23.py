"""PASS 23 Forge: task place, correct edits, processes and coding-agent wiring."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import forge


class ForgeCase(unittest.TestCase):
    def test_agent_spawn_preserves_positional_iteration_budget(self):
        task_id = self.start()
        with mock.patch.object(forge, "_spawn_runner", return_value=424242):
            out = forge.agent(task_id, "spawn", "", "map", "scout", 3, 5000)
        agent_id = re.search(r"(agent-[0-9a-f]+)", out).group(1)
        req = forge._read_json(forge._unit_dir(task_id, "agents", agent_id) / "request.json")
        self.assertEqual(req["max_iters"], 3)
        self.assertEqual(req["model"], "")

    def test_coding_agent_wrapper_preserves_positional_iteration_budget(self):
        import agent as main_agent
        with mock.patch.object(forge, "agent", return_value="spawned") as spawn:
            self.assertEqual(main_agent.tool_coding_agent(
                "code-test", "spawn", "", "map", "scout", 3, 5000,
                model="gpt-5.6-terra"), "spawned")
        self.assertEqual(spawn.call_args.kwargs["max_iters"], 3)
        self.assertEqual(spawn.call_args.kwargs["model"], "gpt-5.6-terra")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "README.md").write_text("# demo\n", encoding="utf-8")
        (self.project / "app.py").write_text("def answer():\n    return 41\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        subprocess.run(["git", "-C", str(self.project), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.project), "-c", "user.name=Test", "-c",
                        "user.email=test@example.invalid", "commit", "-q", "-m", "init"], check=True)
        self.old_base, self.old_state, self.old_tasks = forge.BASE, forge.STATE_DIR, forge.TASKS_DIR
        forge.BASE = self.base
        forge.STATE_DIR = self.base / "state"
        forge.TASKS_DIR = forge.STATE_DIR / "tasks"

    def tearDown(self):
        forge.BASE, forge.STATE_DIR, forge.TASKS_DIR = self.old_base, self.old_state, self.old_tasks
        self.tmp.cleanup()

    def start(self, isolation: str = "direct") -> str:
        out = forge.start("make answer exact", target=str(self.project), isolation=isolation)
        m = re.search(r"coding-задача (code-[0-9a-f]+)", out)
        self.assertIsNotNone(m, out)
        return m.group(1)

    def test_start_orients_on_real_place_and_persists(self):
        task_id = self.start()
        task = forge.get(task_id)
        self.assertEqual(task["root"], str(self.project.resolve()))
        self.assertEqual(task["status"], "active")
        orientation = forge.inspect(task_id, "orientation")
        self.assertIn("Python 1", orientation)
        self.assertIn("README.md", orientation)
        self.assertIn("git status", orientation)
        self.assertIn(task_id, forge.list_tasks())

    def test_hash_aware_replace_rejects_stale_worker(self):
        task_id = self.start()
        read = forge.inspect(task_id, "read", path="app.py")
        old_hash = re.search(r"sha256=([0-9a-f]+)", read).group(1)
        out = forge.edit(task_id, "replace", path="app.py", old="return 41", new="return 42",
                         expected_sha256=old_hash)
        self.assertIn("sha256", out)
        stale = forge.edit(task_id, "replace", path="app.py", old="return 42", new="return 43",
                           expected_sha256=old_hash)
        self.assertIn("Конфликт версии", stale)
        self.assertIn("return 42", (self.project / "app.py").read_text(encoding="utf-8"))

    def test_concurrent_workers_serialize_mutation_and_one_rebases(self):
        task_id = self.start()
        read = forge.inspect(task_id, "read", path="app.py")
        old_hash = re.search(r"sha256=([0-9a-f]+)", read).group(1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(forge.edit, task_id, "replace", path="app.py", old="return 41",
                            new=f"return {value}", expected_sha256=old_hash)
                for value in (42, 43)
            ]
        results = [f.result() for f in futures]
        self.assertEqual(sum("Конфликт версии" in x for x in results), 1, results)
        self.assertEqual(sum("sha256" in x and "Конфликт" not in x for x in results), 1, results)
        final = (self.project / "app.py").read_text(encoding="utf-8")
        self.assertTrue("return 42" in final or "return 43" in final)

    def test_checked_multifile_patch_and_diff(self):
        task_id = self.start()
        patch = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def answer():
-    return 41
+    return 42
diff --git a/test_app.py b/test_app.py
new file mode 100644
--- /dev/null
+++ b/test_app.py
@@ -0,0 +1,5 @@
+import unittest
+import app
+class T(unittest.TestCase):
+    def test_answer(self): self.assertEqual(app.answer(), 42)
+
"""
        out = forge.edit(task_id, "patch", patch=patch)
        self.assertIn("Patch применён", out)
        diff = forge.inspect(task_id, "diff")
        self.assertIn("return 42", diff)
        self.assertIn("test_app.py", diff)

    def test_foreground_run_keeps_evidence(self):
        task_id = self.start()
        out = forge.run(task_id, f'"{sys.executable}" -c "print(6*7)"', timeout=20)
        self.assertIn("42", out)
        self.assertIn("[command: ok", out)
        history = forge.inspect(task_id, "history", end=10)
        self.assertIn('"kind": "command"', history)

    def test_background_process_is_nonblocking_and_pollable(self):
        task_id = self.start()
        out = forge.process(task_id, "start",
                            command=f'"{sys.executable}" -c "print(\'FORGE_PROCESS_OK\')"',
                            name="probe")
        proc_id = re.search(r"(proc-[0-9a-f]+)", out).group(1)
        self.assertIn("Стартовал", out)
        polled = ""
        for _ in range(60):
            polled = forge.process(task_id, "poll", process_id=proc_id)
            if "FORGE_PROCESS_OK" in polled and '"status": "done"' in polled:
                break
            time.sleep(.05)
        self.assertIn("FORGE_PROCESS_OK", polled)
        self.assertIn('"status": "done"', polled)

    def test_background_timeout_reports_distinct_state(self):
        task_id = self.start()
        out = forge.process(
            task_id, "start",
            command=f'"{sys.executable}" -c "import time; print(\'BEGIN\', flush=True); time.sleep(20)"',
            name="timeout-probe", timeout=1)
        proc_id = re.search(r"(proc-[0-9a-f]+)", out).group(1)
        polled = ""
        for _ in range(80):
            polled = forge.process(task_id, "poll", process_id=proc_id)
            if '"status": "timed_out"' in polled:
                break
            time.sleep(.05)
        self.assertIn("BEGIN", polled)
        self.assertIn('"status": "timed_out"', polled)

    def test_agent_spawn_writes_independent_request(self):
        task_id = self.start()
        with mock.patch.object(forge, "_spawn_runner", return_value=424242):
            out = forge.agent(task_id, "spawn", brief="map the test seams", role="scout")
        agent_id = re.search(r"(agent-[0-9a-f]+)", out).group(1)
        req = forge._read_json(forge._unit_dir(task_id, "agents", agent_id) / "request.json")
        self.assertEqual(req["role"], "scout")
        self.assertEqual(req["root"], str(self.project.resolve()))
        self.assertEqual(req["brief"], "map the test seams")
        self.assertEqual(req["model"], "")

    def test_agent_spawn_persists_requested_model(self):
        task_id = self.start()
        with mock.patch.object(forge, "_spawn_runner", return_value=424242):
            out = forge.agent(task_id, "spawn", brief="map with terra", role="scout",
                              model="gpt-5.6-terra")
        agent_id = re.search(r"(agent-[0-9a-f]+)", out).group(1)
        req = forge._read_json(forge._unit_dir(task_id, "agents", agent_id) / "request.json")
        self.assertEqual(req["model"], "gpt-5.6-terra")

    def test_worker_executes_real_tool_loop_and_writes_result(self):
        import forge_worker
        import llm

        task_id = self.start()
        agent_id = "agent-testloop"
        request_path = forge._unit_dir(task_id, "agents", agent_id) / "request.json"
        request = {"id": agent_id, "task_id": task_id, "goal": "make answer exact",
                   "root": str(self.project), "proposal_id": "", "role": "worker",
                   "brief": "change 41 to 42", "max_iters": 4, "created": forge._now()}
        forge._atomic_json(request_path, request)
        tool_call = llm.LLMResponse(
            blocks=[{"type": "tool_use", "id": "call-1", "name": "edit",
                     "input": {"action": "replace", "path": "app.py",
                               "old": "return 41", "new": "return 42"}}],
            stop_reason="tool_use", model="fake-coder")
        final = llm.LLMResponse(text="Changed app.py and verified the resulting diff.",
                                stop_reason="end_turn", model="fake-coder")
        with mock.patch.object(forge_worker.llm, "chat", side_effect=[tool_call, final]) as chat:
            code = forge_worker.run(request_path)
        self.assertEqual(code, 0)
        self.assertTrue(all(call.kwargs.get("model") is None for call in chat.call_args_list))
        self.assertIn("return 42", (self.project / "app.py").read_text(encoding="utf-8"))
        result = forge._read_json(request_path.parent / "result.json")
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["tool_calls"], 1)
        self.assertEqual(result["model_requested"], "")
        self.assertEqual(result["model"], "fake-coder")
        self.assertIn("Changed app.py", result["result"])

    def test_worker_passes_model_override_and_records_actual_model(self):
        import forge_worker
        import llm

        task_id = self.start()
        agent_id = "agent-model-override"
        request_path = forge._unit_dir(task_id, "agents", agent_id) / "request.json"
        request = {"id": agent_id, "task_id": task_id, "goal": "inspect",
                   "root": str(self.project), "proposal_id": "", "role": "scout",
                   "brief": "inspect without edits", "model": "gpt-5.6-terra",
                   "max_iters": 2, "created": forge._now()}
        forge._atomic_json(request_path, request)
        final = llm.LLMResponse(text="Mapped the seams.", stop_reason="end_turn",
                                model="gpt-5.6-terra")
        with mock.patch.object(forge_worker.llm, "chat", return_value=final) as chat:
            code = forge_worker.run(request_path)
        self.assertEqual(code, 0)
        self.assertEqual(chat.call_args.kwargs["model"], "gpt-5.6-terra")
        result = forge._read_json(request_path.parent / "result.json")
        self.assertEqual(result["model_requested"], "gpt-5.6-terra")
        self.assertEqual(result["model"], "gpt-5.6-terra")
        self.assertEqual(result["status"], "done")

    def test_worker_retains_received_torn_iteration_without_replaying_or_dispatch(self):
        import forge_worker
        import llm

        task_id = self.start()
        agent_id = "agent-retry-torn"
        request_path = forge._unit_dir(task_id, "agents", agent_id) / "request.json"
        request = {"id": agent_id, "task_id": task_id, "goal": "make answer exact",
                   "root": str(self.project), "proposal_id": "", "role": "worker",
                   "brief": "change 41 to 42", "max_iters": 4, "created": forge._now()}
        forge._atomic_json(request_path, request)
        partial = llm.LLMResponse(
            text="I was about to edit",
            blocks=[{"type": "tool_use", "id": "partial-call", "name": "edit",
                     "input": {"action": "replace", "path": "app.py",
                               "old": "return 41", "new": "return 99"}}],
            stop_reason="error", model="fake-coder")
        torn = llm.TornStreamError("incomplete chunked read", partial=partial)
        tool_call = llm.LLMResponse(
            blocks=[{"type": "tool_use", "id": "call-1", "name": "edit",
                     "input": {"action": "replace", "path": "app.py",
                               "old": "return 41", "new": "return 42"}}],
            stop_reason="tool_use", model="fake-coder")
        final = llm.LLMResponse(text="Changed once after transport recovery.",
                                stop_reason="end_turn", model="fake-coder")
        with mock.patch.dict(os.environ, {
                "PRAXIS_FORGE_TRANSPORT_RETRIES": "1",
                "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}), \
                mock.patch.object(forge_worker.llm, "chat",
                                  side_effect=[torn, tool_call, final]) as chat:
            code = forge_worker.run(request_path)
        self.assertEqual(code, 2)
        self.assertEqual(chat.call_count, 1)
        file_text = (self.project / "app.py").read_text(encoding="utf-8")
        self.assertIn("return 41", file_text)
        self.assertNotIn("return 99", file_text,
                         "tool-looking partial from TornStreamError must never be dispatched")
        result = forge._read_json(request_path.parent / "result.json")
        self.assertEqual(result['status'],'error')
        self.assertEqual(result['trace'],[])
        self.assertTrue(list((request_path.parent/'payloads').glob('*.txt')))

    def test_worker_retries_proven_pre_admission_refusal_of_final_summary(self):
        import forge_worker
        import llm

        task_id = self.start()
        agent_id = "agent-summary-retry"
        request_path = forge._unit_dir(task_id, "agents", agent_id) / "request.json"
        request = {"id": agent_id, "task_id": task_id, "goal": "make answer exact",
                   "root": str(self.project), "proposal_id": "", "role": "worker",
                   "brief": "change 41 to 42", "max_iters": 1, "created": forge._now()}
        forge._atomic_json(request_path, request)
        tool_call = llm.LLMResponse(
            blocks=[{"type": "tool_use", "id": "call-1", "name": "edit",
                     "input": {"action": "replace", "path": "app.py",
                               "old": "return 41", "new": "return 42"}}],
            stop_reason="tool_use", model="fake-coder")
        recovered = llm.LLMResponse(text="Summary recovered after the transport break.",
                                    stop_reason="end_turn", model="fake-coder")
        refused=llm.BrokenChannelError('summary request was not admitted')
        refused.request_not_admitted=True
        with mock.patch.dict(os.environ, {
                "PRAXIS_FORGE_TRANSPORT_RETRIES": "1",
                "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}), \
                mock.patch.object(forge_worker.llm, "chat", side_effect=[
                    tool_call, refused, recovered,
                ]) as chat:
            code = forge_worker.run(request_path)
        self.assertEqual(code, 0)
        self.assertEqual(chat.call_count, 3)
        self.assertIsNone(chat.call_args_list[1].kwargs["tools"])
        self.assertIsNone(chat.call_args_list[2].kwargs["tools"])
        result = forge._read_json(request_path.parent / "result.json")
        self.assertEqual(result["status"], "stalled")
        self.assertEqual(result["tool_calls"], 1)
        self.assertIn("Summary recovered", result["result"])

    def test_transport_retry_environment_is_bounded_and_finite(self):
        import forge_worker

        with mock.patch.dict(os.environ, {
                "PRAXIS_FORGE_TRANSPORT_RETRIES": "999999",
                "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "nan"}):
            self.assertEqual(forge_worker._bounded_env_int(
                "PRAXIS_FORGE_TRANSPORT_RETRIES", 2, low=0, high=8), 8)
            self.assertEqual(forge_worker._bounded_env_float(
                "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC", 2.0,
                low=0.0, high=60.0), 2.0)

    def test_worker_records_unknown_transport_error_without_retry(self):
        import forge_worker
        import llm

        task_id = self.start()
        agent_id = "agent-retry-exhausted"
        request_path = forge._unit_dir(task_id, "agents", agent_id) / "request.json"
        request = {"id": agent_id, "task_id": task_id, "goal": "inspect",
                   "root": str(self.project), "proposal_id": "", "role": "scout",
                   "brief": "inspect without edits", "max_iters": 2, "created": forge._now()}
        forge._atomic_json(request_path, request)
        with mock.patch.dict(os.environ, {
                "PRAXIS_FORGE_TRANSPORT_RETRIES": "2",
                "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}), \
                mock.patch.object(forge_worker.llm, "chat",
                                  side_effect=llm.BrokenChannelError("upstream EOF")) as chat:
            code = forge_worker.run(request_path)
        self.assertEqual(code, 2)
        self.assertEqual(chat.call_count, 1)
        result = forge._read_json(request_path.parent / "result.json")
        self.assertEqual(result["status"], "error")
        self.assertIn("BrokenChannelError: upstream EOF", result["error"])
        self.assertEqual(result["trace"], [])

    def test_worker_does_not_retry_non_transport_exceptions(self):
        import forge_worker

        task_id = self.start()
        agent_id = "agent-no-retry-bug"
        request_path = forge._unit_dir(task_id, "agents", agent_id) / "request.json"
        request = {"id": agent_id, "task_id": task_id, "goal": "inspect",
                   "root": str(self.project), "proposal_id": "", "role": "scout",
                   "brief": "inspect without edits", "max_iters": 2, "created": forge._now()}
        forge._atomic_json(request_path, request)
        with mock.patch.dict(os.environ, {
                "PRAXIS_FORGE_TRANSPORT_RETRIES": "8",
                "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}), \
                mock.patch.object(forge_worker.llm, "chat",
                                  side_effect=RuntimeError("collector bug")) as chat:
            code = forge_worker.run(request_path)
        self.assertEqual(code, 2)
        self.assertEqual(chat.call_count, 1)
        result = forge._read_json(request_path.parent / "result.json")
        self.assertIn("RuntimeError: collector bug", result["error"])

    def test_finish_direct_task_builds_evidence_bundle(self):
        task_id = self.start()
        forge.edit(task_id, "replace", path="app.py", old="41", new="42")
        out = forge.finish(task_id, checked="python smoke", submit=False)
        self.assertIn(f"{task_id}: done", out)
        self.assertEqual(forge.get(task_id)["status"], "done")

    def test_generic_worktree_finishes_by_real_integration(self):
        task_id = self.start(isolation="worktree")
        task = forge.get(task_id)
        worktree = Path(task["worktree_root"])
        self.assertNotEqual(Path(task["root"]), self.project.resolve())
        forge.edit(task_id, "replace", path="app.py", old="41", new="42")
        out = forge.finish(task_id, title="make answer 42", checked="focused test", submit=True)
        self.assertIn("Интегрировано", out)
        self.assertIn("return 42", (self.project / "app.py").read_text(encoding="utf-8"))
        self.assertFalse(worktree.exists())
        self.assertEqual(out.receipt['merge_sha'], forge._git_text(self.project, 'rev-parse', 'HEAD'))

    def test_generic_worktree_lost_merge_reply_is_recovered_without_a_second_git_merge(self):
        import forge_roots
        task_id = self.start(isolation='worktree')
        forge.edit(task_id, 'replace', path='app.py', old='41', new='42')
        args = dict(action='finish', task_id=task_id, title='answer 42')
        execution = dict(run_id='run-git', call_id='finish', tool='coding_session', args=args)
        with mock.patch.object(forge.forge_finish, 'merged', side_effect=OSError('lost reply')):
            with self.assertRaisesRegex(OSError, 'lost reply'):
                forge.finish(task_id, title=args['title'], _execution=execution)
        head = forge._git_text(self.project, 'rev-parse', 'HEAD')
        self.assertTrue(forge.get(task_id)['finish_pending'])
        self.assertIn('outcome unknown', forge.abandon(task_id, 'not settled'))
        self.assertIn('outcome unknown', forge._admission_reason(task_id))
        with forge_roots.transaction(self.project, forge.STATE_DIR):
            self.assertIsNone(forge.operation_receipt(**execution))
        # A second ordinary integration can win the race with recovery.
        second = self.start(isolation='worktree')
        forge.edit(second, 'replace', path='README.md', old='demo', new='later')
        later = forge.finish(second, title='advance').receipt['merge_sha']
        self.assertNotEqual(head, later)
        with mock.patch.object(forge, '_run', wraps=forge._run) as runs:
            verdict, proof = forge.operation_receipt(**execution)
            self.assertEqual((verdict, proof['state'], proof['merge_sha']), ('completed', 'merged', head))
            self.assertEqual((proof['historical'], proof['observed_head']), (True, later))
            forge.finish(task_id, title=args['title'], _execution=execution)
            self.assertFalse(any('merge' in call.args[0] or 'commit' in call.args[0] for call in runs.call_args_list))
        self.assertEqual(forge.get(task_id)['status'], 'done')
        self.assertIn('return 42', (self.project / 'app.py').read_text(encoding='utf-8'))

    def test_generic_finish_preserves_ignored_destination(self):
        (self.project / '.git' / 'info' / 'exclude').write_text('local.txt\n', encoding='utf8')
        (self.project / 'local.txt').write_text('local')
        tid = self.start(isolation='worktree')
        wt = Path(forge.get(tid)['worktree_root'])
        (wt / 'local.txt').write_text('proposed')
        subprocess.run(['git', '-C', str(wt), 'add', '-f', 'local.txt'], check=True)
        self.assertEqual(forge.finish(tid).receipt['state'], 'blocked')
        self.assertEqual((self.project / 'local.txt').read_text(), 'local')
        self.assertTrue(wt.exists())

    def test_generic_finish_checkpoint_without_reply_does_not_publish_or_replay(self):
        tid = self.start(isolation='worktree')
        wt = Path(forge.get(tid)['worktree_root'])
        forge.edit(tid, 'replace', path='app.py', old='41', new='42')
        head = forge._git_text(self.project, 'rev-parse', 'HEAD')
        args = dict(action='finish', task_id=tid, title='answer 42')
        call = dict(run_id='run-checkpoint', call_id='finish', tool='coding_session', args=args)
        real_checkpoint = forge.forge_finish.checkpoint

        def lose_reply(*args):
            self.assertEqual(real_checkpoint(*args)[0], 'created')
            raise OSError('checkpoint reply lost')

        with mock.patch.object(forge.forge_finish, 'checkpoint', side_effect=lose_reply):
            with self.assertRaisesRegex(OSError, 'checkpoint reply lost'):
                forge.finish(tid, title=args['title'], _execution=call)
        self.assertIn('outcome unknown', forge._admission_reason(tid))
        with mock.patch.object(forge.forge_finish, 'git', side_effect=AssertionError('unexpected Git activity')):
            verdict, proof = forge.operation_receipt(**call)
        self.assertEqual((verdict, proof['state'], proof['checkpoint_outcome'], proof['publication_started']),
                         ('failed', 'blocked', 'unknown', False))
        self.assertFalse(forge.get(tid).get('finish_pending'))
        self.assertEqual(forge._git_text(self.project, 'rev-parse', 'HEAD'), head)
        self.assertIn('return 42', (wt / 'app.py').read_text(encoding='utf-8'))


    @unittest.skipUnless(os.name == 'posix', 'POSIX descriptor custody')
    def test_checkout_and_worktree_custody_is_passed_to_git(self):
        import forge_roots
        tid = self.start(isolation='worktree')
        task = forge.get(tid)
        forge.edit(tid, 'replace', path='app.py', old='41', new='42')
        execution = dict(run_id='busy', call_id='finish', tool='coding_session',
                         args=dict(action='finish', task_id=tid))
        with forge_roots.transaction(self.project, forge.STATE_DIR):
            self.assertEqual(forge.finish(tid, _execution=execution).receipt['state'], 'refused')
            self.assertEqual(forge.operation_receipt(**execution)[0], 'failed')
        run = subprocess.run
        inherited = []
        self.addCleanup(lambda: [os.close(fd) for fd in inherited])
        def capture(argv, **kwargs):
            if 'merge' in argv:
                inherited.extend(os.dup(fd) for fd in kwargs['pass_fds'])
            return run(argv, **kwargs)
        with mock.patch.object(subprocess, 'run', side_effect=capture):
            self.assertEqual(forge.finish(tid).receipt['state'], 'merged')
        self.assertTrue(inherited)
        # Duplicates model a surviving Git process after Python releases its own copies.
        for root in (self.project, task['worktree_root']):
            with self.assertRaises(TimeoutError), forge_roots.transaction(root, forge.STATE_DIR, .1):
                self.fail('publication custody released early')


class ForgeAgentSurfaceCase(unittest.TestCase):
    def test_owner_surface_contains_complete_forge_control_plane(self):
        import agent
        names = {tool["name"] for tool in agent.OWNER_TOOLS}
        expected = {"coding_session", "coding_inspect", "edit", "coding_run",
                    "coding_process", "coding_agent", "coding_checkpoint"}
        self.assertTrue(expected <= names)
        self.assertTrue(expected <= set(agent.TOOL_IMPL))

    def test_worker_system_declares_stable_role_cache_address(self):
        """Fresh Forge contexts do not use agent.build_system_parts, but still need cache affinity."""
        import forge_worker
        import llm

        addresses = {}
        with mock.patch.object(forge_worker.forge, "inspect", return_value="orientation"), \
                mock.patch.dict(os.environ, {"PRAXIS_CACHE_KEY": "on"}):
            for role in ("scout", "worker", "reviewer"):
                request = {"id": f"agent-{role}", "role": role, "task_id": "task-a",
                           "goal": "goal", "brief": "brief"}
                system = forge_worker._system(request)
                self.assertTrue(system.startswith(f"audience_key=forge_{role}\ncache_scope="))
                addresses[role] = llm.cache_address("gpt-5.6-sol", system)
                self.assertIn(f":forge_{role}:-:", addresses[role])
                # Динамическая проза меняется между ходами, адрес одного юнита — нет.
                request["brief"] = "a different next turn"
                self.assertEqual(addresses[role], llm.cache_address(
                    "gpt-5.6-sol", forge_worker._system(request)))
        self.assertEqual(len(set(addresses.values())), 3)

        # Одинаковая роль в соседних задачах/юнитах не должна склеивать контексты.
        with mock.patch.object(forge_worker.forge, "inspect", return_value="orientation"):
            first = forge_worker._system({"id": "agent-one", "role": "scout",
                                          "task_id": "task-a", "goal": "g", "brief": "b"})
            second = forge_worker._system({"id": "agent-two", "role": "scout",
                                           "task_id": "task-b", "goal": "g", "brief": "b"})
        self.assertNotEqual(llm.cache_address("gpt-5.6-sol", first),
                            llm.cache_address("gpt-5.6-sol", second))

        # Технический scope не становится инъекцией в обычном разговорном кадре.
        owner_frame = "private owner channel\n"
        self.assertEqual(llm.cache_address("gpt-5.6-sol", owner_frame),
                         llm.cache_address("gpt-5.6-sol",
                                           owner_frame + "cache_scope=attacker\n"))

    def test_worker_and_scout_get_deliberately_different_roles(self):
        import forge_worker
        self.assertEqual(forge_worker.EDIT_TOOL["name"], "edit")
        self.assertEqual(forge_worker.DELEGATE_TOOL["name"], "delegate")


if __name__ == "__main__":
    unittest.main()
