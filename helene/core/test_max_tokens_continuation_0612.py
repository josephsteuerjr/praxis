from __future__ import annotations

import copy
import json
import unittest
from unittest import mock

import agent
import llm
import run_context
import run_resume
import work_loop
from test_road_wait_0612 import RoadWaitBase


class MaxTokensContinuation(RoadWaitBase):
    def _tools(self):
        return [{"name": "test_effect"}, {"name": "task_control"}]

    def _done(self):
        return llm.LLMResponse(stop_reason="tool_use", blocks=[{
            "type": "tool_use", "id": "finish", "name": "task_control",
            "input": {"action": "done", "evidence": "continuation finished",
                      "summary": "continuation finished"},
        }])

    def _run_cut_then_done(self, context, cut):
        calls = []

        def chat(_role, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            return cut if len(calls) == 1 else self._done()

        effect = mock.Mock()
        with run_context.bind_run(context), \
                mock.patch.dict("os.environ", {"PRAXIS_WORK_LOOP": "on"}), \
                mock.patch.dict(agent.TOOL_IMPL, {"test_effect": effect}), \
                mock.patch.object(llm, "role_max_tokens", return_value=100), \
                mock.patch.object(llm, "chat", side_effect=chat):
            result = agent._terminal_tool_loop(
                system="system", messages=[{"role": "user", "content": "work"}],
                tools=self._tools())
        return result, calls, effect

    def test_cut_text_is_saved_and_the_tool_prefix_is_never_executed(self):
        context = self._run("text")
        cut = llm.LLMResponse(text="partial", stop_reason="max_tokens", blocks=[
            {"type": "text", "text": "partial"},
            {"type": "tool_use", "id": "cut", "name": "test_effect", "input": {}},
        ])
        result, calls, effect = self._run_cut_then_done(context, cut)
        self.assertEqual(result, "continuation finished")
        effect.assert_not_called()
        self.assertEqual(len(calls), 2)
        self.assertNotIn("max_tokens", calls[0])
        self.assertEqual(calls[1]["max_tokens"], 200)
        self.assertEqual(calls[1]["messages"][0], {"role": "user", "content": "work"})
        self.assertEqual(calls[1]["messages"][1],
                         {"role": "assistant", "content": [{"type": "text", "text": "partial"}]})
        note = calls[1]["messages"][2]["content"][0]["text"]
        self.assertIn("max_tokens", note)
        self.assertIn("1", note)
        self.assertIn("10", note)
        events = list(self.manager.iter_events(context.run_id))
        cut_row = next(row for row in events if row.get("kind") == "model_truncated")
        value = agent._run_result_json(context.run_id, cut_row)
        self.assertEqual(value["text"], "partial")
        self.assertEqual(value["attempt"], 1)
        self.assertEqual(value["text_chars"], 7)
        self.assertEqual(value["fragments"][0]["argument_chars"], 2)

    def test_malformed_tool_fragment_stays_opaque_but_has_a_safe_projection(self):
        context = self._run("fragment")
        secret = "synthetic-partial-credential"
        cut = llm.LLMResponse(stop_reason="max_tokens", blocks=[{
            "type": "tool_use_fragment", "id": "cut", "name": "test_effect",
            "arguments": '{"token":"' + secret,
        }])
        _result, calls, effect = self._run_cut_then_done(context, cut)
        effect.assert_not_called()
        self.assertEqual(len(calls), 2)
        self.assertNotIn(secret, json.dumps(calls, ensure_ascii=False))
        events = list(self.manager.iter_events(context.run_id))
        self.assertNotIn(secret, json.dumps(events, ensure_ascii=False))
        row = next(row for row in events if row.get("kind") == "model_truncated")
        value = agent._run_result_json(context.run_id, row)
        self.assertEqual(value["text"], "")
        self.assertEqual(value["fragments"][0]["type"], "tool_use_fragment")
        self.assertEqual(value["fragments"][0]["argument_chars"],
                         len(cut.blocks[0]["arguments"]))
        self.assertTrue(value["fragments"][0]["redacted"])
        self.assertEqual(len(value["fragments"][0]["commitment"]), 64)

    def test_empty_visible_answer_after_reasoning_is_not_treated_as_silence(self):
        context = self._run("reasoning")
        cut = llm.LLMResponse(text="", stop_reason="max_tokens", blocks=[])
        _result, calls, _effect = self._run_cut_then_done(context, cut)
        note = calls[1]["messages"][-1]["content"][0]["text"]
        self.assertIn("max_tokens", note)
        self.assertIn("рассужд", note)
        self.assertNotEqual(calls[1]["messages"][1]["role"], "assistant")

    def test_tenth_cut_fails_honestly_and_keeps_a_continuable_checkpoint(self):
        context = self._run("ten")
        for index in range(9):
            self.manager.append_event(
                context.run_id, "model_completed", call_id=f"old-{index}",
                stop_reason="max_tokens")
            self.manager.append_event(
                context.run_id, "model_truncated", call_id=f"old-{index}", attempt=index + 1)
        cut = llm.LLMResponse(text="last", stop_reason="max_tokens", blocks=[
            {"type": "text", "text": "last"}])
        with run_context.bind_run(context), mock.patch.object(llm, "chat", return_value=cut) as chat:
            with self.assertRaises(agent.RunStopped) as caught:
                agent._terminal_tool_loop(system="system", messages=[], tools=[])
        self.assertEqual(caught.exception.status, "failed")
        chat.assert_called_once()
        terminal = next(row for row in self.manager.iter_events(context.run_id, reverse=True)
                        if row.get("kind") == "status_changed"
                        and row.get("to_status") == "failed")
        self.assertEqual(terminal["details"]["failure_kind"], "max_tokens_exhausted")
        self.assertTrue(terminal["details"]["continuable"])
        self.assertEqual(terminal["details"]["truncation"]["attempt"], 10)

    def test_restart_after_a_cut_continues_instead_of_delivering_partial_text(self):
        context = self._run("restart")
        self.manager.store_result(
            context.run_id, json.dumps({"system": "system", "messages": [], "tools": []}),
            call_id="model-cut", name="model-input", inline_chars=0,
            media_type="application/json; charset=utf-8", event_kind="model_input", idempotent=True)
        self.manager.append_event(
            context.run_id, "model_started", call_id="model-cut", role="voice")
        self.manager.store_result(
            context.run_id, json.dumps({
                "text": "partial", "blocks": [{"type": "text", "text": "partial"}],
                "stop_reason": "max_tokens"}),
            call_id="model-cut", name="model-output", inline_chars=0,
            media_type="application/json; charset=utf-8", event_kind="model_output", idempotent=True)
        self.manager.append_event(
            context.run_id, "model_completed", call_id="model-cut", stop_reason="max_tokens")
        self.manager.append_event(
            context.run_id, "model_truncated", call_id="model-cut", attempt=1)
        checkpoint = {
            "schema": run_resume.CHECKPOINT_SCHEMA, "iteration": 1,
            "system": "system",
            "messages": [
                {"role": "user", "content": "work"},
                {"role": "assistant", "content": [{"type": "text", "text": "partial"}]},
                {"role": "user", "content": [{"type": "text", "text": "continue"}]},
            ],
            "tools": [], "outbound": [], "max_tokens": 200,
            "work_loop": {"schema": "praxis.work-loop-state.v1"},
        }
        self.manager.store_result(
            context.run_id, json.dumps(checkpoint), call_id="checkpoint-after-cut",
            name="tool-loop-checkpoint", inline_chars=0,
            media_type="application/json; charset=utf-8", event_kind="run_checkpoint", idempotent=True)
        self.manager.transition(
            context.run_id, "paused", expected="running", reason="process restarted",
            details={work_loop.PAUSE_KIND_KEY: work_loop.PAUSE_PROCESS_RECOVERY})
        plan = run_resume.plan_resume(
            self.manager, context.run_id, outbound_roots=[self.spool.root])
        self.assertEqual(plan.kind, "continue_checkpoint", plan)
        self.assertEqual(plan.checkpoint["max_tokens"], 200)
        self.assertEqual(plan.checkpoint["messages"][1]["content"][0]["text"], "partial")


if __name__ == "__main__":
    unittest.main()
