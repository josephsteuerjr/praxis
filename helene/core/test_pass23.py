"""PASS 23 Forge: task place, correct edits, processes and coding-agent wiring."""

from __future__ import annotations

import json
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
        # Exercise the scheduler, independent of this test host's spare RAM.
        self.enterContext(mock.patch('forge_capacity.room_bytes', return_value=16 * 1024**3))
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
        self.assertIn('состояние git', orientation)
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
        self.assertIn('Запущен супервизор процесса', out)
        polled = ""
        # Poll the actual receipt with a bounded startup budget. Three seconds
        # is not a contract for an instrumented child under all-core QA load.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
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
            # This proves timeout classification and captured output. Leave
            # room for the instrumented child to start under all-core QA load.
            name="timeout-probe", timeout=5)
        proc_id = re.search(r"(proc-[0-9a-f]+)", out).group(1)
        polled = ""
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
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

    def test_worker_retains_received_partial_without_replay_or_tool_dispatch(self):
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
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['trace'], [])
        import forge_runtime
        event = next(e for e in forge_runtime.read_events(request_path.parent)['events']
                     if e['kind'] == 'model_transport_error')
        self.assertFalse(event['retry'])
        self.assertTrue(event['partial_not_dispatched'])
        retained = json.loads(forge_runtime.read_payload_full(request_path.parent, event['output_ref']))
        self.assertEqual(retained['text'], partial.text)
        self.assertEqual(retained['blocks'], partial.blocks)
        self.assertEqual(retained['stop_reason'], partial.stop_reason)
        # A later delivery of the same settled request is observation, not a new
        # generation. The unused complete replies above must stay unused.
        with mock.patch.object(forge_worker.llm, 'chat') as replay:
            self.assertEqual(forge_worker.run(request_path), 0)
        replay.assert_not_called()

    def test_worker_retries_empty_transport_before_dispatch_once_with_same_frame(self):
        import copy
        import forge_worker
        import llm
        task_id = self.start()
        path = forge._unit_dir(task_id, 'agents', 'agent-empty-retry') / 'request.json'
        forge._atomic_json(path, {'id': path.parent.name, 'task_id': task_id, 'role': 'worker',
            'brief': 'change answer once', 'max_iters': 3, 'root': str(self.project)})
        tool = llm.LLMResponse(blocks=[{'type': 'tool_use', 'id': 'call-once', 'name': 'edit',
            'input': {'action': 'replace', 'path': 'app.py', 'old': 'return 41', 'new': 'return 42'}}],
            stop_reason='tool_use', model='offline')
        final = llm.LLMResponse(text='changed once', stop_reason='end_turn', model='offline')
        # This fixture carries proof that this request was refused before admission.
        refused = llm.BrokenChannelError('request refused before provider admission')
        refused.request_not_admitted = True
        replies = iter([refused, tool, final])
        frames = []
        def chat(*args, **kwargs):
            frames.append(copy.deepcopy((kwargs['system'], kwargs['messages'])))
            answer = next(replies)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with mock.patch.dict(os.environ, {'PRAXIS_FORGE_TRANSPORT_RETRIES': '1',
                                         'PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC': '0'}), \
             mock.patch.object(forge_worker.llm, 'chat', side_effect=chat) as call:
            self.assertEqual(forge_worker.run(path), 0)
        self.assertEqual(call.call_count, 3)
        self.assertEqual(frames[0], frames[1])
        self.assertIn('return 42', (self.project / 'app.py').read_text(encoding='utf-8'))
        result = forge._read_json(path.parent / 'result.json')
        self.assertEqual((result['status'], result['tool_calls']), ('done', 1))

    def test_worker_retries_the_no_tools_final_summary(self):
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
        # The edit already ran once. Only the new summary request was refused.
        refused = llm.BrokenChannelError("summary request refused before provider admission")
        refused.request_not_admitted = True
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

    def test_worker_records_final_transport_error_after_retry_budget(self):
        import forge_worker
        import llm

        task_id = self.start()
        agent_id = "agent-retry-exhausted"
        request_path = forge._unit_dir(task_id, "agents", agent_id) / "request.json"
        request = {"id": agent_id, "task_id": task_id, "goal": "inspect",
                   "root": str(self.project), "proposal_id": "", "role": "scout",
                   "brief": "inspect without edits", "max_iters": 2, "created": forge._now()}
        forge._atomic_json(request_path, request)
        refused = llm.BrokenChannelError("request refused before provider admission")
        refused.request_not_admitted = True
        with mock.patch.dict(os.environ, {
                "PRAXIS_FORGE_TRANSPORT_RETRIES": "2",
                "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}), \
                mock.patch.object(forge_worker.llm, "chat", side_effect=refused) as chat:
            code = forge_worker.run(request_path)
        self.assertEqual(code, 2)
        self.assertEqual(chat.call_count, 3)
        result = forge._read_json(request_path.parent / "result.json")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], "BrokenChannelError")
        self.assertNotIn(str(refused), json.dumps(result))
        self.assertEqual(result["trace"], [])
        import forge_runtime
        attempts = [row for row in forge_runtime.read_events(request_path.parent)['events']
                    if row['kind'] == 'model_transport_error']
        self.assertEqual([row['attempt'] for row in attempts], [0, 1, 2])
        self.assertEqual([row['retry'] for row in attempts], [True, True, False])
        self.assertTrue(all(not row['partial_not_dispatched'] for row in attempts))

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
