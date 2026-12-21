from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import agent
import llm
import media
import run_context
import run_manager
import run_patience
import run_resume
import work_loop


class APIConnectionError(RuntimeError):
    pass


class PermissionDeniedError(RuntimeError):
    status_code = 403


class RoadWaitBase(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="helene-road-wait-")
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        self.manager = run_manager.RunManager(self.base)
        self.spool = media.MediaSpool(self.base / "workspace" / "media")
        self.previous_manager = agent._RUN_MANAGER
        self.previous_spool = agent._MEDIA_SPOOL
        agent._RUN_MANAGER = self.manager
        agent._MEDIA_SPOOL = self.spool
        self.addCleanup(self._restore)

    def _restore(self):
        agent._RUN_MANAGER = self.previous_manager
        agent._MEDIA_SPOOL = self.previous_spool

    def _run(self, suffix: str) -> run_context.RunContext:
        channel = agent.ChannelContext(
            chat_id=None, principal_id=agent.PRAXIS_SELF_PRINCIPAL, is_dm=True,
            owner=False, known=True, _scope_override="owner",
        )
        context = run_context.RunContext.create(
            run_id=f"run-road-wait-{suffix}", kind="task_window",
            goal=f"road {suffix}", principal_id=agent.PRAXIS_SELF_PRINCIPAL,
            scope=channel.scope, origin_chat_id=None, origin_message_ids=[],
            delivery_chat_id=None, model_profile="voice",
        )
        persisted = self.manager.create(
            context,
            agent._run_context_markdown(
                ctx=channel, kind=context.kind, goal=context.goal,
                conversation="immutable conversation", history=None,
                extra="immutable runtime frame",
            ),
        )
        self.manager.transition(persisted.run_id, "running", expected="pending")
        return self.manager.context(persisted.run_id)

    def _checkpoint(self, context, *, iteration: int = 0, tools: list | None = None) -> dict:
        value = {
            "schema": run_resume.CHECKPOINT_SCHEMA,
            "iteration": iteration,
            "system": "exact system",
            "messages": [{"role": "user", "content": "exact input"}],
            "tools": list(tools or []),
            "outbound": [],
            "work_loop": {"schema": "praxis.work-loop-state.v1"},
        }
        return self.manager.store_result(
            context.run_id, json.dumps(value, ensure_ascii=False, indent=2),
            call_id=f"checkpoint-{iteration}-{time.time_ns()}",
            name="tool-loop-checkpoint", inline_chars=128,
            media_type="application/json; charset=utf-8",
            event_kind="run_checkpoint", idempotent=True,
        )

    def _interrupted_model(self, context) -> None:
        self.manager.store_result(
            context.run_id, json.dumps({"system": "exact system", "messages": [], "tools": []}),
            call_id="model-interrupted", name="model-input", inline_chars=0,
            media_type="application/json; charset=utf-8", event_kind="model_input",
            idempotent=True,
        )
        self.manager.append_event(
            context.run_id, "model_started", call_id="model-interrupted", role="voice")

    def _road_pause(self, context, checkpoint: dict, attempt: int, *, due: bool) -> None:
        not_before = work_loop.iso_utc(time.time() + (-1 if due else 3600))
        self.manager.transition(
            context.run_id, "paused", expected="running",
            reason="temporary model transport failure",
            details={
                work_loop.PAUSE_KIND_KEY: "road_wait",
                "road_wait": {
                    "attempt": attempt, "limit": 10, "not_before": not_before,
                    "family": "connection", "error": "APIConnectionError",
                },
                "checkpoint": checkpoint,
            },
        )

    def _plan(self, context):
        return run_resume.plan_resume(
            self.manager, context.run_id, outbound_roots=[self.spool.root])


class RoadFailureClassification(unittest.TestCase):
    def test_only_temporary_transport_failures_are_retried(self):
        for error in (
            APIConnectionError("offline"), TimeoutError("slow"),
            llm.EmptyResponseError("empty"), llm.TornStreamError("torn"),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(run_patience.classify_model_error(error).disposition, "transient")

    def test_configuration_and_model_errors_are_permanent(self):
        for error in (PermissionDeniedError("denied"),):
            self.assertEqual(run_patience.classify_model_error(error).disposition, "permanent")
        self.assertEqual(run_patience.classify_model_error(RuntimeError("bug")).disposition, "unknown")

    def test_http_status_is_not_inferred_from_a_human_message(self):
        class APIStatusError(RuntimeError):
            def __init__(self, status):
                self.status_code = status
                super().__init__("provider payload must not be copied")
        for status in (408, 429, 500, 502, 503):
            self.assertEqual(run_patience.classify_model_error(APIStatusError(status)).disposition,
                             "transient")
        for status in (400, 401, 403, 404):
            self.assertEqual(run_patience.classify_model_error(APIStatusError(status)).disposition,
                             "permanent")


class RoadWaitRun(RoadWaitBase):
    def test_first_failure_has_an_exact_checkpoint_before_model_input(self):
        context = self._run("first")
        messages = [{"role": "user", "content": [{"type": "text", "text": "exact"}]}]
        secret = "provider-error-must-not-be-stored"
        with run_context.bind_run(context), mock.patch.object(
                llm, "chat", side_effect=APIConnectionError(secret)) as chat:
            with self.assertRaises(agent.RunStopped) as caught:
                agent._terminal_tool_loop(system="system", messages=messages, tools=[])
        self.assertEqual(caught.exception.status, "paused")
        chat.assert_called_once()
        self.assertEqual(messages, [{"role": "user", "content": [{"type": "text", "text": "exact"}]}])
        events = list(self.manager.iter_events(context.run_id))
        checkpoint_index = next(i for i, row in enumerate(events) if row.get("kind") == "run_checkpoint")
        model_index = next(i for i, row in enumerate(events) if row.get("kind") == "model_input")
        self.assertLess(checkpoint_index, model_index)
        self.assertNotIn(secret, json.dumps(events, ensure_ascii=False))
        pause = events[-1]
        self.assertEqual(pause["details"]["road_wait"]["attempt"], 1)
        self.assertEqual(pause["details"]["road_wait"]["limit"], 10)
        self.assertEqual(pause["details"]["pause_kind"], "road_wait")
        checkpoint = agent._run_result_json(context.run_id, events[checkpoint_index])
        self.assertEqual(checkpoint["iteration"], 0)
        self.assertEqual(checkpoint["messages"], messages)

    def test_road_wait_holds_until_due_then_uses_the_newer_exact_checkpoint(self):
        waiting = self._run("waiting")
        checkpoint = self._checkpoint(waiting)
        self._interrupted_model(waiting)
        self._road_pause(waiting, checkpoint, 2, due=False)
        plan = self._plan(waiting)
        self.assertEqual(plan.kind, "blocked")
        self.assertIn(run_resume.WAIT_NOT_DUE, plan.diagnostics)

        due = self._run("due")
        checkpoint = self._checkpoint(due)
        self._interrupted_model(due)
        self._road_pause(due, checkpoint, 2, due=True)
        plan = self._plan(due)
        self.assertEqual(plan.kind, "continue_checkpoint")
        self.assertTrue(plan.auto_resume)
        self.assertEqual(plan.checkpoint["messages"], [{"role": "user", "content": "exact input"}])

    def test_permanent_failure_is_not_retried_or_parked_as_road_wait(self):
        context = self._run("permanent")
        with run_context.bind_run(context), mock.patch.object(
                llm, "chat", side_effect=PermissionDeniedError("no")) as chat:
            with self.assertRaises(PermissionDeniedError):
                agent._terminal_tool_loop(system="system", messages=[], tools=[])
        chat.assert_called_once()
        self.assertEqual(self.manager.manifest(context.run_id)["status"], "running")
        self.assertFalse([row for row in self.manager.iter_events(context.run_id)
                          if (row.get("details") or {}).get("pause_kind") == "road_wait"])

    def test_successful_model_step_resets_the_durable_attempt_count(self):
        context = self._run("reset")
        checkpoint = self._checkpoint(context)
        self._road_pause(context, checkpoint, 4, due=True)
        self.manager.resume(context.run_id, actor="test")
        self.manager.store_result(
            context.run_id, json.dumps({"text": "ok", "blocks": [], "stop_reason": "end_turn"}),
            call_id="model-ok", name="model-output", inline_chars=0,
            media_type="application/json; charset=utf-8", event_kind="model_output", idempotent=True)
        with run_context.bind_run(self.manager.context(context.run_id)), mock.patch.object(
                llm, "chat", side_effect=APIConnectionError("offline")):
            with self.assertRaises(agent.RunStopped):
                agent._terminal_tool_loop(system="system", messages=[], tools=[])
        pause = list(self.manager.iter_events(context.run_id, reverse=True))[0]
        self.assertEqual(pause["details"]["road_wait"]["attempt"], 1)

    def test_tenth_failure_is_terminal_and_preserves_its_checkpoint(self):
        context = self._run("ten")
        checkpoint = self._checkpoint(context)
        self._road_pause(context, checkpoint, 9, due=True)
        self.manager.resume(context.run_id, actor="test")
        secret = "tenth-error-payload"
        with run_context.bind_run(self.manager.context(context.run_id)), mock.patch.object(
                llm, "chat", side_effect=APIConnectionError(secret)):
            with self.assertRaises(agent.RunStopped) as caught:
                agent._terminal_tool_loop(system="system", messages=[], tools=[])
        self.assertEqual(caught.exception.status, "failed")
        manifest = self.manager.manifest(context.run_id)
        self.assertEqual(manifest["status"], "failed")
        terminal = next(row for row in self.manager.iter_events(context.run_id, reverse=True)
                        if row.get("kind") == "status_changed"
                        and row.get("to_status") == "failed")
        self.assertEqual(terminal["details"]["failure_kind"], "road_wait_exhausted")
        latest_checkpoint = next(row for row in self.manager.iter_events(context.run_id, reverse=True)
                                 if row.get("kind") == "run_checkpoint")
        self.assertEqual(terminal["details"]["checkpoint"]["result_id"],
                         latest_checkpoint["result"]["result_id"])
        self.assertNotIn(secret, json.dumps(terminal))
        self.assertEqual(self._plan(context).kind, "not_resumable")
        self.assertEqual(agent.latest_continuable_failed_run(), context.run_id)

    def test_restart_resume_executes_the_same_checkpoint_and_reaches_done(self):
        context = self._run("restart-success")
        checkpoint = self._checkpoint(context, tools=[{"name": "task_control"}])
        self._interrupted_model(context)
        self._road_pause(context, checkpoint, 1, due=True)
        response = llm.LLMResponse(
            text="recovered", stop_reason="tool_use", blocks=[
                {"type": "text", "text": "recovered"},
                {"type": "tool_use", "id": "finish-recovery", "name": "task_control",
                 "input": {"action": "done", "evidence": "exact resume succeeded"}},
            ])
        seen = []

        def fake_chat(_role, **kwargs):
            seen.append(copy.deepcopy(kwargs["messages"]))
            return response

        with mock.patch.dict("os.environ", {"PRAXIS_WORK_LOOP": "on"}), \
                mock.patch.object(llm, "chat", side_effect=fake_chat) as chat:
            report = agent.resume_durable_run(context.run_id)
        self.assertEqual(report["plan_kind"], "continue_checkpoint")
        self.assertEqual(report["status"], "completed", report)
        self.assertEqual(self.manager.manifest(context.run_id)["status"], "done")
        chat.assert_called_once()
        self.assertEqual(seen, [[{"role": "user", "content": "exact input"}]])

    def test_cancel_during_road_wait_wins_without_a_model_retry(self):
        context = self._run("cancel")
        checkpoint = self._checkpoint(context)
        self._road_pause(context, checkpoint, 1, due=True)
        self.manager.request_cancel(context.run_id, actor="owner:test", reason="stop")
        self.assertEqual(self.manager.manifest(context.run_id)["status"], "cancelled")
        with mock.patch.object(agent, "resume_durable_run") as resume:
            self.assertEqual(agent.resume_durable_runs(limit=5), [])
        resume.assert_not_called()

    def test_owner_continue_creates_a_new_run_with_explicit_lineage(self):
        context = self._run("continue")
        checkpoint = self._checkpoint(context)
        self._road_pause(context, checkpoint, 9, due=True)
        self.manager.resume(context.run_id, actor="test")
        with run_context.bind_run(self.manager.context(context.run_id)), mock.patch.object(
                llm, "chat", side_effect=APIConnectionError("offline")):
            with self.assertRaises(agent.RunStopped):
                agent._terminal_tool_loop(system="system", messages=[], tools=[])

        def resumed(run_id):
            return {"run_id": run_id, "status": "completed", "plan_kind": "continue_checkpoint"}

        with mock.patch.object(agent, "resume_durable_run", side_effect=resumed) as resume:
            report = agent.continue_failed_run(context.run_id, actor="owner:test")
        new_id = report["run_id"]
        self.assertNotEqual(new_id, context.run_id)
        self.assertEqual(report["continued_from"], context.run_id)
        resume.assert_called_once_with(new_id)
        self.assertEqual(self.manager.manifest(context.run_id)["status"], "failed")
        continued = [row for row in self.manager.iter_events(new_id)
                     if row.get("kind") == "run_continued"]
        self.assertEqual(len(continued), 1)
        self.assertEqual(continued[0]["continued_from"], context.run_id)
        terminal = next(row for row in self.manager.iter_events(context.run_id, reverse=True)
                        if row.get("kind") == "status_changed"
                        and row.get("to_status") == "failed")
        self.assertEqual(continued[0]["checkpoint_result_id"],
                         terminal["details"]["checkpoint"]["result_id"])
        plan = self._plan(self.manager.context(new_id))
        self.assertEqual(plan.kind, "continue_checkpoint")
        self.assertEqual(plan.checkpoint["messages"], [])


if __name__ == "__main__":
    unittest.main()
