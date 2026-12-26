"""Interrupted chat input on a synthetic window, with the real WAL and lease."""
import copy
from datetime import datetime
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import t_continuity_core as fixture
from t_continuity_core import agent
import frame_language
import interface_language
import run_context
import run_resume
import tool_offerings
import turn_inbox
import work_loop


BASE = [{"role": "user", "content": "First request"}]
LATE = {"role": "user", "content": "Нет, в пятницу. Пока не отправляй."}


class InboxResume(unittest.TestCase):
    setUp = fixture.ContinuityTests.setUp
    create = fixture.ContinuityTests.create
    archive = fixture.ContinuityTests.archive

    def pause(self, run):
        self.manager.transition(run.run_id, "paused", expected="running",
                                reason="process restarted; no uncertain side effect observed")
        work_loop.release(run.run_id)

    def store(self, run, kind, payload, call_id):
        self.manager.store_result(run.run_id, json.dumps(payload), call_id=call_id,
                                  name=kind.replace("_", "-"), event_kind=kind,
                                  media_type="application/json; charset=utf-8", idempotent=True)

    def interrupted(self, messages, *, fallback=None, after_checkpoint=None, **fields):
        run = self.create()
        plan = tool_offerings.OfferingPlan.build(
            [{"name": key} for key in ("describe", "call", "tool_profile", "send_message")],
            selection=dict(mode="full", scope="global", revision=1, source_event_id="one",
                           env_override="", diagnostic="", selected_by="fixture", authored_native=[]),
            pinned=[], render_pointer=None)
        token = agent._TOOL_OFFERING.set(plan)
        try:
            with run_context.bind_run(run):
                agent._persist_tool_loop_checkpoint(current=run, system="original", iteration=0,
                                                    messages=BASE, tools=plan.tools)
        finally:
            agent._TOOL_OFFERING.reset(token)
        if after_checkpoint:
            after_checkpoint(run.run_id)
        intent = dict(system="served", messages=messages, tools=plan.tools, **plan.evidence(), **fields)
        self.store(run, "model_input", intent, "model-interrupted")
        self.manager.append_event(run.run_id, "model_started", call_id="model-interrupted", role="voice")
        if fallback:
            self.store(run, "model_input_fallback", dict(intent, **fallback), "model-interrupted")
        self.pause(run)
        return run

    def test_canonical_text_only_after_checkpoint_reaches_retry_once(self):
        tape = BASE + [LATE, {"role": "assistant", "content": [{"type": "text", "text": "Noted"}]},
                       {"role": "user", "content": [{"type": "text", "text": "Continue"}]}]
        run = self.interrupted([{"role": "user", "content": "projection"}], keat_economy_legacy_messages=tape)
        before = self.manager.events(run.run_id)
        for _ in range(2):
            plan = run_resume.plan_resume(self.manager, run.run_id)
            self.assertEqual(plan.kind, "continue_checkpoint", plan.reason)
            self.assertEqual(plan.checkpoint["messages"], tape)
            self.assertEqual(plan.checkpoint["iteration"], 0)
            self.assertEqual(plan.checkpoint["system"], "original")
        self.assertEqual(before, self.manager.events(run.run_id))
        with patch.object(agent, "_terminal_tool_loop", return_value="Updated") as loop:
            agent.resume_durable_run(run.run_id)
            agent.resume_durable_run(run.run_id)
        loop.assert_called_once()
        self.assertEqual(loop.call_args.kwargs["messages"], tape)
        self.assertEqual(loop.call_args.kwargs["tools"], plan.checkpoint["tools"])

    def test_bad_history_never_gets_a_lease(self):
        for suffix, fields in [
            ([LATE], dict(keat_economy_legacy_messages=[LATE, LATE])),
            ([LATE], dict(signed_thinking_omitted=True)),
            ([LATE], dict(fallback={"reason": "unknown"})),
            ([dict(LATE, owner_direct={"chat_id": "window"})], {}),
            ([LATE, {"role": "assistant", "content": [{"type": "tool_use", "name": "send_message"}]}], {}),
            ([LATE, {"role": "user", "content": [{"type": "tool_result", "content": "delivered"}]}], {}),
        ]:
            with self.subTest(suffix=suffix, fields=fields):
                run = self.interrupted(BASE + suffix, **fields)
                with patch.object(agent, "_terminal_tool_loop") as loop:
                    report = agent.resume_durable_run(run.run_id)
                self.assertEqual(report["plan_kind"], "blocked", report)
                self.assertFalse(report["lease_acquired"])
                self.assertFalse(report["effects_started"])
                loop.assert_not_called()

    def test_fallback_and_no_spurious_wake(self):
        run = self.interrupted(BASE, fallback={"reason": "keat_final_revocation", "messages": BASE + [LATE]})
        plan = run_resume.plan_resume(self.manager, run.run_id)
        self.assertEqual(plan.kind, "continue_checkpoint", plan.reason)
        self.assertEqual(plan.checkpoint["messages"], BASE + [LATE])
        wake = {"role": "user", "content": [{"type": "text", "text": "wake"}]}
        run = self.interrupted(BASE + [wake])
        self.assertEqual(run_resume.plan_resume(self.manager, run.run_id).checkpoint["messages"], BASE)

    def test_acknowledged_effect_not_in_checkpoint_forbids_replay(self):
        def effect(run_id):
            self.manager.start_tool(run_id, "already-sent", "send_message", {}, side_effect=True)
            self.manager.store_result(run_id, "receipt", call_id="already-sent", name="send_message")
        run = self.interrupted(BASE + [LATE], after_checkpoint=effect)
        plan = run_resume.plan_resume(self.manager, run.run_id)
        self.assertEqual(plan.kind, "blocked", plan.reason)
        self.assertIn("checkpoint_boundary", plan.reason)

    def window_followup(self, *, crash_before_input):
        run = self.create()
        inbox = self.base / 'memory/.control/desk_inbox'
        inbox.mkdir(parents=True, exist_ok=True)
        root = self.base
        room = run.delivery_chat_id
        runner = SimpleNamespace(
            _tree=root, _speaker="owner", transport=fixture.transport, _inbox_target=lambda _: room,
            _note_bytes=lambda p: p.read_bytes(), _seal_claim=lambda *a, **kw: (True, ""),
            _message_text=lambda b: b.decode(), _split_attachments=lambda t: (t, []),
            _room=self.desks.get, _now=datetime.now,
            _mark_done=lambda p, n, w: (p / (n + '.done')).write_text(w, encoding='utf-8'))
        expected = "[Сообщение владельца; inbox one.md]\n" + LATE["content"]

        class Crash(BaseException):
            pass

        def provider(*args, **kwargs):
            if (inbox / 'processed/one.md.done').exists():
                raise Crash
            (inbox / 'one.md').write_text(LATE["content"], encoding="utf8")
            return SimpleNamespace(text="Old draft", blocks=[], stop_reason="end_turn")

        def drain(current, messages):
            if crash_before_input and (inbox / 'processed/one.md.done').exists():
                raise Crash
            return turn_inbox.collect(runner, current, messages)

        with run_context.bind_run(run), patch.object(agent, "OWNER_INPUT_DRAIN", drain, create=True), \
                patch.object(agent, "_model_call", agent._model_call_impl), \
                patch.object(agent, "_chat_cancellable", side_effect=provider), \
                patch("process_scope.read_boundary"), self.assertRaises(Crash):
            agent._terminal_tool_loop(system="local frame", messages=copy.deepcopy(BASE), tools=[])
        self.assertTrue((inbox / 'processed/one.md.done').exists())
        self.pause(run)
        return run, expected

    def assert_window_resumes(self, before):
        run, expected = self.window_followup(crash_before_input=before)
        with patch.dict(os.environ, HELENE_CONFIG=""), frame_language.use("fr"):
            self.assertEqual(interface_language.language(), "ru")
            plan = run_resume.plan_resume(self.manager, run.run_id)
        self.assertEqual(plan.kind, "continue_checkpoint", plan.reason)
        if before:
            self.assertIn("Reprendre", plan.reason)
        with patch.object(agent, "_terminal_tool_loop", return_value="Updated") as loop:
            agent.resume_durable_run(run.run_id)
        loop.assert_called_once()
        self.assertEqual(loop.call_args.kwargs["messages"], BASE + [
            {"role": "assistant", "content": [{"type": "text", "text": "Old draft"}]},
            {"role": "user", "content": expected}])
        self.adapter.deliver_pending_text()
        self.adapter.deliver_pending_text()
        self.assertEqual([row["text"] for row in self.archive()], [LATE["content"], "Updated"])

    def test_window_ack_before_next_input(self):
        self.assert_window_resumes(True)

    def test_window_ack_during_next_call(self):
        self.assert_window_resumes(False)

    def test_changed_owner_cannot_resume_new_input(self):
        run, _ = self.window_followup(crash_before_input=True)
        self.cfg.write_text('{"owner":{"name":"Someone else"}}', encoding='utf-8')
        with patch.object(agent, "_terminal_tool_loop") as loop:
            report = agent.resume_durable_run(run.run_id)
        self.assertEqual(report["status"], "invalid_context", report)
        loop.assert_not_called()


if __name__ == "__main__":
    unittest.main()
